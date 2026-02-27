# FactSet Analyst Agent

This repository contains an AI Agent built with the Google Agent Development Kit (ADK) that integrates with FactSet APIs via the Model Context Protocol (MCP). The agent can answer financial questions about companies, retrieve analyst estimates, check stock prices, and analyze corporate events.

## Prerequisites

- Python 3.10+
- [Git](https://git-scm.com/)
- A FactSet account with API credentials.

## Installation

1.  **Create a Virtual Environment**:
    ```bash
    python3 -m venv .venv
    source .venv/bin/activate
    ```

2.  **Install Dependencies**:
    ```bash
    pip install -r mcp_agent/requirements.txt
    ```

3.  **Configure Authentication**:
    - **FactSet Credentials**:
        - Copy the example configuration:
          ```bash
          cp mcp_agent/config.json.example mcp_agent/config.json
          ```
        - Edit `mcp_agent/config.json` and fill in your FactSet `clientId`, `jwk`, and other details.
    
    - **Environment Variables**:
        - Copy the example environment file:
          ```bash
          cp mcp_agent/.env.example mcp_agent/.env
          ```
        - Edit `mcp_agent/.env` to configure your Google Cloud project and other settings.

## Running the Agent Locally

You can run the agent using the ADK Web interface, which allows you to chat with the agent and inspect its internal state.

1.  **Start ADK Web**:
    ```bash
    ./run_local.sh
    ```
    Or manually:
    ```bash
    adk web .
    ```

2.  **Access the UI**:
    - Open your browser to [http://127.0.0.1:8000](http://127.0.0.1:8000).
    - Select `mcp_agent` from the dropdown if not already selected.
    - Start asking questions like "What is the current price of Apple?" or "When is Microsoft's next earnings call?".

## Running Evaluations

This project includes an evaluation suite to benchmark the agent's performance against a known dataset (`factset_eval_v2`).

1.  **Run Evaluation Script**:
    ```bash
    PYTHONPATH=. .venv/bin/python evaluation/run_eval.py
    ```
    This script will:
    - Load the evaluation set (`evaluation/agents/mcp_agent/factset_eval_v2.evalset.json`).
    - Run the agent against each test case.
    - Calculate metrics (Tool Trajectory, Hallucinations).
    - Save results to `mcp_agent/.adk/eval_history/`.

2.  **View Results**:
    - Start ADK Web (`./run_local.sh`).
    - Navigate to the **Eval** tab.
    - Select `factset_eval_v2` to see historical runs and detailed pass/fail analysis.

## Directory Structure

- **`mcp_agent/`**: Core agent implementation.
    - `agent.py`: Main agent logic and tool definitions.
    - `auth/`: FactSet authentication handlers.
    - `utils/`: Utility scripts (PDF processing, patches).
- **`evaluation/`**: Evaluation scripts and configuration.
    - `run_eval.py`: Main script to execute evaluations.
    - `agents/mcp_agent/`: Contains the evaluation dataset (`factset_eval_v2.evalset.json`).
- **`run_local.sh`**: Helper script to launch the local web server.

## Troubleshooting

- **401 Unauthorized**: Check `mcp_agent/config.json`. Ensure your IP is allowed or your credentials are valid.
- **Failed to create MCP session**: Ensure you are not running too many concurrent requests. The evaluation script sets `parallelism=1` to avoid this.
