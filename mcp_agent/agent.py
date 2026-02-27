import logging
import os
from google.adk.agents.llm_agent import LlmAgent
from google.adk.tools import FunctionTool
from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPServerParams
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
from google.adk.tools.openapi_tool.auth.auth_helpers import token_to_scheme_credential
from google.adk.tools import google_search
from google.adk.tools.agent_tool import AgentTool
from dotenv import load_dotenv

# Import refactored modules
from mcp_agent.utils.patches import apply_patches
from mcp_agent.utils.pdf import markdown_to_pdf_and_upload
from mcp_agent.auth.factset import FactSetAuthProvider

load_dotenv()
# Enable logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Check if we are running in a restricted environment (like Agent Engine)
# If so, we might need to adjust paths or permissions


# Apply ADK/Vertex fixes
apply_patches()

# --- Auth Setup ---
PLACEHOLDER_TOKEN = "placeholder_for_initialization"

# Helper to find config relative to this file
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
config_path = os.path.join(BASE_DIR, "config.json")


# Initialize Auth Provider
auth_provider = FactSetAuthProvider(config_path=config_path)

auth_scheme, auth_credential = token_to_scheme_credential(
    "oauth2Token", "header", "Authorization", PLACEHOLDER_TOKEN
)

# --- Agents Setup ---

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
            header_provider=auth_provider 
        ),
        FunctionTool(func=markdown_to_pdf_and_upload),
        AgentTool(search_sub_agent)
    ]
)
