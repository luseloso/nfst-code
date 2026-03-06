import vertexai
import asyncio
import os
from fds.sdk.utils.authentication import ConfidentialClient

async def main():
    # 2. Initialize Vertex client
    client = vertexai.Client(
        project="nahespe-deploy",
        location="us-central1",
    )

    # 3. Get Deployed Agent Engine
    remote_agent = client.agent_engines.get(
        name='projects/997084153847/locations/us-central1/reasoningEngines/8364986607584935936' ## ADD YOUR OWN AE INSTANCE HERE
    )

    try:
        session = await remote_agent.async_create_session(
            user_id="nahespe",
        )
        print(f"Session created: {session['id']}")
    except Exception as e:
        print(f"Failed to create session: {e}")
        return

    print("Streaming query to remote agent...\n")

    # 5. Stream the query (We do not pass readonly_context or state here)
    try:
        async for event in remote_agent.async_stream_query(
            user_id="nahespe",
            session_id=session["id"],
            message="What was APPLEs capital expenditure in Q1 2025?",
        ):
            print(event)
    except Exception as e:
        print(f"Error during stream: {e}")

if __name__ == "__main__":
    asyncio.run(main())