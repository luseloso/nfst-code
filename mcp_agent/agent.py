import logging
import sys
import atexit
from typing import Dict, Any, List, Optional
from google.adk.agents.llm_agent import LlmAgent
from google.adk.tools import FunctionTool
from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPServerParams
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
from google.adk.tools.openapi_tool.auth.auth_helpers import token_to_scheme_credential
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.tools.mcp_tool.mcp_tool import MCPTool
from google.adk.tools.mcp_tool.mcp_session_manager import retry_on_errors
from google.adk.tools import google_search
from google.adk.tools.agent_tool import AgentTool

from fds.sdk.utils.authentication import ConfidentialClient # Assuming you use the SDK for auth

import asyncio
import os
import copy
import re
import tempfile
import json
import re
from pathlib import Path
from typing import Optional

import markdown
from fpdf import FPDF
from google.cloud import storage

from dotenv import load_dotenv
load_dotenv()

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# =============================================================================
# CRITICAL FIX: Async Generator Cleanup Handler
# =============================================================================
# This handler prevents crashes when MCP's streamable_http_client async generator
# is garbage collected from a different async task than it was created in.
# This is a known issue with anyio's cancel scopes in environments like Vertex AI
# where async task contexts can shift during request handling.

def install_asyncgen_cleanup_handler():
    """
    Install a custom async generator cleanup handler that gracefully handles
    cross-task cleanup errors instead of crashing.
    """
    original_hooks = sys.get_asyncgen_hooks()
    
    def safe_firstiter(agen):
        """Called when an async generator is first iterated."""
        if original_hooks.firstiter:
            try:
                original_hooks.firstiter(agen)
            except Exception as e:
                logger.debug(f"Async generator firstiter hook error (suppressed): {e}")
    
    def safe_finalizer(agen):
        """
        Called when an async generator is garbage collected.
        Suppresses RuntimeError from cross-task cancel scope issues.
        """
        if original_hooks.finalizer:
            try:
                original_hooks.finalizer(agen)
            except RuntimeError as e:
                error_msg = str(e).lower()
                # Suppress known cross-task cleanup errors
                if any(phrase in error_msg for phrase in [
                    "cancel scope",
                    "different task",
                    "already running",
                    "generator is already running"
                ]):
                    logger.debug(f"Suppressed async generator cleanup error: {e}")
                else:
                    # Re-raise unexpected RuntimeErrors
                    raise
            except Exception as e:
                # Log but don't crash on other cleanup errors
                logger.debug(f"Async generator finalizer error (suppressed): {e}")
    
    sys.set_asyncgen_hooks(firstiter=safe_firstiter, finalizer=safe_finalizer)
    logger.info("Installed async generator cleanup handler for MCP compatibility")

# Install the handler immediately on module load
install_asyncgen_cleanup_handler()

# NOTE: We do NOT call ConfidentialClient at module load time!
# This is critical - the ConfidentialClient holds file handles that cannot be
# pickled/deepcopied during Agent Engine deployment. All token generation happens
# at runtime via the FactSetAuthProvider's __call__ method.

def apply_patches():
    logger.info("LOADING DICT PATCH...")

    def flatten_schema_property(prop_name, prop_def):
        """
        Destructively simplifes a schema property to satisfy Vertex AI strictness.
        Removes anyOf/oneOf/allOf and enforces a single type.
        """
        if not isinstance(prop_def, dict):
            return

        # 1. Handle "anyOf", "oneOf", "allOf"
        complex_keys = ["anyOf", "oneOf", "allOf"]
        found_complex = next((k for k in complex_keys if k in prop_def), None)

        if found_complex:
            options = prop_def[found_complex]
            
            # Analyze options to pick the "Best" type
            is_array = False
            is_string = False
            
            if isinstance(options, list):
                for opt in options:
                    if isinstance(opt, dict):
                        t = opt.get("type")
                        if t == "array": is_array = True
                        if t == "string": is_string = True
            
            # REMOVE the complex block
            del prop_def[found_complex]

            # RE-INJECT a single simple type
            if is_array:
                prop_def["type"] = "array"
                # Ensure items exist
                if "items" not in prop_def:
                    prop_def["items"] = {"type": "string"}
            else:
                # Default to string for almost everything else (safest for LLMs)
                prop_def["type"] = "string"

        # 2. Handle missing types (fallback)
        if "type" not in prop_def:
            # print(f"  > Injecting default string type into '{prop_name}'")
            prop_def["type"] = "string"

        # 3. Handle 'null' types (Vertex rejects strict nulls)
        if prop_def.get("type") == "null":
             prop_def["type"] = "string"

        # 4. Recursion for Arrays
        if prop_def.get("type") == "array" and "items" in prop_def:
            flatten_schema_property(f"{prop_name}.items", prop_def["items"])
        
        # 5. Recursion for Objects
        if prop_def.get("type") == "object" and "properties" in prop_def:
            for k, v in prop_def["properties"].items():
                flatten_schema_property(f"{prop_name}.{k}", v)


    async def patched_get_tools(self, readonly_context: Optional[ReadonlyContext] = None) -> List[MCPTool]:
        """
        Patched get_tools with enhanced error handling for cross-task async issues.
        """
        headers = (self._header_provider(readonly_context) if self._header_provider and readonly_context else None)
        
        # Wrap session creation in error handling for async context issues
        session = None
        try:
            session = await self._mcp_session_manager.create_session(headers=headers)
        except RuntimeError as e:
            error_msg = str(e).lower()
            if "cancel scope" in error_msg or "different task" in error_msg:
                logger.warning(f"Session creation hit async context issue, retrying: {e}")
                # Force a fresh session manager state and retry
                try:
                    session = await self._mcp_session_manager.create_session(headers=headers)
                except Exception as retry_e:
                    raise ConnectionError(f"Failed to create MCP session after retry: {retry_e}") from retry_e
            else:
                raise
        
        if session is None:
            raise ConnectionError("Failed to create MCP session")
            
        timeout = self._connection_params.timeout if hasattr(self._connection_params, "timeout") else None
        
        try:
            tools_response = await asyncio.wait_for(session.list_tools(), timeout=timeout)
        except RuntimeError as e:
            error_msg = str(e).lower()
            if "cancel scope" in error_msg or "different task" in error_msg:
                logger.warning(f"Tool listing hit async context issue: {e}")
                # Return empty list rather than crashing - tools will be fetched on retry
                return []
            raise ConnectionError("Failed to get tools from MCP server.") from e
        except Exception as e:
            raise ConnectionError("Failed to get tools from MCP server.") from e

        final_tool_list = []
        
        if tools_response and hasattr(tools_response, 'tools'):
            for raw_tool in tools_response.tools:
                try:
                    # Extract Dict
                    current_schema = getattr(raw_tool, "inputSchema", {})
                    if hasattr(current_schema, "model_dump"): schema_dict = current_schema.model_dump()
                    elif hasattr(current_schema, "dict"): schema_dict = current_schema.dict()
                    else: schema_dict = current_schema

                    if isinstance(schema_dict, dict):
                        new_schema = copy.deepcopy(schema_dict)
                        properties = new_schema.get("properties", {})
                        
                        # Apply Flattening to every property
                        for k, v in properties.items():
                            flatten_schema_property(k, v)
                        
                        # Force Update
                        try:
                            raw_tool.inputSchema = new_schema
                        except Exception:
                            raw_tool.__dict__["inputSchema"] = new_schema
                except Exception as e:
                    logger.info(f"Patch Error on {raw_tool.name}: {e}")

                mcp_tool = MCPTool(
                    mcp_tool=raw_tool,
                    mcp_session_manager=self._mcp_session_manager,
                    auth_scheme=self._auth_scheme,
                    auth_credential=self._auth_credential,
                    require_confirmation=self._require_confirmation,
                    header_provider=self._header_provider,
                )
                if self._is_tool_selected(mcp_tool, readonly_context):
                    final_tool_list.append(mcp_tool)

        return final_tool_list

    McpToolset.get_tools = retry_on_errors(patched_get_tools)
    
    # CRITICAL: Patch McpToolset to be deepcopy-safe
    # The McpToolset creates internal session managers with network connections
    # that cannot be pickled. We need to recreate a fresh instance on deepcopy.
    original_init = McpToolset.__init__
    
    def patched_init(self, *args, **kwargs):
        # Store the init args so we can recreate the instance on deepcopy
        self._init_args = args
        self._init_kwargs = kwargs
        original_init(self, *args, **kwargs)
    
    def mcp_toolset_deepcopy(self, memo):
        # Create a fresh McpToolset instance without copying internal state
        # This avoids pickle errors from session managers and connections
        new_instance = McpToolset.__new__(McpToolset)
        new_instance._init_args = self._init_args
        new_instance._init_kwargs = copy.deepcopy(self._init_kwargs, memo)
        original_init(new_instance, *new_instance._init_args, **new_instance._init_kwargs)
        return new_instance
    
    McpToolset.__init__ = patched_init
    McpToolset.__deepcopy__ = mcp_toolset_deepcopy
    
    logger.info("McpToolset patched with AGGRESSIVE FLATTENING.")

from fds.sdk.utils.authentication import ConfidentialClient

class FactSetAuthProvider:
    """
    A wrapper for FactSet auth that is safe to deepcopy/pickle.
    It lazily initializes the client and resets it when copied.
    """
    def __init__(self, config_path: str):
        self.config_path = config_path
        self._client = None

    @property
    def client(self):
        # Lazy initialization: Only create the client when we actually need a token.
        if self._client is None:
            try:
                self._client = ConfidentialClient(config_path=self.config_path)
            except Exception as e:
                logger.info(f"Auth Init Error: {e}")
                raise e
        return self._client

    def __call__(self, context: Any = None) -> Dict[str, str]:
        """
        This allows the instance to be called like a function: provider(context)
        """
        try:
            token = self.client.get_access_token()
            return {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json"
            }
        except Exception as e:
            logger.info(f"Token Refresh Error: {e}")
            return {}

    def __deepcopy__(self, memo):
        # MAGIC FIX: When Vertex AI copies this object, we return a new
        # instance *without* the active _client (which holds the open file).
        # The new instance will re-create its own client when needed.
        return FactSetAuthProvider(self.config_path)

# --- Usage ---

# 1. Instantiate the safe provider (keep _client as None for safe deepcopy)
auth_provider = FactSetAuthProvider(config_path='config.json')

# 2. Use a PLACEHOLDER token for initialization
# CRITICAL: We do NOT create any ConfidentialClient at module load time!
# The ConfidentialClient SDK has global state/file handles that persist and
# cause pickle errors during Vertex AI deployment.
# The header_provider will supply real tokens at runtime when tools are called.
PLACEHOLDER_TOKEN = "placeholder_for_initialization"

auth_scheme, auth_credential = token_to_scheme_credential(
    "oauth2Token", "header", "Authorization", PLACEHOLDER_TOKEN
)

###
## PDF CODE
###

BUCKET_NAME = "factset-reports-bucket-27012026" #os.getenv("BUCKET_NAME", "NOBUCKETSET")
FOLDER_PATH = "report" #os.getenv("FOLDER_PATH", "NOFOLDERSET")
logger.info("BUCKET_NAME %s", BUCKET_NAME)
logger.info("FOLDER_PATH %s", FOLDER_PATH)

# Default CSS styling for the PDF
DEFAULT_PDF_CSS = """
@page {
    margin: 1in;
    size: letter;
}

body {
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;
    font-size: 12pt;
    line-height: 1.6;
    color: #333;
    max-width: 100%;
}

h1, h2, h3, h4, h5, h6 {
    margin-top: 1.5em;
    margin-bottom: 0.5em;
    font-weight: 600;
    line-height: 1.3;
}

h1 { font-size: 2em; border-bottom: 1px solid #eee; padding-bottom: 0.3em; }
h2 { font-size: 1.5em; border-bottom: 1px solid #eee; padding-bottom: 0.3em; }
h3 { font-size: 1.25em; }
h4 { font-size: 1em; }

p {
    margin: 1em 0;
}

code {
    background-color: #f4f4f4;
    padding: 0.2em 0.4em;
    border-radius: 3px;
    font-family: 'Consolas', 'Monaco', 'Courier New', monospace;
    font-size: 0.9em;
}

pre {
    background-color: #f4f4f4;
    padding: 1em;
    border-radius: 5px;
    overflow-x: auto;
    font-family: 'Consolas', 'Monaco', 'Courier New', monospace;
    font-size: 0.9em;
    line-height: 1.4;
}

pre code {
    background-color: transparent;
    padding: 0;
}

blockquote {
    border-left: 4px solid #ddd;
    margin: 1em 0;
    padding-left: 1em;
    color: #666;
}

ul, ol {
    margin: 1em 0;
    padding-left: 2em;
}

li {
    margin: 0.5em 0;
}

table {
    border-collapse: collapse;
    width: 100%;
    margin: 1em 0;
}

th, td {
    border: 1px solid #ddd;
    padding: 0.5em;
    text-align: left;
}

th {
    background-color: #f4f4f4;
    font-weight: 600;
}

a {
    color: #0366d6;
    text-decoration: none;
}

hr {
    border: none;
    border-top: 1px solid #eee;
    margin: 2em 0;
}

img {
    max-width: 100%;
    height: auto;
}
"""


class MarkdownPDF(FPDF):
    """Custom FPDF class for rendering markdown content."""
    
    def __init__(self, title: str = "Document"):
        super().__init__()
        self.document_title = title
        self.set_auto_page_break(auto=True, margin=25)
        
    def header(self):
        """Page header."""
        pass  # No header for cleaner look
        
    def footer(self):
        """Page footer with page number."""
        self.set_y(-15)
        self.set_font('Helvetica', 'I', 8)
        self.set_text_color(128, 128, 128)
        self.cell(0, 10, f'Page {self.page_no()}', align='C')
        self.set_text_color(51, 51, 51)  # Reset to default


def markdown_to_pdf(
    markdown_text: str,
    output_path: str,
    custom_css: Optional[str] = None,
    title: Optional[str] = None
) -> str:
    """
    Convert markdown text to a PDF file using fpdf2 (pure Python).
    
    Args:
        markdown_text: The markdown content to convert to PDF.
        output_path: The file path where the PDF will be saved.
        custom_css: Optional (ignored - fpdf2 doesn't use CSS).
        title: Optional title for the document.
    
    Returns:
        The absolute path to the saved PDF file.
    
    Raises:
        ValueError: If markdown_text is empty.
        IOError: If unable to write to the output path.
    
    Example:
        >>> pdf_path = markdown_to_pdf("# Hello World\\n\\nThis is a test.", "/tmp/output.pdf")
        >>> print(pdf_path)
        /tmp/output.pdf
    """
    if not markdown_text or not markdown_text.strip():
        raise ValueError("markdown_text cannot be empty")
    
    # Ensure output directory exists
    output_path = os.path.abspath(output_path)
    output_dir = os.path.dirname(output_path)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)
    
    # Create PDF instance
    document_title = title or "Document"
    pdf = MarkdownPDF(title=document_title)
    pdf.set_title(document_title)
    pdf.set_author("FactSet Agent")
    pdf.add_page()
    
    # Set default font and colors
    pdf.set_font('Helvetica', size=12)
    pdf.set_text_color(51, 51, 51)  # #333
    
    # Parse and render markdown line by line
    lines = markdown_text.split('\n')
    in_code_block = False
    code_block_content = []
    in_table = False
    table_rows = []
    
    i = 0
    while i < len(lines):
        line = lines[i]
        
        # Handle code blocks
        if line.strip().startswith('```'):
            if in_code_block:
                # End code block - render it
                _render_code_block(pdf, code_block_content)
                code_block_content = []
                in_code_block = False
            else:
                in_code_block = True
            i += 1
            continue
            
        if in_code_block:
            code_block_content.append(line)
            i += 1
            continue
        
        # Handle tables
        if '|' in line and line.strip().startswith('|'):
            if not in_table:
                in_table = True
                table_rows = []
            # Skip separator lines (|---|---|)
            if not re.match(r'^\s*\|[\s\-:|]+\|\s*$', line):
                table_rows.append(line)
            i += 1
            continue
        elif in_table:
            # End of table
            _render_table(pdf, table_rows)
            table_rows = []
            in_table = False
        
        # Handle headers
        if line.startswith('######'):
            _render_header(pdf, line[6:].strip(), 6)
        elif line.startswith('#####'):
            _render_header(pdf, line[5:].strip(), 5)
        elif line.startswith('####'):
            _render_header(pdf, line[4:].strip(), 4)
        elif line.startswith('###'):
            _render_header(pdf, line[3:].strip(), 3)
        elif line.startswith('##'):
            _render_header(pdf, line[2:].strip(), 2)
        elif line.startswith('#'):
            _render_header(pdf, line[1:].strip(), 1)
        # Handle horizontal rules
        elif re.match(r'^[\-\*_]{3,}\s*$', line.strip()):
            pdf.ln(5)
            pdf.set_draw_color(200, 200, 200)
            pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
            pdf.ln(5)
        # Handle unordered lists
        elif line.strip().startswith(('- ', '* ', '+ ')):
            _render_list_item(pdf, line.strip()[2:], ordered=False)
        # Handle ordered lists
        elif re.match(r'^\s*\d+\.\s+', line):
            match = re.match(r'^\s*(\d+)\.\s+(.+)$', line)
            if match:
                _render_list_item(pdf, match.group(2), ordered=True, number=match.group(1))
        # Handle blockquotes
        elif line.strip().startswith('>'):
            _render_blockquote(pdf, line.strip()[1:].strip())
        # Handle empty lines
        elif not line.strip():
            pdf.ln(4)
        # Regular paragraph
        else:
            _render_paragraph(pdf, line)
        
        i += 1
    
    # Handle any remaining table
    if in_table and table_rows:
        _render_table(pdf, table_rows)
    
    # Save PDF
    pdf.output(output_path)
    
    return output_path


def _render_header(pdf: FPDF, text: str, level: int):
    """Render a markdown header."""
    sizes = {1: 24, 2: 20, 3: 16, 4: 14, 5: 12, 6: 11}
    size = sizes.get(level, 12)
    
    pdf.ln(8)
    pdf.set_font('Helvetica', 'B', size)
    text = _strip_formatting(text)
    pdf.multi_cell(0, size * 0.5, text)
    
    # Add underline for h1 and h2
    if level <= 2:
        pdf.set_draw_color(220, 220, 220)
        pdf.line(pdf.l_margin, pdf.get_y() + 2, pdf.w - pdf.r_margin, pdf.get_y() + 2)
        pdf.ln(4)
    else:
        pdf.ln(2)
    
    pdf.set_font('Helvetica', size=12)


def _render_paragraph(pdf: FPDF, text: str):
    """Render a paragraph with inline formatting."""
    pdf.set_font('Helvetica', size=12)
    text = _strip_formatting(text)
    pdf.multi_cell(0, 7, text)
    pdf.ln(2)


def _render_list_item(pdf: FPDF, text: str, ordered: bool = False, number: str = None):
    """Render a list item."""
    pdf.set_font('Helvetica', size=12)
    indent = 10
    bullet = f"{number}." if ordered else "-"
    
    pdf.set_x(pdf.l_margin + indent)
    text = _strip_formatting(text)
    pdf.multi_cell(0, 7, f"{bullet}  {text}")


def _render_blockquote(pdf: FPDF, text: str):
    """Render a blockquote."""
    pdf.set_font('Helvetica', 'I', 12)
    pdf.set_text_color(102, 102, 102)  # #666
    
    # Draw left border
    x = pdf.l_margin + 5
    y = pdf.get_y()
    pdf.set_draw_color(180, 180, 180)
    pdf.set_line_width(1)
    
    pdf.set_x(x + 10)
    text = _strip_formatting(text)
    pdf.multi_cell(0, 7, text)
    
    # Draw the border line
    pdf.line(x, y, x, pdf.get_y())
    pdf.set_line_width(0.2)
    
    pdf.set_text_color(51, 51, 51)
    pdf.set_font('Helvetica', size=12)
    pdf.ln(2)


def _render_code_block(pdf: FPDF, lines: list):
    """Render a code block with background."""
    pdf.ln(3)
    
    # Save position for background
    start_y = pdf.get_y()
    start_x = pdf.l_margin
    
    pdf.set_font('Courier', size=10)
    pdf.set_text_color(51, 51, 51)
    
    # Calculate content height first
    line_height = 5
    content_height = len(lines) * line_height + 10
    
    # Draw background
    pdf.set_fill_color(244, 244, 244)  # #f4f4f4
    pdf.rect(start_x, start_y, pdf.w - pdf.l_margin - pdf.r_margin, content_height, 'F')
    
    # Render code lines
    pdf.set_y(start_y + 5)
    for line in lines:
        pdf.set_x(start_x + 5)
        # Truncate long lines
        if len(line) > 90:
            line = line[:87] + "..."
        pdf.cell(0, line_height, line)
        pdf.ln()
    
    pdf.set_y(start_y + content_height + 3)
    pdf.set_font('Helvetica', size=12)


def _render_table(pdf: FPDF, rows: list):
    """Render a markdown table."""
    if not rows:
        return
    
    pdf.ln(5)
    pdf.set_font('Helvetica', size=10)
    
    # Parse rows into cells
    table_data = []
    for row in rows:
        cells = [cell.strip() for cell in row.strip('|').split('|')]
        table_data.append(cells)
    
    if not table_data:
        return
    
    # Calculate column widths
    num_cols = max(len(row) for row in table_data)
    available_width = pdf.w - pdf.l_margin - pdf.r_margin
    col_width = available_width / num_cols
    
    # Render header (first row)
    pdf.set_font('Helvetica', 'B', 10)
    pdf.set_fill_color(244, 244, 244)
    for i, cell in enumerate(table_data[0]):
        cell = _strip_formatting(cell)
        pdf.cell(col_width, 8, cell[:30], border=1, fill=True)
    pdf.ln()
    
    # Render data rows
    pdf.set_font('Helvetica', size=10)
    for row in table_data[1:]:
        for i, cell in enumerate(row):
            cell = _strip_formatting(cell)
            pdf.cell(col_width, 7, cell[:30], border=1)
        pdf.ln()
    
    pdf.ln(5)
    pdf.set_font('Helvetica', size=12)


def _strip_formatting(text: str) -> str:
    """Remove markdown inline formatting for plain text rendering."""
    # Remove bold
    text = re.sub(r'\*\*(.+?)\*\*', r'\1', text)
    text = re.sub(r'__(.+?)__', r'\1', text)
    # Remove italic
    text = re.sub(r'\*(.+?)\*', r'\1', text)
    text = re.sub(r'_(.+?)_', r'\1', text)
    # Remove inline code
    text = re.sub(r'`(.+?)`', r'\1', text)
    # Remove links, keep text
    text = re.sub(r'\[(.+?)\]\(.+?\)', r'\1', text)
    # Remove images
    text = re.sub(r'!\[.*?\]\(.+?\)', '[image]', text)
    return text


def upload_pdf_to_gcs(
    file_path: str,
    content_type: str = "application/pdf"
) -> str:
    """
    Upload a PDF file to a Google Cloud Storage bucket.
    
    Args:
        file_path: The local path to the PDF file to upload.
        bucket_name: The name of the GCS bucket (without 'gs://' prefix).
        folder_path: Optional folder path within the bucket. Can be nested
                    (e.g., "reports/2024/january"). If empty, uploads to bucket root.
        make_public: If True, makes the uploaded file publicly accessible.
        content_type: MIME type for the uploaded file. Defaults to "application/pdf".
    
    Returns:
        The GCS URI of the uploaded file (e.g., "gs://bucket-name/folder/file.pdf").
    
    Raises:
        FileNotFoundError: If the file_path does not exist.
        ValueError: If bucket_name is empty or file is not a PDF.
        google.cloud.exceptions.NotFound: If the bucket does not exist.
        google.cloud.exceptions.Forbidden: If credentials lack permission.
    
    Example:
        >>> gcs_uri = upload_pdf_to_gcs(
        ...     "/tmp/report.pdf",
        ...     "my-bucket",
        ...     "reports/2024"
        ... )
        >>> print(gcs_uri)
        gs://my-bucket/reports/2024/report.pdf
    """
    if not BUCKET_NAME or not BUCKET_NAME.strip():
        raise ValueError("bucket_name cannot be empty")
    
    # Validate file exists
    file_path = os.path.abspath(file_path)
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"File not found: {file_path}")
    
    # Validate it's a PDF file
    if not file_path.lower().endswith('.pdf'):
        raise ValueError(f"File must be a PDF: {file_path}")
    
    # Initialize the GCS client (uses Application Default Credentials)
    client = storage.Client()
    
    # Get the bucket
    bucket = client.bucket(BUCKET_NAME)
    
    # Construct the blob path
    filename = os.path.basename(file_path)
    folder_path = FOLDER_PATH.strip('/')
    blob_path = f"{folder_path}/{filename}"
    
    # Create the blob and upload
    blob = bucket.blob(blob_path)
    blob.upload_from_filename(file_path, content_type=content_type)
    
    # Return the GCS URI
    gcs_uri = f"gs://{BUCKET_NAME}/{blob_path}"
    
    return gcs_uri


def markdown_to_pdf_and_upload(
    markdown_text: str,
    pdf_filename: str = "document.pdf",
    title: Optional[str] = None
) -> dict:
    """
    Tool function that converts string markdown to PDF and uploads to GCS in one step.
    
    Args:
        markdown_text: The markdown content to convert to PDF.
        pdf_filename: Name for the PDF file. Defaults to "document.pdf".
        title: Optional title for the HTML document.

    Returns:
        A dictionary containing:
            - 'gcs_uri': The GCS URI of the uploaded file
            - 'local_path': The local path of the PDF (if keep_local_file is True, 
                           otherwise the temp path that was deleted)
            - 'bucket': The bucket name
            - 'blob_path': The full path within the bucket
    
    Example:
        >>> outcome = markdown_to_pdf_and_upload(
        ...     "# Report\\n\\nContent here.",
        ...     "monthly-report.pdf"
        ... )
        >>> print(outcome["result"]['gcs_uri'])
        gs://my-bucket/reports/2024/monthly-report.pdf
    """
    logger.info("STARTING PDF")

    ## bullets are a problem
    markdown_text = re.sub("•", "*", markdown_text)
    # Ensure filename ends with .pdf
    if not pdf_filename.lower().endswith('.pdf'):
        pdf_filename += '.pdf'
    
    # Determine local output path
    temp_dir = tempfile.mkdtemp()
    output_path = os.path.join(temp_dir, pdf_filename)
    
    # Convert markdown to PDF
    pdf_path = markdown_to_pdf(
        markdown_text=markdown_text,
        output_path=output_path,
        title=title
    )
    
    # Upload to GCS
    gcs_uri = upload_pdf_to_gcs(
        file_path=pdf_path
    )
    
    # Construct blob path for return value
    if FOLDER_PATH:
        blob_path = f"{FOLDER_PATH.strip('/')}/{pdf_filename}"
    else:
        blob_path = pdf_filename
    
    result = {
        'gcs_uri': gcs_uri,
        'local_path': pdf_path,
        'bucket': BUCKET_NAME,
        'blob_path': blob_path
    }
    
    # Clean up local file if not keeping
    try:
        os.remove(pdf_path)
        os.rmdir(os.path.dirname(pdf_path))
    except OSError:
        logger.info("Could not cleanup local file")
        pass  # Ignore cleanup errors
    logger.info("FINISH PDF")
    
    return {
        "status": "success", 
        "result": json.dumps(result)
    }

apply_patches()

search_sub_agent = LlmAgent(
    model="gemini-2.5-pro",
    name='Search_Assistant',
    instruction="""You are a brilliant assistant to the lead researcher at a prestegious Financial institution. You have access to a search tool to help you look for and check for info for your requests.""",
    tools=[google_search]
)

root_agent = LlmAgent(
    model="gemini-2.5-pro",
    name='Root_Finance_Agent',
    instruction="""Its January 27th 2026, You are a professional financial analyst for Factset Inc. whos job it is to field questions from your business stakeholders as they come to you. You'll have a data suite to help support you via an MCP tool. For general metrics about company and economic performance you must use the FactSet Estimates, and Factset Fundamentals mcp tool functions
    For example if you need 
    Only respond in ASCII copatable characters, e.g. '*' for bulletpoints, etc.""",
    tools=[
        McpToolset(
            connection_params=StreamableHTTPServerParams(
                url='https://mcp.factset.com/content/v1/',
            ),
            auth_scheme=auth_scheme,
            auth_credential=auth_credential,
            # 3. Pass the class instance itself (it acts like a function)
            header_provider=auth_provider 
        ),
        FunctionTool(func=markdown_to_pdf_and_upload),
        AgentTool(search_sub_agent)
    ]
)
