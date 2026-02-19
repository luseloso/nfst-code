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

from dotenv import load_dotenv
load_dotenv()

def get_token():
    try:
        # If you don't want to use the SDK, just paste your raw token string here
        client = ConfidentialClient(config_path='config.json')
        return client.get_access_token()
    except Exception as e:
        print(f"Error getting token: {e}")
        return None

token = get_token()

import copy
from typing import Dict, Any, List, Optional
# Keep your other existing imports

import copy
import json
from typing import Dict, Any, List, Optional
# ... keep your existing imports ...

def apply_patches():
    print("LOADING AGGRESSIVE FLATTENING PATCH...")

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
            # print(f"  > Flattening complex type '{found_complex}' in '{prop_name}'")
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

# 1. Instantiate the safe provider
auth_provider = FactSetAuthProvider(config_path='config.json')

# 2. Get an initial token just for the 'token_to_scheme_credential' setup
# (We can use a temp client or the provider to get one string for init)
initial_token = auth_provider.client.get_access_token()

auth_scheme, auth_credential = token_to_scheme_credential(
    "oauth2Token", "header", "Authorization", initial_token
)

apply_patches()

root_agent = LlmAgent(
    model="gemini-3-flash-preview",
    name='Assistant',
    instruction="""You are a professional financial analyst...""",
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