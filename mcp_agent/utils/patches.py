import logging
import sys
import copy
from typing import Optional, List, Dict, Any
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.tools.mcp_tool.mcp_tool import MCPTool
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
from google.adk.tools.mcp_tool.mcp_session_manager import retry_on_errors

logger = logging.getLogger(__name__)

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

def install_session_context_debug_patch():
    """Injects debug logging into SessionContext to catch swallowed TaskGroup errors."""
    try:
        from google.adk.tools.mcp_tool import session_context
        original_start = session_context.SessionContext.start
        
        async def debug_start(self):
            try:
                return await original_start(self)
            except Exception as e:
                logger.error(f"SessionContext.start failed: {e}")
                if hasattr(self, '_task') and self._task.exception():
                    task_exc = self._task.exception()
                    logger.error(f"TaskGroup Exception: {task_exc}", exc_info=task_exc)
                    if hasattr(task_exc, 'exceptions'):
                        for i, sub in enumerate(task_exc.exceptions):
                            logger.error(f"  Sub-exception {i}: {sub}", exc_info=sub)
                raise
                
        session_context.SessionContext.start = debug_start
        logger.info("Applied SessionContext debug patch")
    except ImportError:
        pass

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
        is_array = False
        
        if isinstance(options, list):
            for opt in options:
                if isinstance(opt, dict):
                    t = opt.get("type")
                    if t == "array": is_array = True
        
        del prop_def[found_complex]

        if is_array:
            prop_def["type"] = "array"
            if "items" not in prop_def:
                prop_def["items"] = {"type": "string"}
        else:
            prop_def["type"] = "string"

    # 2. Handle missing types (fallback)
    if "type" not in prop_def:
        prop_def["type"] = "string"

    # 3. Handle 'null' types
    if prop_def.get("type") == "null":
            prop_def["type"] = "string"

    # 4. Recursion for Arrays
    if prop_def.get("type") == "array" and "items" in prop_def:
        flatten_schema_property(f"{prop_name}.items", prop_def["items"])
    
    # 5. Recursion for Objects
    if prop_def.get("type") == "object" and "properties" in prop_def:
        for k, v in prop_def["properties"].items():
            flatten_schema_property(f"{prop_name}.{k}", v)

def apply_patches():
    """Apply all critical patches to ADK classes."""
    install_asyncgen_cleanup_handler()
    install_session_context_debug_patch()
    
    logger.info("LOADING DICT PATCH...")

    async def patched_get_tools(self, readonly_context: Optional[ReadonlyContext] = None) -> List[MCPTool]:
        """
        Patched get_tools with enhanced error handling for cross-task async issues.
        """
        # Determine headers: check if provider is async or sync
        headers = {}
        try:
            if self._header_provider:
                 # Check if we should pass context
                 # Original code passed readonly_context. 
                 # Let's assume it returns a dict or awaitable.
                 h = self._header_provider(readonly_context) if readonly_context else self._header_provider()
                 import inspect
                 if inspect.isawaitable(h):
                     headers = await h
                 else:
                     headers = h or {}
        except Exception as e:
            logger.error(f"Failed to get headers: {e}")
            # fall through to empty headers or partial

        session = None
        try:
            # Create session using the manager directly (since we can't access it via tool_union in the restricted scope easily, 
            # but wait, self is McpToolset here)
            # Actually, standard McpToolset has _mcp_session_manager
            
            # Start session if not started
            # headers = await self._header_provider.get_headers() if self._header_provider else {} # REMOVED: Usage of previously calculated headers
            session = await self._mcp_session_manager.create_session(headers=headers)
        except RuntimeError as e:
            error_msg = str(e).lower()
            if "cancel scope" in error_msg or "different task" in error_msg:
                logger.warning(f"Session creation hit async context issue, retrying: {e}")
                try:
                    session = await self._mcp_session_manager.create_session(headers=headers)
                except Exception as retry_e:
                    raise ConnectionError(f"Failed to create MCP session after retry: {retry_e}") from retry_e
            else:
                raise
        except Exception:
            raise
        
        if session is None:
            raise ConnectionError("Failed to create MCP session")
            
        # Force a minimum timeout of 120s if a timeout is set, or just use 120s default if None
        # McpToolset might have a short default timeout
        original_timeout = self._connection_params.timeout if hasattr(self._connection_params, "timeout") else None
        timeout = max(original_timeout, 120.0) if original_timeout is not None else 120.0
        
        tools_response = None
        for attempt in range(3):
            try:
                import asyncio
                tools_response = await asyncio.wait_for(session.list_tools(), timeout=timeout)
                break
            except (RuntimeError, asyncio.TimeoutError) as e:
                error_msg = str(e).lower()
                is_cancel = "cancel scope" in error_msg or "different task" in error_msg
                if is_cancel:
                    logger.warning(f"Tool listing hit async context issue (attempt {attempt+1}/3): {e}")
                else:
                    logger.warning(f"Tool listing timed out or failed (attempt {attempt+1}/3): {e}")
                
                if attempt == 2:
                    if is_cancel:
                        return []
                    raise ConnectionError("Failed to get tools from MCP server after retries.") from e
                
                await asyncio.sleep(1) # Wait a bit before retry
            except Exception as e:
                 if attempt == 2:
                    raise ConnectionError("Failed to get tools from MCP server.") from e
                 logger.warning(f"Tool listing failed with unexpected error (attempt {attempt+1}/3): {e}")
                 await asyncio.sleep(1)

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
    original_init = McpToolset.__init__
    
    def patched_init(self, *args, **kwargs):
        self._init_args = args
        self._init_kwargs = kwargs
        original_init(self, *args, **kwargs)
    
    def mcp_toolset_deepcopy(self, memo):
        new_instance = McpToolset.__new__(McpToolset)
        new_instance._init_args = self._init_args
        new_instance._init_kwargs = copy.deepcopy(self._init_kwargs, memo)
        original_init(new_instance, *new_instance._init_args, **new_instance._init_kwargs)
        return new_instance
    
    McpToolset.__init__ = patched_init
    McpToolset.__deepcopy__ = mcp_toolset_deepcopy
    
    logger.info("McpToolset patched with AGGRESSIVE FLATTENING.")
