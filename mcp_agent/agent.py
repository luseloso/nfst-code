import json
import os
import copy
import asyncio
from typing import Dict, Any, List, Optional
from fds.sdk.utils.authentication import ConfidentialClient

from google.adk.agents.llm_agent import LlmAgent
from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPServerParams
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
from google.adk.tools.mcp_tool.mcp_tool import MCPTool
from google.adk.tools.mcp_tool.mcp_session_manager import retry_on_errors
from google.adk.tools.openapi_tool.auth.auth_helpers import token_to_scheme_credential
from google.adk.agents.readonly_context import ReadonlyContext

# ---------------------------------------------------------------------------
# 1. RUNTIME AUTH: User-Delegated Pass-Through
# ---------------------------------------------------------------------------
def get_factset_headers(readonly_context: Any = None) -> Dict[str, str]:
    if not readonly_context:
        print("Security Warning: No user context provided. Denying access.")
        return {}

    # 1. Try Gemini Enterprise native injection - THIS IS WHAT GE USES (Production)
    user_token = getattr(readonly_context, 'auth_token', None) 
    
    # 2. Fallback for Local testing (checks session state)
    if not user_token and hasattr(readonly_context, 'state'):
        # ADK exposes state as a MappingProxyType dict
        user_token = readonly_context.state.get('test_auth_token')

    # Failsafe: Strict enforcement.
    if not user_token:
        print("Security Warning: User token missing from context. Denying access.")
        return {}

    return {
        "Authorization": f"Bearer {user_token}",
        "Content-Type": "application/json"
    }


# ---------------------------------------------------------------------------
# 2. DEPLOYMENT AUTH: One-time local token for schema fetching
# ---------------------------------------------------------------------------
def _get_initial_deployment_auth():
    """
    Fetches a single token locally so McpToolset can pull down 
    the tool schemas during initialization/deployment.
    """
    config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.json')
    client = ConfidentialClient(config_path=config_path)
    token = client.get_access_token()
    
    return token_to_scheme_credential(
        "oauth2Token", "header", "Authorization", token
    )

auth_scheme, auth_credential = _get_initial_deployment_auth()


# ---------------------------------------------------------------------------
# 3. SCHEMA PATCHES
# ---------------------------------------------------------------------------
def apply_patches():
    print("LOADING FLATENING + TYPING PATCH...")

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

    # Patch McpToolset to be deepcopy-safe.
    # McpToolset stores sys.stderr (_io.TextIOWrapper) in _errlog and
    # MCPSessionManager, plus asyncio.Lock objects — none of which can be
    # deepcopied/pickled. We reconstruct a fresh instance instead.
    def mcptoolset_deepcopy(self, memo):
        return McpToolset(
            connection_params=copy.deepcopy(self._connection_params, memo),
            auth_scheme=copy.deepcopy(self._auth_scheme, memo),
            auth_credential=copy.deepcopy(self._auth_credential, memo),
            require_confirmation=self._require_confirmation,
            header_provider=copy.deepcopy(self._header_provider, memo),
        )
    McpToolset.__deepcopy__ = mcptoolset_deepcopy

    print("McpToolset patched with flattening + deepcopy support.")

apply_patches()

# ---------------------------------------------------------------------------
# 4. AGENT CONFIGURATION
# ---------------------------------------------------------------------------
root_agent = LlmAgent(
    model="gemini-2.5-pro",
    name='Assistant',
    instruction="""It's 2026. You are a professional financial analyst for FactSet Inc. whose job is to field questions from your business stakeholders as they come to you. You'll have a data suite to help support you via MCP tools.""",
    tools=[
        McpToolset(
            connection_params=StreamableHTTPServerParams(
                url='https://mcp.factset.com/content/v1/',
            ),
            auth_scheme=auth_scheme,
            auth_credential=auth_credential,
            # Pass the function reference directly
            header_provider=get_factset_headers 
        )
    ]
)