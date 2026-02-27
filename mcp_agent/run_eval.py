import logging
import asyncio
from google.adk.evaluation.eval_config import EvalConfig, get_evaluation_criteria_or_default, get_eval_metrics_from_config
from google.adk.evaluation.eval_metrics import (
    ToolTrajectoryCriterion,
    HallucinationsCriterion,
    PrebuiltMetrics
)
from google.adk.evaluation.agent_evaluator import AgentEvaluator
from google.adk.evaluation.local_eval_sets_manager import LocalEvalSetsManager
from google.adk.evaluation.local_eval_set_results_manager import LocalEvalSetResultsManager
from google.adk.evaluation.simulation.user_simulator_provider import UserSimulatorProvider
from google.adk.evaluation.eval_set import EvalSet
from google.adk.evaluation.local_eval_service import LocalEvalService
from google.adk.evaluation.base_eval_service import InferenceRequest, InferenceConfig, EvaluateRequest, EvaluateConfig
from google.adk.utils.context_utils import Aclosing
from mcp_agent.agent import root_agent

# Define the criteria
# For Tool Trajectory, we use the class and set match_type
tool_trajectory = ToolTrajectoryCriterion(
    match_type=ToolTrajectoryCriterion.MatchType.IN_ORDER,
    threshold=1.0
)

# For Hallucinations, we likely just need the default criterion or specific threshold
hallucinations = HallucinationsCriterion(threshold=1.0) # Threshold might be ignored for boolean/judge but required by base

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

async def run_eval_and_save():
    agent_module = "mcp_agent.agent"
    app_name = "mcp_agent"
    eval_set_path = "mcp_agent/factset_eval_v2.evalset.json"
    
    # 1. Load Eval Set
    logger.info(f"Loading eval set from {eval_set_path}")
    test_config_path = "mcp_agent/test_config.json" # Ensure this exists or use default

    eval_config = get_evaluation_criteria_or_default(test_config_path)
    # We need to load the eval set. AgentEvaluator has a helper but it's private.
    # We can use EvalSet.model_validate_json directly if we are sure it's new format.
    with open(eval_set_path, "r") as f:
        eval_set = EvalSet.model_validate_json(f.read())

    # 2. Get Agent
    logger.info(f"Loading agent: {agent_module}")
    agent = await AgentEvaluator._get_agent_for_eval(agent_module)

    # 3. Setup Eval Service
    # We need a dummy simulator provider if we aren't using simulation, but the service requires it.
    user_simulator_provider = UserSimulatorProvider(eval_config.user_simulator_config)
    
    # We need an EvalSetsManager for the service
    # AgentEvaluator has a helper for in-memory manager
    eval_sets_manager = AgentEvaluator._get_eval_sets_manager(app_name, eval_set)
    
    service = LocalEvalService(
        root_agent=agent,
        eval_sets_manager=eval_sets_manager,
        user_simulator_provider=user_simulator_provider
    )

    # 4. Run Inference
    logger.info("Running inference...")
    inference_request = InferenceRequest(
        app_name=app_name,
        eval_set_id=eval_set.eval_set_id,
        inference_config=InferenceConfig(parallelism=1)
    )
    
    inference_results = []
    async with Aclosing(service.perform_inference(inference_request)) as agen:
        async for result in agen:
            inference_results.append(result)

    # 5. Run Evaluation
    # 5. Run Evaluation
    valid_inference_results = []
    for result in inference_results:
        if result.inferences:
            for invocation in result.inferences:
                if not invocation.intermediate_data:
                    continue
                
                # Handle IntermediateData (has tool_uses list)
                if hasattr(invocation.intermediate_data, "tool_uses"):
                    for tool_use in invocation.intermediate_data.tool_uses:
                        if tool_use.args and isinstance(tool_use.args, dict):
                            tool_use.args.pop("request_id", None)
                
                # Handle InvocationEvents (has invocation_events list)
                elif hasattr(invocation.intermediate_data, "invocation_events"):
                    for event in invocation.intermediate_data.invocation_events:
                        if event.content and event.content.parts:
                            for part in event.content.parts:
                                if part.function_call and part.function_call.args:
                                    if isinstance(part.function_call.args, dict):
                                        part.function_call.args.pop("request_id", None)
                                        
            valid_inference_results.append(result)
        else:
            logger.warning(f"Skipping evaluation for case {result.eval_case_id} due to missing inferences. Error: {result.error_message}")

    logger.info("Calculating metrics...")
    eval_metrics = get_eval_metrics_from_config(eval_config)
    evaluate_request = EvaluateRequest(
        inference_results=valid_inference_results,
        evaluate_config=EvaluateConfig(eval_metrics=eval_metrics)
    )
    
    eval_case_results = []
    async with Aclosing(service.evaluate(evaluate_request)) as agen:
        async for result in agen:
            eval_case_results.append(result)
            
    # 6. Save Results
    logger.info("Saving results for ADK Web...")
    results_manager = LocalEvalSetResultsManager(agents_dir=".")
    results_manager.save_eval_set_result(app_name, eval_set.eval_set_id, eval_case_results)
    
    logger.info(f"Evaluation complete. Results saved for app '{app_name}'.")
    logger.info("You can now view these results in 'adk web' under Evaluations.")

if __name__ == "__main__":
    # We need to write the config file first because AgentEvaluator loads it from disk
    # based on the test file location.
    import json
    
    config_path = "mcp_agent/test_config.json"
    
    # Create the config object
    config = EvalConfig(
        criteria={
            PrebuiltMetrics.TOOL_TRAJECTORY_AVG_SCORE.value: tool_trajectory,
            PrebuiltMetrics.HALLUCINATIONS_V1.value: hallucinations
        }
    )
    
    with open(config_path, "w") as f:
        f.write(config.model_dump_json(indent=2))

    asyncio.run(run_eval_and_save())
