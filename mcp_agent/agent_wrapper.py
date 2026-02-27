
import asyncio
import uuid
import logging
from typing import Optional, Dict, List, Any

from google.adk.agents import InvocationContext, BaseAgent
from google.adk.agents.invocation_context import (
    BaseSessionService, BaseMemoryService, 
    BaseCredentialService, BaseArtifactService
)
from google.adk.agents.run_config import RunConfig
from google.genai.types import Content, Part

logger = logging.getLogger(__name__)

class MockSessionService(BaseSessionService):
    async def create_session(self, *args, **kwargs): return None
    async def get_session(self, *args, **kwargs): return None
    async def delete_session(self, *args, **kwargs): pass
    async def list_sessions(self, *args, **kwargs): return []

class MockMemoryService(BaseMemoryService):
    async def search_memory(self, *args, **kwargs): return []
    async def add_session_to_memory(self, *args, **kwargs): pass

class MockCredentialService(BaseCredentialService):
    async def get_credentials(self, *args, **kwargs): return None
    async def load_credential(self, *args, **kwargs): return None
    async def save_credential(self, *args, **kwargs): pass

class MockArtifactService(BaseArtifactService):
    async def create_artifact(self, *args, **kwargs): return None
    async def get_artifact(self, *args, **kwargs): return None
    async def list_artifacts(self, *args, **kwargs): return []
    async def delete_artifact(self, *args, **kwargs): pass
    async def get_artifact_version(self, *args, **kwargs): return None
    async def list_artifact_keys(self, *args, **kwargs): return []
    async def list_artifact_versions(self, *args, **kwargs): return []
    async def list_versions(self, *args, **kwargs): return []
    async def load_artifact(self, *args, **kwargs): return None
    async def save_artifact(self, *args, **kwargs): pass

class AdkAgentWrapper:
    """
    Wraps an ADK Agent to expose a simple `query` method compatible with Vertex AI Reasoning Engine.
    Constructs a full InvocationContext with mock services for the agent execution.
    """
    def __init__(self, agent: BaseAgent):
        self.agent = agent
        self._session_service = MockSessionService()
        self._memory_service = MockMemoryService()
        self._credential_service = MockCredentialService()
        self._artifact_service = MockArtifactService()
        
        # Verify config exists
        import os
        config_path = os.path.join(os.path.dirname(__file__), 'config.json')
        if os.path.exists(config_path):
             logger.info(f"Config found at {config_path}")
        else:
             logger.error(f"Config NOT found at {config_path}. PWD: {os.getcwd()}")
             # List current dir
             try:
                 logger.info(f"Files in mcp_agent: {os.listdir(os.path.dirname(__file__))}")
             except: pass

    def set_up(self):
        """Optional setup method if Reasoning Engine checks for it."""
        pass

    async def query(self, input: str, **kwargs) -> str:
        """
        Executes the agent with the given input string.
        """
        logger.info(f"AdkAgentWrapper.query called with input length: {len(input)}")
        
        # Construct session ID and user ID
        session_id = kwargs.get("session_id", str(uuid.uuid4()))
        user_id = kwargs.get("user_id", "default-user")
        
        # Build user content
        user_content = Content(role="user", parts=[Part(text=input)])
        
        # Create InvocationContext
        context = InvocationContext(
            agent=self.agent,
            user_content=user_content,
            session_service=self._session_service,
            invocation_id=str(uuid.uuid4()),
            session={"id": session_id, "appName": "adk-wrapper", "userId": user_id},
            memory_service=self._memory_service,
            credential_service=self._credential_service,
            artifact_service=self._artifact_service,
            run_config=RunConfig(),
        )
        
        response_text = []
        try:
            async for chunk in self.agent.run_async(context):
                # Chunk is usually an Event or similar
                # We need to extract text from it.
                # Inspecting chunk structure from logs: 
                # Chunk: model_version='...' content=Content(parts=[Part(text='...')]) ...
                if hasattr(chunk, 'content') and chunk.content and chunk.content.parts:
                    for part in chunk.content.parts:
                        if part.text:
                            response_text.append(part.text)
        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            logger.error(f"Error during agent execution: {e}\n{tb}", exc_info=True)
            return f"Error executing agent: {str(e)}\nTraceback:\n{tb}"
            
        return "".join(response_text)
