import vertexai
import asyncio
from google import adk
import json

async def main():
    client = vertexai.Client(
        project="nahespe-deploy",
        location="us-central1",
    )

    ## Get Agent
    remote_agent = client.agent_engines.get(name="projects/997084153847/locations/us-central1/reasoningEngines/9100909531264712704")

    ## create session
    session = await remote_agent.async_create_session(user_id="nahespe")

    async for event in remote_agent.async_stream_query(
        user_id="nahespe",
        session_id=session["id"],
        message="Can you tell me about the q1 2025 reporting for Apple?",
    ):
        print(event)

if __name__ == "__main__":
    asyncio.run(main())
