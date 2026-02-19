from typing import Dict, Any, List, Optional
from google.adk.agents.llm_agent import LlmAgent
from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPServerParams
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
from google.adk.tools.openapi_tool.auth.auth_helpers import token_to_scheme_credential
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.tools.mcp_tool.mcp_tool import MCPTool
from google.adk.tools.mcp_tool.mcp_session_manager import retry_on_errors
import asyncio
from google.adk.sessions import InMemorySessionService
from google.genai import types
from google import adk
from fds.sdk.utils.authentication import ConfidentialClient # Assuming you use the SDK for auth

import os
import tempfile
from pathlib import Path
from typing import Optional

import markdown
from weasyprint import HTML, CSS
from google.cloud import storage

from dotenv import load_dotenv
load_dotenv()

# NOTE: We do NOT call ConfidentialClient at module load time!
# This is critical - the ConfidentialClient holds file handles that cannot be
# pickled/deepcopied during Agent Engine deployment. All token generation happens
# at runtime via the FactSetAuthProvider's __call__ method.

import copy
from typing import Dict, Any, List, Optional
# Keep your other existing imports

import copy
import json
from typing import Dict, Any, List, Optional
# ... keep your existing imports ...

def apply_patches():
    print("LOADING DICT PATCH...")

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
        headers = (self._header_provider(readonly_context) if self._header_provider and readonly_context else None)
        session = await self._mcp_session_manager.create_session(headers=headers)
        timeout = self._connection_params.timeout if hasattr(self._connection_params, "timeout") else None
        
        try:
            tools_response = await asyncio.wait_for(session.list_tools(), timeout=timeout)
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
                    print(f"Patch Error on {raw_tool.name}: {e}")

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
    
    print("McpToolset patched with AGGRESSIVE FLATTENING.")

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
                print(f"Auth Init Error: {e}")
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
            print(f"Token Refresh Error: {e}")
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

BUCKET_NAME = os.getenv("BUCKET_NAME", "NOBUCKETSET")
FOLDER_PATH = os.getenv("FOLDER_PATH", "NOFOLDERSET")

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


def markdown_to_pdf(
    markdown_text: str,
    output_path: str,
    custom_css: Optional[str] = None,
    title: Optional[str] = None
) -> str:
    """
    Convert markdown text to a PDF file.
    
    Args:
        markdown_text: The markdown content to convert to PDF.
        output_path: The file path where the PDF will be saved.
        custom_css: Optional custom CSS styling for the PDF. If not provided,
                   default styling will be used.
        title: Optional title for the HTML document.
    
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
    
    # Convert markdown to HTML
    md = markdown.Markdown(
        extensions=[
            'markdown.extensions.fenced_code',
            'markdown.extensions.tables',
            'markdown.extensions.toc',
            'markdown.extensions.nl2br',
            'markdown.extensions.sane_lists',
        ]
    )
    html_content = md.convert(markdown_text)
    
    # Wrap in full HTML document
    document_title = title or "Document"
    full_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{document_title}</title>
</head>
<body>
{html_content}
</body>
</html>"""
    
    # Use custom CSS or default
    css_content = custom_css if custom_css else DEFAULT_PDF_CSS
    
    # Convert HTML to PDF using WeasyPrint
    html = HTML(string=full_html)
    css = CSS(string=css_content)
    html.write_pdf(output_path, stylesheets=[css])
    
    return output_path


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
    bucket_name: str,
    folder_path: str = "",
    pdf_filename: str = "document.pdf",
    custom_css: Optional[str] = None,
    title: Optional[str] = None,
    make_public: bool = False,
    keep_local_file: bool = False,
    local_output_path: Optional[str] = None
) -> dict:
    """
    Convenience function that converts markdown to PDF and uploads to GCS in one step.
    
    Args:
        markdown_text: The markdown content to convert to PDF.
        bucket_name: The name of the GCS bucket.
        folder_path: Optional folder path within the bucket.
        pdf_filename: Name for the PDF file. Defaults to "document.pdf".
        custom_css: Optional custom CSS styling for the PDF.
        title: Optional title for the HTML document.
        make_public: If True, makes the uploaded file publicly accessible.
        keep_local_file: If True, keeps the local PDF file after upload.
        local_output_path: Optional path for the local PDF file. If not provided,
                          uses a temporary directory.
    
    Returns:
        A dictionary containing:
            - 'gcs_uri': The GCS URI of the uploaded file
            - 'local_path': The local path of the PDF (if keep_local_file is True, 
                           otherwise the temp path that was deleted)
            - 'bucket': The bucket name
            - 'blob_path': The full path within the bucket
    
    Example:
        >>> result = markdown_to_pdf_and_upload(
        ...     "# Report\\n\\nContent here.",
        ...     "my-bucket",
        ...     "reports/2024",
        ...     "monthly-report.pdf"
        ... )
        >>> print(result['gcs_uri'])
        gs://my-bucket/reports/2024/monthly-report.pdf
    """
    # Ensure filename ends with .pdf
    if not pdf_filename.lower().endswith('.pdf'):
        pdf_filename += '.pdf'
    
    # Determine local output path
    if local_output_path:
        output_path = os.path.abspath(local_output_path)
    else:
        temp_dir = tempfile.mkdtemp()
        output_path = os.path.join(temp_dir, pdf_filename)
    
    try:
        # Convert markdown to PDF
        pdf_path = markdown_to_pdf(
            markdown_text=markdown_text,
            output_path=output_path,
            custom_css=custom_css,
            title=title
        )
        
        # Upload to GCS
        gcs_uri = upload_pdf_to_gcs(
            file_path=pdf_path,
            bucket_name=bucket_name,
            folder_path=folder_path,
            make_public=make_public
        )
        
        # Construct blob path for return value
        if folder_path:
            blob_path = f"{folder_path.strip('/')}/{pdf_filename}"
        else:
            blob_path = pdf_filename
        
        result = {
            'gcs_uri': gcs_uri,
            'local_path': pdf_path,
            'bucket': bucket_name,
            'blob_path': blob_path
        }
        
        # Clean up local file if not keeping
        if not keep_local_file and not local_output_path:
            try:
                os.remove(pdf_path)
                os.rmdir(os.path.dirname(pdf_path))
            except OSError:
                pass  # Ignore cleanup errors
        
        return result
        
    except Exception as e:
        # Clean up temp file on error
        if not local_output_path and os.path.exists(output_path):
            try:
                os.remove(output_path)
                os.rmdir(os.path.dirname(output_path))
            except OSError:
                pass
        raise

apply_patches()

root_agent = LlmAgent(
    model="gemini-2.5-pro",
    name='Assistant',
    instruction="""Its 2026, You are a professional financial analyst for Factset Inc. whos job it is to field questions from your buisienss stakeholders as they come to you. You'll have a data suite to help support you via MCP tool.""",
    tools=[
        McpToolset(
            connection_params=StreamableHTTPServerParams(
                url='https://mcp.factset.com/content/v1/',
            ),
            auth_scheme=auth_scheme,
            auth_credential=auth_credential,
            # 3. Pass the class instance itself (it acts like a function)
            header_provider=auth_provider 
        )
    ]
)

### OLD VERSIONS BELOW



# ... [Keep your imports and apply_patches() function exactly as they are] ...

# 1. Instantiate the Client ONCE.
# We do this globally so we don't reconnect/re-read configs on every single tool call.
# try:
#     # This client manages its own internal timer and refresh logic.
#     fds_auth_client = ConfidentialClient(config_path='config.json')
# except Exception as e:
#     print(f"CRITICAL: Failed to initialize Auth Client: {e}")
#     fds_auth_client = None

# # 2. Create a Dynamic Header Provider
# def auth_header(context: ReadonlyContext) -> Dict[str, str]:
#     """
#     Called by McpToolset immediately before every tool execution or discovery.
#     This ensures we always have a fresh token.
#     """
#     if not fds_auth_client:
#         print("Error: Auth client is not available.")
#         return {}

#     try:
#         # The SDK checks if the current token is valid. 
#         # If expired, it automatically refreshes it here.
#         fresh_token = fds_auth_client.get_access_token()
        
#         return {
#             "Authorization": f"Bearer {fresh_token}",
#             "Content-Type": "application/json"
#         }
#     except Exception as e:
#         print(f"Error refreshing token during execution: {e}")
#         # Depending on your retry logic, you might want to raise e here
#         return {}

# # 3. Setup Initial Credential (Optional/Placeholder)
# # Some ADK versions verify credentials at startup. We can fetch one initial token
# # to satisfy the initialization, but the `header_provider` will override it during use.
# initial_token = fds_auth_client.get_access_token() if fds_auth_client else "initial_dummy"

# auth_scheme, auth_credential = token_to_scheme_credential(
#     "oauth2Token", "header", "Authorization", initial_token
# )

# # ... [Your apply_patches() call goes here] ...
# apply_patches()

# # 4. Initialize Agent with the Dynamic Provider
# root_agent = LlmAgent(
#     model="gemini-3-flash-preview",
#     name='Assistant',
#     instruction="""You are a professional financial analyst with access to real-time financial analysis tool by factset.""",
#     tools=[
#         McpToolset(
#             connection_params=StreamableHTTPServerParams(
#                 url='https://mcp.factset.com/content/v1/',
#             ),
#             # This credential satisfies the constructor...
#             auth_scheme=auth_scheme,
#             auth_credential=auth_credential,
#             # ...but this PROVIDER injects the fresh token on every call.
#             header_provider=auth_header 
#         )
#     ]
# )

# ### 
# auth_scheme, auth_credential = token_to_scheme_credential(
#     "oauth2Token", "header", "Authorization", token
# )

# def auth_header(context: ReadonlyContext) -> Dict[str, str]:
#     return {
#         "Authorization": f"Bearer {token}",
#         "Content-Type": "application/json"
#     }

# apply_patches()

# root_agent = LlmAgent(
#     model="gemini-3-flash-preview",
#     name='Assistant',
#     instruction="""You are a professional financial analyst with access to real-time financial analysis tool by factset.""",
#     tools=[
#         McpToolset(
#             connection_params=StreamableHTTPServerParams(
#                 url='https://mcp.factset.com/content/v1/',
#             ),
#             auth_scheme=auth_scheme,
#             auth_credential=auth_credential,
#             header_provider=auth_header
#         )
#     ]
# )


## agent_engine = vertexai.agent_engines.get('projects/997084153847/locations/us-central1/reasoningEngines/7401926571839193088')