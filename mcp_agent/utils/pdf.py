import logging
import re
import os
import tempfile
import json
from typing import Optional, List
from fpdf import FPDF
from google.cloud import storage

logger = logging.getLogger(__name__)

BUCKET_NAME = os.getenv("BUCKET_NAME", "factset-reports-bucket-27012026")
FOLDER_PATH = os.getenv("FOLDER_PATH", "report")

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

def markdown_to_pdf(
    markdown_text: str,
    output_path: str,
    custom_css: Optional[str] = None,
    title: Optional[str] = None
) -> str:
    """Convert markdown text to a PDF file using fpdf2."""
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
            if not re.match(r'^\s*\|[\s\-:|]+\|\s*$', line):
                table_rows.append(line)
            i += 1
            continue
        elif in_table:
            _render_table(pdf, table_rows)
            table_rows = []
            in_table = False
        
        # Handle headers
        if line.startswith('#'):
            level = 0
            for char in line:
                if char == '#': level += 1
                else: break
            if 1 <= level <= 6:
                _render_header(pdf, line[level:].strip(), level)
        elif re.match(r'^[\-\*_]{3,}\s*$', line.strip()):
            pdf.ln(5)
            pdf.set_draw_color(200, 200, 200)
            pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
            pdf.ln(5)
        elif line.strip().startswith(('- ', '* ', '+ ')):
            _render_list_item(pdf, line.strip()[2:], ordered=False)
        elif re.match(r'^\s*\d+\.\s+', line):
            match = re.match(r'^\s*(\d+)\.\s+(.+)$', line)
            if match:
                _render_list_item(pdf, match.group(2), ordered=True, number=match.group(1))
        elif line.strip().startswith('>'):
            _render_blockquote(pdf, line.strip()[1:].strip())
        elif not line.strip():
            pdf.ln(4)
        else:
            _render_paragraph(pdf, line)
        
        i += 1
    
    if in_table and table_rows:
        _render_table(pdf, table_rows)
    
    pdf.output(output_path)
    return output_path

def upload_pdf_to_gcs(file_path: str) -> str:
    """Upload PDF to GCS."""
    bucket_name = BUCKET_NAME
    folder_path = FOLDER_PATH
    
    logger.info("Uploading %s to bucket %s folder %s", file_path, bucket_name, folder_path)
    
    storage_client = storage.Client()
    bucket = storage_client.bucket(bucket_name)
    
    filename = os.path.basename(file_path)
    if folder_path:
        blob_path = f"{folder_path.strip('/')}/{filename}"
    else:
        blob_path = filename
        
    blob = bucket.blob(blob_path)
    blob.upload_from_filename(file_path)
    
    gcs_uri = f"gs://{bucket_name}/{blob_path}"
    logger.info("File uploaded to %s", gcs_uri)
    return gcs_uri

def markdown_to_pdf_and_upload(
    markdown_text: str,
    pdf_filename: str = "document.pdf",
    title: Optional[str] = None
) -> dict:
    """Convert markdown to PDF and upload to GCS."""
    logger.info("STARTING PDF")
    markdown_text = re.sub("•", "*", markdown_text)
    
    if not pdf_filename.lower().endswith('.pdf'):
        pdf_filename += '.pdf'
    
    temp_dir = tempfile.mkdtemp()
    output_path = os.path.join(temp_dir, pdf_filename)
    
    pdf_path = markdown_to_pdf(
        markdown_text=markdown_text,
        output_path=output_path,
        title=title
    )
    
    gcs_uri = upload_pdf_to_gcs(file_path=pdf_path)
    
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
    
    try:
        os.remove(pdf_path)
        os.rmdir(os.path.dirname(pdf_path))
    except OSError:
        pass
        
    logger.info("FINISH PDF")
    
    return {
        "status": "success", 
        "result": json.dumps(result)
    }
