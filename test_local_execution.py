
import asyncio
import os
import logging
from mcp_agent.agent import root_agent
from vertexai.preview.reasoning_engines import AdkApp

# Configure logging
logging.basicConfig(level=logging.INFO)

async def test_adk_app_local():
    print("Initializing AdkApp locally...")
    # Mock project/location for init if needed
    os.environ["GOOGLE_CLOUD_PROJECT"] = "luisls"
    os.environ["GOOGLE_CLOUD_LOCATION"] = "us-central1"
    
    app = AdkApp(agent=root_agent, enable_tracing=True)
    
    print("\n--- Calling stream_query ---")
    try:
        # stream_query(self, *, message: str | Dict[str, Any], user_id: str, ...)
        iterator = app.stream_query(
            message="Hello",
            user_id="local-test-user"
        )
        
        print("Iterating response...")
        count = 0
        for chunk in iterator:
            print(f"Chunk[{count}]: {chunk!r}")
            count += 1
        print(f"Total chunks: {count}")
        
    except Exception as e:
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()

if __name__ == "__main__":
    asyncio.run(test_adk_app_local())
