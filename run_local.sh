#!/bin/bash
set -e

# Go to the project root (where this script is)
cd "$(dirname "$0")"

# Activate venv if it exists
if [ -d ".venv" ]; then
    source .venv/bin/activate
elif [ -d "mcp_agent/hello" ]; then
    source mcp_agent/hello/bin/activate
fi

# Run ADK web pointing to the mcp_agent module/directory
echo "Starting ADK Web..."
adk web .
