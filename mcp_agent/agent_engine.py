import vertexai
import os
from vertexai import agent_engines
from vertexai.preview.reasoning_engines import AdkApp
from dotenv import load_dotenv
from google.cloud import secretmanager
from agent import root_agent


def deploy_agent_engine_app():
    load_dotenv()

    GOOGLE_CLOUD_PROJECT = "nahespe-deploy"
    GOOGLE_CLOUD_LOCATION = "us-central1"
    STAGING_BUCKET = "gs://" + "factset-staging-v1"
    AGENT_DISPLAY_NAME = "Demo Factset MCP Root Agent"

    # --- Secret Manager: Upload config.json ---
    secret_id = "factset-jwt-config"
    client = secretmanager.SecretManagerServiceClient()
    parent = f"projects/{GOOGLE_CLOUD_PROJECT}"
    secret_name = f"{parent}/secrets/{secret_id}"
    
    config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.json')
    if os.path.exists(config_path):
        with open(config_path, "rb") as f:
            secret_payload = f.read()
            
        print(f"Ensuring secret {secret_id} exists...")
        try:
            client.get_secret(request={"name": secret_name})
        except Exception as e:
            from google.api_core.exceptions import NotFound
            if isinstance(e, NotFound):
                print(f"Creating secret {secret_id}...")
                client.create_secret(
                    request={
                        "parent": parent,
                        "secret_id": secret_id,
                        "secret": {"replication": {"automatic": {}}},
                    }
                )
            else:
                raise e
                
        print(f"Adding new secret version to {secret_id}...")
        client.add_secret_version(
            request={
                "parent": secret_name,
                "payload": {"data": secret_payload},
            }
        )

        project_number = os.environ.get("PROJECT_NUMBER")
        if project_number:
            sa_email = f"service-{project_number}@gcp-sa-aiplatform-re.iam.gserviceaccount.com"
            member = f"serviceAccount:{sa_email}"
            role = "roles/secretmanager.secretAccessor"
            
            policy = client.get_iam_policy(request={"resource": secret_name})
            
            has_access = any(
                binding.role == role and member in binding.members 
                for binding in policy.bindings
            )
            
            if not has_access:
                print(f"Granting {role} to {sa_email} on {secret_id}")
                role_binding = next((b for b in policy.bindings if b.role == role), None)
                if role_binding:
                    role_binding.members.append(member)
                else:
                    new_binding = policy.bindings.add()
                    new_binding.role = role
                    new_binding.members.append(member)
                
                client.set_iam_policy(request={"resource": secret_name, "policy": policy})
        else:
            print("Warning: PROJECT_NUMBER not found in environment, skipping IAM binding.")

    else:
        print(f"Warning: {config_path} not found. Skipping secret upload.")

    vertexai.init(
        project=GOOGLE_CLOUD_PROJECT,
        location=GOOGLE_CLOUD_LOCATION,
        staging_bucket=STAGING_BUCKET,
    )

    app = AdkApp(
        agent=root_agent,
        enable_tracing=True,
    )

    with open("requirements.txt", "r") as file:
        reqs = file.read().splitlines()

    agent_config = {
        "agent_engine": app,
        "display_name": AGENT_DISPLAY_NAME,
        "requirements": reqs
        + [
            "google-cloud-aiplatform[agent_engines,adk]",
        ],
        "extra_packages": ["agent.py"],
    }

    existing_agents = list(agent_engines.list(filter='display_name="Factset Root Agent"'))

    if existing_agents:
        print(
            f"Number of existing agents found for {AGENT_DISPLAY_NAME}:"
            + str(len(list(existing_agents)))
        )

    if existing_agents:
        # update the existing agent
        remote_app = existing_agents[0].update(**agent_config)
    else:
        # create a new agent
        remote_app = agent_engines.create(**agent_config)

    return None

if __name__ == "__main__":
    deploy_agent_engine_app()
