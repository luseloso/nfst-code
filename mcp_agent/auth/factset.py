import logging
import os
from typing import Dict, Any, Optional

try:
    from fds.sdk.utils.authentication import ConfidentialClient
except ImportError:
    class ConfidentialClient:
        def __init__(self, *args, **kwargs): pass

logger = logging.getLogger(__name__)

class FactSetAuthProvider:
    """
    A wrapper for FactSet auth that is safe to deepcopy/pickle.
    It lazily initializes the client and resets it when copied.
    """
    def __init__(self, config_path: str):
        self.config_path = config_path
        self._client = None
        
        # Verify config exists on init to fail fast
        if not os.path.exists(config_path):
            logger.warning(f"Config file not found at {config_path} during init")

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
            # logger.info(f"Generated token: {token[:10]}...") 
            return {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json"
            }
        except Exception as e:
            logger.info(f"Token Refresh Error: {e}")
            return {}

    # Alias for compatibility with patches that expect get_headers()
    get_headers = __call__

    def __deepcopy__(self, memo):
        # MAGIC FIX: When Vertex AI copies this object, we return a new
        # instance *without* the active _client (which holds the open file).
        # The new instance will re-create its own client when needed.
        return FactSetAuthProvider(self.config_path)
