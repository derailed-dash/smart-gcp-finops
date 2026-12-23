# Deployment & CI/CD Architecture

This document provides a deep dive into the infrastructure and automation for **FinSavant** (developed by [Dazbo](https://dazbo.co.uk)), based on the Google Cloud Agent Starter Pack.

## Project Strategy

The system is designed to operate across two distinct Google Cloud projects, partitioning the resources as follows:

| Project Purpose | Project ID | Key Resources Hosted | Role in Pipeline |
|-----------------|------------|----------------------|------------------|
| **Prod / CICD** | `finops-admin-prd` | Workload Identity Federation (WIF), Artifact Registry, Terraform state bucket, Production Cloud Run service, Production service accounts/logs. | Acts as the **Control Plane** (hosting CI/CD assets and registry images) and the **Production Environment**. |
| **Dev / Staging** | `finops-admin-dev` | Staging Cloud Run service, Staging service accounts, staging storage logs, and Dev/Staging BigQuery datasets. | Acts as the **Staging Environment** for testing release candidates. |

### Deploying to Staging vs. Production

There are distinct operational differences in how updates are delivered to each environment:

1. **Building Container Images**:
   All container images are compiled during CI/CD execution and pushed exclusively to the Artifact Registry hosted in the **Prod / CICD** project (`finops-admin-prd`). Both the staging and production Cloud Run instances pull their images from this central registry.

2. **Staging Deployments (Continuous Integration)**:
   - **Trigger**: Automatic on any push or merge of application code to the `main` branch.
   - **Workflow**: [.github/workflows/staging.yaml](../.github/workflows/staging.yaml)
   - **Target**: Deploys the container to the Cloud Run service in the **Dev / Staging** project (`finops-admin-dev`) utilizing the staging service account and dev configuration parameters.

3. **Production Deployments (Continuous Delivery Gate)**:
   - **Trigger**: Manual trigger ("workflow dispatch") from the GitHub Actions interface.
   - **Workflow**: [.github/workflows/deploy-to-prod.yaml](../.github/workflows/deploy-to-prod.yaml)
   - **Target**: Deploys the same verified container image to the Cloud Run service in the **Prod / CICD** project (`finops-admin-prd`) utilizing the production service account and prod configuration parameters.

> [!IMPORTANT]
> **Terraform Infrastructure Changes are MANUAL**: 
> The GitHub Actions CI/CD workflows only handle application-level deployments (building containers, deploying agents to the Agent Runtime, and updating Cloud Run configurations). They **do not** run `terraform plan` or `terraform apply` automatically on pull requests or merges. 
> 
> If you modify files under `deployment/terraform/`, you **must** run:
> ```bash
> make tf-plan
> make tf-apply
> ```
> manually from your terminal to synchronise GCP infrastructure before merging or deploying your code changes.


## Developer Environment Setup

> [!IMPORTANT]
> **Dual Python Project Configurations (`pyproject.toml`):**
> This repository contains two distinct `pyproject.toml` files:
> 1. Root [pyproject.toml](../pyproject.toml): Configures the BFF (Backend-for-Frontend) server serving the React UI and API endpoints.
> 2. Agent [agent/pyproject.toml](../agent/pyproject.toml): Configures the standalone ADK agent environment deployed to Agent Runtime.
>
> When adding, upgrading, or removing shared dependencies (such as `google-adk`, `google-genai`, or `google-cloud-asset`), developers **must** update both configurations, run `uv lock` in the root folder, and also regenerate the standalone `agent/uv.lock` (used by `agents-cli deploy` and `agent/Dockerfile` `uv sync --frozen`) in an isolated scratch directory outside the workspace.

To enable the Gemini CLI agent to interact with BigQuery data locally, you must configure a workspace-specific settings file.

### 1. BigQuery MCP Configuration

Create or update `.agents/mcp_config.json` in the project root:

```json
{
  "mcpServers": {
    "bigquery-mcp-server": {
      "serverUrl": "https://bigquery.googleapis.com/mcp",
      "authProviderType": "google_credentials",
      "oauth": {
        "scopes": ["https://www.googleapis.com/auth/bigquery"]
      },
      "headers": {
        "x-goog-user-project": "$GOOGLE_CLOUD_BILLING_PROJECT"
      }
    }
  }
}
```

**Note**: The `x-goog-user-project` header is critical when your billing export resides in a centralized "admin" project. It tells BigQuery to use your specific billing project for query quota and processing costs.

**Developer Identity Permissions**: Since the BigQuery MCP server uses `google_credentials` to authenticate, your local developer account (active in `gcloud auth`) must be authorised on Google Cloud. You must ensure that your personal identity is granted:
- `roles/bigquery.dataViewer` on the project hosting the billing export dataset (to view and read table schemas).
- `roles/bigquery.jobUser` on the quota project (specified in `x-goog-user-project` / `GOOGLE_CLOUD_BILLING_PROJECT` to execute query jobs).

Additionally, make sure the BigQuery API (`bigquery.googleapis.com`) is enabled in both projects.

### 2. Environment Variables

For local development and container runtime, configuration is driven by variables in a `.env` file. Do NOT commit actual credential values or IDs; maintain a local `.env` file ignored by Git.

| Variable Name | Scope / Role | Description |
|---|---|---|
| `REPO` | GitHub | The name of the repository (e.g., `smart-gcp-finops`). |
| `GITHUB_TOKEN` | GitHub / IaC | Personal Access Token (classic) with `repo` scope to authorize Terraform's GitHub provider. |
| `SERVICE_NAME` | Cloud Run | The target service name used for Cloud Run deployments and logging tags. |
| `GOOGLE_CLOUD_PROJECT` | Deployment Target | The Google Cloud project ID hosting the active app runtime (e.g., staging project during local dev). |
| `CICD_PROJECT_ID` | CI/CD Infrastructure | The project ID hosting the CI/CD resources (Artifact Registry, WIF). |
| `GOOGLE_CLOUD_REGION` | Infrastructure Region | The default region where Cloud Run and other regional services are deployed (e.g., `europe-west1`). |
| `GOOGLE_CLOUD_LOCATION` | GenAI / Gemini Platform | The Gemini Platform API endpoint location in `.env` / Terraform (`var.google_cloud_location`). Should generally be set to `global` to support `gemini-helium`, as regional endpoints like `europe-west1` do not host it. On Cloud Run / Agent Runtime, Terraform and CI map this value to `GEMINI_LOCATION` while keeping runtime `GOOGLE_CLOUD_LOCATION` regional. |
| `GOOGLE_CLOUD_BILLING_ACCOUNT` | Billing Scope | The target GCP Billing Account ID being audited (formatted as `XXXXXX-XXXXXX-XXXXXX`). |
| `GOOGLE_CLOUD_BILLING_LOCATION` | Billing / BigQuery | The geographic location of the BigQuery billing export dataset (e.g. `europe-west4`). |
| `GOOGLE_CLOUD_BILLING_PROJECT` | Billing Project | The ID of the project hosting the BigQuery billing export dataset (for query execution and data viewing). |
| `BILLING_EXPORT_DATASET` | Billing Dataset | The name of the BigQuery dataset where Google Cloud billing logs are exported. |
| `SERVICE_SA` | Security / Identity | Prefix name of the custom application service account (e.g., `smart-gcp-finops-app`). |
| `SERVICE_SA_EMAIL` | Security / Identity | The full email address of the application service account. |
| `GOOGLE_GENAI_USE_VERTEXAI` | GenAI Backend | Boolean flag (`True`/`False`) indicating whether to authenticate using Gemini Platform IAM instead of raw Gemini API keys. |
| `MODEL` | GenAI Reasoning | The primary model ID used by analytical subagents (`BillingExplorer`, `InfrastructureAuditor`, `RootCauseAnalyst`; default: `gemini-helium`). |
| `FAST_MODEL` | GenAI Caching / Routing | The fast model ID used for semantic caching, routing, `CloudAdvisor`, and `KnowledgeAssistant` (default: `gemini-helium`). |
| `MODEL_THINKING_LEVEL` | GenAI Reasoning | Thinking level for `BillingExplorer` and `InfrastructureAuditor` (`LOW`, `MEDIUM`, `HIGH`; default `MEDIUM`). |
| `FAST_MODEL_THINKING_LEVEL` | GenAI Caching / Routing | Thinking level for `FAST_MODEL` subagents and semantic caching (`MINIMAL`, `LOW`, `MEDIUM`; default `MINIMAL`). |
| `ROOT_CAUSE_THINKING_LEVEL` | GenAI Forensics | Optional override for `RootCauseAnalyst` thinking level (`LOW`, `MEDIUM`, `HIGH`; default `HIGH` in `config.py` — no Terraform variable required). |
| `GOOGLE_CLOUD_ORGANIZATION` | Infrastructure Scope | (Optional) The numeric ID of the Google Cloud Organization to enable Org-wide Cloud Asset searches. |
| `LOCAL_DEVELOPER_EMAIL` | Local Scoping / Testing | **Required**. The email address of the developer (e.g. `developer@example.com`) used to look up and filter project access permissions when running locally. |
| `OTEL_TO_CLOUD` | Telemetry / Tracing | Set to `true` to export OpenTelemetry traces to Google Cloud Trace. *(Note: `google.adk.cli api_server` ignores this env var at runtime when run from a custom Dockerfile — [`agent/Dockerfile`](../agent/Dockerfile) must also pass `--otel_to_cloud` explicitly.)* |
| `OTEL_SERVICE_NAME` | Telemetry / Tracing | Logical service name used to identify the trace originator (e.g. `smart-gcp-finops-local`). |
| `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` | Telemetry / Privacy | Controls log content mode: `EVENT_ONLY` in Staging and `NO_CONTENT` in Production (`deploy-to-prod.yaml`) for metadata-only privacy; never set to `true` with `gen_ai_latest_experimental`. *(Note: `setup_telemetry()` in `logging_and_telemetry.py` enforces `NO_CONTENT` whenever `LOGS_BUCKET_NAME` is set, and existing Cloud Run BFF services ignore env changes in Terraform.)* |

### 3. Google Cloud API Pre-requisites

The following APIs must be enabled in the projects where the agent or Terraform runs:
- **Cloud Billing API** (`cloudbilling.googleapis.com`): Required for project discovery via the Billing API.
- **Cloud Billing Budgets API** (`billingbudgets.googleapis.com`): Required for live budget status and threshold evaluation (`get_budget_status_and_alerts`) and guardrail audits.
- **Cloud Asset API** (`cloudasset.googleapis.com`): Required for inspecting infrastructure resources.
- **Developer Knowledge API** (`developerknowledge.googleapis.com`): Required for cross-referencing GCP best practices.
- **Discovery Engine API** (`discoveryengine.googleapis.com`): Pre-requisite for publishing FinSavant to **Gemini Enterprise** (future phase).
- **Artifact Registry API** (`artifactregistry.googleapis.com`): Required for hosting container images in the CI/CD project.

## Folder Structure & State Management

This project uses a **centralized Terraform orchestration model**. All environment infrastructure (Staging and Production) is managed from the root `terraform/` directory.

- **`terraform/` (Root)**: The "Global Orchestrator". This manages infrastructure for **both** Prod and Staging environments. It ensures that the CI/CD Service Account has the necessary orchestrated permissions across projects and automatically configures GitHub OIDC.

> [!NOTE]
> **`agent/agents-cli-manifest.yaml` is not used by Terraform**:
> Although [agent/agents-cli-manifest.yaml](../agent/agents-cli-manifest.yaml) exists from the initial `agents-cli` scaffolding, **Terraform never reads it** — all infrastructure, regions, and runtime configs are driven by `deployment/terraform/vars/env.tfvars` and `agent/.env`. The CI/CD workflows and `Makefile` also explicitly override its deployment flags (`--deployment-target`, `--region`, `--service-name`).
>
> Keep the file in place only because `uvx google-agents-cli` walks up the directory tree looking for it to locate the project root and read `agent_directory: "finops_agent"`. Its values are kept aligned with Terraform purely to avoid confusion.

### GitHub Actions Integration

The integration leverages **OpenID Connect (OIDC)** via Google Cloud Workload Identity Federation (WIF). This enables keyless authentication, completely eliminating the need to store long-lived, high-privilege service account keys (JSON) as GitHub secrets.

### How it Works:

1.  **Authentication**: The GitHub Action runner requests a short-lived Google Cloud access token from the Workload Identity Pool by presenting its GitHub OIDC ID token.
2.  **Impersonation**: Once authenticated, the runner impersonates the dedicated CI/CD Service Account (`smart-gcp-finops-cb@...`) which has the necessary IAM permissions to manage and deploy resources.
3.  **Deployment**: The runner builds the unified container image, pushes it to Artifact Registry in the control project, and deploys it to the Staging or Production Cloud Run services.

### WIF Pool & Provider Configuration

The infrastructure for WIF is provisioned automatically in [wif.tf](terraform/wif.tf):

*   **Workload Identity Pool**: `smart-gcp-finops-pool`
*   **OIDC Provider**: `smart-gcp-finops-oidc` using the issuer `https://token.actions.githubusercontent.com`.
*   **Attribute Mapping**: Maps identity claims from the incoming GitHub token to GCP attributes:
    *   `google.subject` = `assertion.sub`
    *   `attribute.repository` = `assertion.repository`
    *   `attribute.repository_owner` = `assertion.repository_owner`
*   **Attribute Condition**: Enforces strict repository access control:
    ```hcl
    attribute.repository == 'derailed-dash/smart-gcp-finops'
    ```
    This ensures that *only* workflow runs initiated from this specific GitHub repository can assume the deployment role.
*   **IAM Bindings**: Grants the `roles/iam.workloadIdentityUser` and `roles/iam.serviceAccountTokenCreator` roles on the CI/CD runner service account to the principal set representing our GitHub repository:
    ```hcl
    principalSet://iam.googleapis.com/projects/PROJECT_NUMBER/locations/global/workloadIdentityPools/smart-gcp-finops-pool/attribute.repository/derailed-dash/smart-gcp-finops
    ```

## Production Approval Gate

To ensure production deployments never happen without intent, we have decoupled the production workflow from the staging push.

1.  **Staging Deploy**: Triggered automatically on push to `main`.
2.  **Verify Staging**: Check the Cloud Run service in the staging project to ensure everything is working as expected.
3.  **Manual Production Deploy**:
    *   Navigate to the **Actions** tab in your GitHub repository.
    *   Select the **"Deploy to Production"** workflow from the left sidebar.
    *   Click the **Run workflow** dropdown and then the **Run workflow** button.

This manual trigger ensures you have a final "human-in-the-loop" check before any changes reach your production environment.

## Troubleshooting CI/CD Failures

### Error: "Failed to generate Google Cloud federated token"

If you see an error containing `//iam.googleapis.com/projects//locations/global/workloadIdentityPools//providers/`, it means the Workload Identity Federation variables are missing or not set in GitHub.

**Resolution Steps:**

1.  **Run Terraform**: Ensure you have successfully run `terraform apply` in the `deployment/terraform/` directory. This process creates the WIF resources and uses the `github` provider to automatically set the following in your repo:
    *   `vars.GCP_PROJECT_NUMBER`
    *   `vars.GOOGLE_CLOUD_PROJECT` (CICD project ID)
    *   `vars.SERVICE_ACCOUNT_EMAIL` (CICD runner SA email)
    *   `vars.GCP_WIF_PROVIDER` (Full provider resource path)
    *   `vars.GEMINI_MODEL`
    *   `vars.GOOGLE_GENAI_USE_GCA`
    *   `vars.UPLOAD_ARTIFACTS`
    *   `secrets.WIF_POOL_ID`
    *   `secrets.WIF_PROVIDER_ID`
    *   `secrets.GCP_SERVICE_ACCOUNT`
2.  **Verify Secrets & Variables**: Check your GitHub Repository Settings > Secrets and variables > Actions to ensure these values are populated.
3.  **Permissions**: Ensure the GitHub token used by Terraform has `write` access to repository secrets and variables.

## Core Configuration & Variables

The agent and infrastructure are configured using variables in `deployment/terraform/vars/env.tfvars`. The key variables are:

| Variable | Description |
|----------|-------------|
| `billing_account_id` | The Google Cloud Billing Account ID (e.g., `0123AB-C456DE-F789GH`). |
| `google_cloud_billing_project` | The project ID hosting the BigQuery billing dataset (e.g., `finops-admin-123456`). |
| `billing_export_dataset` | The name of the dataset containing the billing data (e.g., `all_billing_data`). |
| `google_cloud_organization_id` | (Required) The numeric ID of your Google Cloud Organization. If you do not use an organization, you must set this to an empty string (`""`) in your `env.tfvars` to satisfy Terraform variable validation. |
| `orgless_monitored_project_ids` | (Optional) List of standalone (orgless) GCP project IDs linked to the billing account that Terraform grants discovery and advisor roles on (`default = []`). Even when using an Organisation, any billing-linked projects outside it must be listed here (or granted manually) to appear in FinSavant. |
| `google_genai_use_vertexai` | Whether to use Gemini Platform for Gemini (default: `true`). |
| `google_cloud_location` | The location for Gemini Platform API endpoint calls. Should generally be set to `global` because `gemini-helium` is not offered on regional endpoints like `europe-west1`. |
| `model` | The primary model used for reasoning (default: `gemini-helium`). |
| `fast_model` | The fast model used for semantic caching and routing (default: `gemini-helium`). |
| `model_thinking_level` | Thinking level for `model` (default: `MEDIUM`). |
| `fast_model_thinking_level` | Thinking level for `fast_model` (default: `MINIMAL`). |
| `cloud_run_staging_min_instances` / `cloud_run_prod_min_instances` | Minimum scaling count for Cloud Run (e.g., `0`). |
| `cloud_run_staging_max_instances` / `cloud_run_prod_max_instances` | Maximum scaling count for Cloud Run (e.g., `1` for dev, `10` for prod). |
| `agent_runtime_staging_min_instances` / `agent_runtime_prod_min_instances` | Minimum scaling count for Agent Runtime (e.g., `0`). |
| `agent_runtime_staging_max_instances` / `agent_runtime_prod_max_instances` | Maximum scaling count for Agent Runtime (e.g., `1` for dev, `10` for prod). |

These variables are defined in `deployment/terraform/vars/env.tfvars` and are automatically propagated to:

1.  **IAM**: Granting `roles/bigquery.dataViewer` and `roles/bigquery.jobUser` on the billing project, `roles/billing.viewer` on the Billing Account, Org-level `roles/cloudasset.viewer`, `roles/recommender.viewer`, `roles/cloudaicompanion.user`, `roles/geminicloudassist.user`, `roles/monitoring.viewer`, and `roles/logging.viewer` (when `google_cloud_organization_id` is set), and per-project `roles/cloudasset.viewer`, `roles/browser`, `roles/recommender.viewer`, `roles/cloudaicompanion.user`, `roles/geminicloudassist.user`, `roles/monitoring.viewer`, and `roles/logging.viewer` on every project in `orgless_monitored_project_ids`.
2.  **Environment Variables**: Injected into the Cloud Run container as `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_REGION`, `GOOGLE_CLOUD_BILLING_PROJECT`, `BILLING_EXPORT_DATASET`, `GOOGLE_GENAI_USE_VERTEXAI`, `GOOGLE_CLOUD_LOCATION`, `MODEL`, `FAST_MODEL`, and optionally `GOOGLE_CLOUD_ORGANIZATION`.
3.  **GitHub Actions**: Set as repository variables (`vars.GOOGLE_CLOUD_BILLING_ACCOUNT`, `vars.GOOGLE_CLOUD_BILLING_LOCATION`, etc.) via the GitHub Terraform provider in `github.tf`. These are injected into the CI/CD test environments and passed to `gcloud run deploy --update-env-vars`.

### FinOps Permissions & Roles

This table is the single source of truth for IAM permissions across identities and scopes (mirroring [terraform/iam.tf](terraform/iam.tf) and [terraform/variables.tf](terraform/variables.tf)):

| Identity | Scope | Exact Roles | Managed By | Why Required |
| :--- | :--- | :--- | :--- | :--- |
| **App SA** (`smart-gcp-finops-app@finops-admin-{dev,prd}.iam.gserviceaccount.com`) | Billing Account | `roles/billing.viewer` | Terraform (`iam.tf`) | Lists projects linked to `billing_account_id` and reads Cloud Billing Budgets v1 (`billing.budgets.list` / `get`). |
| **App SA** | Billing Export Project (`google_cloud_billing_project`) | `roles/bigquery.dataViewer`, `roles/bigquery.jobUser` | Terraform (`iam.tf`) | Reads BigQuery billing export tables and executes queries billed to the central project. |
| **App SA** | Deploy Projects (`finops-admin-dev`, `finops-admin-prd`) | `roles/aiplatform.user`, `roles/logging.logWriter`, `roles/cloudtrace.agent`, `roles/storage.admin`, `roles/serviceusage.serviceUsageConsumer`, `roles/bigquery.jobUser`, `roles/cloudasset.viewer`, `roles/geminicloudassist.user`, `roles/cloudaicompanion.user`, `roles/recommender.viewer`, `roles/mcp.toolUser` | Terraform (`iam.tf` + `variables.tf`) | Runs Agent Runtime, writes logs/traces, stores artifacts, invokes GA Cloud Recommender v1 / Cloud Assist MCP tools, and holds explicit `roles/mcp.toolUser` (`mcp.tools.call`) so future Google-managed remote MCP servers (or tightening `roles/geminicloudassist.user`) continue to work. |
| **App SA** | GCP Organisation (`google_cloud_organization_id`, if set) | `roles/cloudasset.viewer`, `roles/recommender.viewer`, `roles/cloudaicompanion.user`, `roles/geminicloudassist.user`, `roles/monitoring.viewer`, `roles/logging.viewer` | Terraform (`iam.tf`) | Org-wide Cloud Asset Inventory discovery (`searchAllResources` / `searchAllIamPolicies`), live GA Cloud Recommender v1 insights, Cloud Monitoring `serviceruntime`/Cloud Run probes, and Cloud Audit Log forensics. *(In multi-team enterprise deployments, narrow Org-level `roles/logging.viewer` to Prod or scoped Log Views via `roles/logging.viewAccessor`, and scope `roles/geminicloudassist.user` to deploy/quota projects or a narrower custom role as it also grants Storage/Cloud Build read and App Hub/Design Center write permissions.)* |
| **App SA** | Standalone / Orgless Projects (`orgless_monitored_project_ids`) | `roles/cloudasset.viewer`, `roles/browser`, `roles/recommender.viewer`, `roles/cloudaicompanion.user`, `roles/geminicloudassist.user`, `roles/monitoring.viewer`, `roles/logging.viewer` | Terraform (`iam.tf`) once listed in `orgless_monitored_project_ids`; otherwise manual `gcloud` | `roles/cloudasset.viewer` lets `project_discovery.py` inspect IAM policies; **`roles/browser` is mandatory** so `projects.list(filter="lifecycleState:ACTIVE")` confirms the project is active (without it, orgless projects are discovered and then silently pruned back out). The remaining roles enable GA Cloud Recommender v1, Cloud Monitoring/Audit Log forensics, and Cloud Assist MCP calls. |
| **Local Developer User** (ADC / `LOCAL_DEVELOPER_EMAIL`) | Billing Export Project, Deploy/Quota Projects, Org, and any standalone/orgless projects | `roles/bigquery.dataViewer`, `roles/bigquery.jobUser` (billing project); `roles/geminicloudassist.user` (deploy/quota projects for `mcp.tools.call`); `roles/cloudasset.viewer`, `roles/recommender.viewer`, `roles/cloudaicompanion.user`, `roles/monitoring.viewer`, `roles/logging.viewer` (org & projects); plus `roles/browser` (orgless projects) | Manual (`gcloud` script below) | Required to run `make playground` / `make local-backend`, invoke Cloud Assist MCP / GA Recommender / telemetry probes, and pass user-level IAM scoping checks. |
| **CI/CD Runner SA** (`smart-gcp-finops-cb@finops-admin-prd.iam.gserviceaccount.com`) | CI/CD & Deploy Projects | `var.cicd_roles` on CI/CD project; `var.cicd_sa_deployment_required_roles` on Staging/Prod | Terraform (`iam.tf` + `variables.tf`) | Builds images, pushes to Artifact Registry, and deploys Agent Runtime and Cloud Run via GitHub OIDC/WIF. |

> [!WARNING]
> **Orgless project gotcha (`roles/browser`)**: Org-level `roles/cloudasset.viewer` covers projects *inside* your Google Cloud Organisation, **not** standalone billing-linked projects outside it. When adding an orgless project, granting only `roles/cloudasset.viewer` is **not enough** — you must also grant `roles/browser`, or `project_discovery.py`'s active-project filter (`projects.list(filter="lifecycleState:ACTIVE")`) will omit the project and prune it from the user's dashboard and agent scope.

## Environment Variable Configuration & Lifecycle

The configuration parameters for FinSavant flow through a structured lifecycle to ensure security, automation, and consistency between local development and cloud environments.

### 1. The Configuration Flow

![Environment Variable Propagation Flow](../docs/images/env_variable_lifecycle.png)

### 2. Local Development & Deployment Configuration (.env files)

To separate responsibilities and maintain security, the repository uses two distinct `.env` files:

1. **Root `.env`** (Situated in the project root):
   - **Purpose**: Configuration for local development environment, container builds, and the unified container (which hosts both BFF and agent locally).
   - **Scope**: Includes infrastructure/deployment variables (like `REPO`, `GITHUB_TOKEN`, `SERVICE_SA_EMAIL`, `AGENT_RUNTIME_ID`), plus local/unified runtime variables.
   - **Status**: Kept in sync with root `.env.enc` via `git-crypt`.

2. **Agent `.env`** (Situated under [agent/.env](../agent/.env)):
   - **Purpose**: Configuration required strictly by the ADK agent runtime.
   - **Scope**: Contains only variables needed at runtime by the agent code (such as models, billing settings, logging levels, and telemetry). It is packaged with the agent during deployment.
   - **Platform Restrictions**: Note that Agent Runtime strictly forbids certain platform-reserved variables (like `GOOGLE_CLOUD_PROJECT`) from being set in the environment payload. The deployment tools automatically filter these out when deploying to Agent Runtime.
   - **Status**: Kept in sync with `agent/.env.enc` via `git-crypt`.

### 3. Staging and Production Configuration Mapping

| Terraform Variable (`env.tfvars.enc`) | GitHub Actions Variable (`vars.*`) | Container & Runtime Environment Variable | Target System | Description |
|--------------------------------------|-----------------------------------|------------------------------------------|---------------|-------------|
| `project_name` | `vars.CONTAINER_NAME` | N/A | Build Pipeline | Base name for services and containers. |
| `google_cloud_region` | `vars.REGION` | `GOOGLE_CLOUD_REGION` | BFF & Agent | Google Cloud deployment region. |
| `google_cloud_location` | `vars.GOOGLE_CLOUD_LOCATION` | `GOOGLE_CLOUD_LOCATION` | BFF & Agent | Agent Platform endpoint location (generally `global`). |
| `google_cloud_billing_project` | `vars.GOOGLE_CLOUD_BILLING_PROJECT` | `GOOGLE_CLOUD_BILLING_PROJECT` | BFF & Agent | Project hosting BigQuery billing export. |
| `billing_export_dataset` | `vars.BILLING_EXPORT_DATASET` | `BILLING_EXPORT_DATASET` | BFF & Agent | Dataset name containing billing tables. |
| `billing_account_id` | `vars.GOOGLE_CLOUD_BILLING_ACCOUNT` | `GOOGLE_CLOUD_BILLING_ACCOUNT` | BFF & Agent | Billing account ID to analyse. |
| `google_cloud_organization_id` | `vars.GOOGLE_CLOUD_ORGANIZATION` | `GOOGLE_CLOUD_ORGANIZATION` | BFF & Agent | Numeric ID of the GCP Organisation. |
| `google_genai_use_vertexai` | `vars.GOOGLE_GENAI_USE_VERTEXAI` | `GOOGLE_GENAI_USE_VERTEXAI` | BFF & Agent | Boolean flag to enable Gemini Platform connectivity. |
| `model` | `vars.MODEL` | `MODEL` | BFF & Agent | Reasoning model (default `gemini-helium`). |
| `fast_model` | `vars.FAST_MODEL` | `FAST_MODEL` | BFF & Agent | Fast model (default `gemini-helium`). |
| `model_thinking_level` | `vars.MODEL_THINKING_LEVEL` | `MODEL_THINKING_LEVEL` | BFF & Agent | Thinking level for `BillingExplorer` / `InfrastructureAuditor` (default `MEDIUM`). |
| `fast_model_thinking_level` | `vars.FAST_MODEL_THINKING_LEVEL` | `FAST_MODEL_THINKING_LEVEL` | BFF & Agent | Thinking level for `FAST_MODEL` (default `MINIMAL`). |
| `rca_cost_increase_threshold` | `vars.RCA_COST_INCREASE_THRESHOLD` | `RCA_COST_INCREASE_THRESHOLD` | BFF & Agent | Cost spike delta threshold (default `0.5` / £0.50) to filter background noise in RCA. |
| `spend_analysis_daily_cost_threshold` | `vars.SPEND_ANALYSIS_DAILY_COST_THRESHOLD` | `SPEND_ANALYSIS_DAILY_COST_THRESHOLD` | BFF & Agent | Daily aggregated spend threshold (default `0.5` / £0.50) to filter negligible rows in spend analysis. |
| `spend_analysis_period_cost_threshold` | `vars.SPEND_ANALYSIS_PERIOD_COST_THRESHOLD` | `SPEND_ANALYSIS_PERIOD_COST_THRESHOLD` | BFF & Agent | MTD/30-day aggregated spend threshold (default `2.0` / £2.00) to filter negligible rows in spend analysis. |
| `spend_analysis_waste_cost_threshold` | `vars.SPEND_ANALYSIS_WASTE_COST_THRESHOLD` | `SPEND_ANALYSIS_WASTE_COST_THRESHOLD` | BFF & Agent | Aggregated monthly storage/secret waste threshold (default `0.2` / £0.20) to filter negligible idle resources in spend analysis. |
| `cloud_run_staging_min_instances` | `vars.CLOUD_RUN_STAGING_MIN_INSTANCES`| N/A | Cloud Run Deploy | Minimum containers for Staging BFF. |
| `cloud_run_staging_max_instances` | `vars.CLOUD_RUN_STAGING_MAX_INSTANCES`| N/A | Cloud Run Deploy | Maximum containers for Staging BFF. |
| `agent_runtime_staging_min_instances` | `vars.AGENT_RUNTIME_STAGING_MIN_INSTANCES`| N/A | Agent Runtime Deploy | Minimum containers for Staging Agent. |
| `agent_runtime_staging_max_instances` | `vars.AGENT_RUNTIME_STAGING_MAX_INSTANCES`| N/A | Agent Runtime Deploy | Maximum containers for Staging Agent. |


## Infrastructure Discovery Scoping

The application uses a **Discovery-Based Architecture** to map the infrastructure footprint. It supports two scoping strategies, each with specific IAM requirements:

### 1. Organization Scope (Recommended for Enterprise)

If `google_cloud_organization_id` is provided in your `env.tfvars`:
- **IAM**: Terraform grants `roles/cloudasset.viewer`, `roles/recommender.viewer`, `roles/cloudaicompanion.user`, `roles/geminicloudassist.user`, `roles/monitoring.viewer`, and `roles/logging.viewer` to both Prod and Staging app service accounts at the **Organization level**. *(In multi-team enterprise deployments, narrow Org-level `roles/logging.viewer` to Prod or scoped Log Views.)*
- **Requirement**: The identity running `terraform apply` **must** have `roles/resourcemanager.organizationAdmin` (or equivalent) to modify Organization-level IAM policies.
- **Search**: The agent performs efficient global Asset Inventory searches across all projects **inside** the organisation.

### 2. Standalone / Orgless Projects (Hybrid or Org-less Accounts)

Even when you **do** have an Organisation, any standalone projects linked to your billing account that sit **outside** the org are NOT covered by Org-level IAM. (The same applies if `google_cloud_organization_id` is `""`.)
- **Discovery**: The agent discovers billing-linked projects via the Cloud Billing API (`roles/billing.viewer`).
- **Required Roles**: Each standalone/orgless project needs **both** `roles/cloudasset.viewer` (IAM policy inspection) and `roles/browser` (active-project confirmation via `projects.list(filter="lifecycleState:ACTIVE")`), plus `roles/recommender.viewer`, `roles/cloudaicompanion.user`, `roles/geminicloudassist.user`, `roles/monitoring.viewer`, and `roles/logging.viewer` for live GA Recommender insights, Cloud Monitoring/Audit Log forensics, and Cloud Assist MCP calls.
- **Option A — Recommended (IaC)**: Add the project IDs to `orgless_monitored_project_ids` in `deployment/terraform/vars/env.tfvars` (and `.enc`), then run `make tf-plan && make tf-apply`.
- **Option B — Manual (`gcloud`)**: Run the [Consolidated IAM Setup Script](#1-consolidated-iam-setup-script) below. (Make sure your active `gcloud` account has `roles/resourcemanager.projectIamAdmin` or `roles/owner` on those standalone projects.)

## Managing Secrets & Variables

This project uses **git-crypt** to manage sensitive information. To prevent accidental exposure, we use a "shadow file" strategy for Terraform variables.

### Terraform Variable Files

- **Local Only (Ignored)**: `env.tfvars` files are used for local execution but are listed in `.gitignore`. They are **never** committed to the repository in plain text.

## Remote State Management

The Terraform state for this project is stored remotely in a **Google Cloud Storage (GCS) bucket**.

- **Bucket**: `finops-admin-prd-tfstate`
- **Location**: `eu` (Multi-region)
- **Features**: Versioning enabled, uniform bucket-level access.

## Custom Domain Mapping

The system supports mapping custom subdomains to Cloud Run via Terraform. The environment mappings are:
* **Staging / Dev Endpoint**: [https://smart-finops-dev.just2good.co.uk/](https://smart-finops-dev.just2good.co.uk/)
* **Production Endpoint**: [https://smart-finops.just2good.co.uk/](https://smart-finops.just2good.co.uk/)

The configuration is specified in your `env.tfvars`:
- `prod_app_domain_name` for the production endpoint
- `staging_app_domain_name` for the staging endpoint

Terraform prepares the Cloud Run domain mappings (`google_cloud_run_domain_mapping`). Since this project pairs Cloud Run directly with an external registrar (e.g., IONOS) instead of Google Cloud DNS, the actual DNS records aren't fully localized within Google Cloud.

**Manual Verification Requirement**: 
When `terraform apply` finishes, it outputs a `cloud_run_domain_mappings` block containing the required DNS validation records. You must manually copy these records (usually CNAME, A, or AAAA) into your IONOS (or other DNS provider's) interface for the domain to point correctly to Cloud Run.

## Identity-Aware Proxy (IAP) Security

This project implements **Native (Built-in) IAP for Cloud Run**, providing enterprise-grade security directly at the serverless service level *without* requiring an external Global HTTPS Application Load Balancer (ALB).

### How Native IAP Works Under the Hood

![Built-in IAP Authentication Flow for Cloud Run](../docs/images/cloudrun_iap_flow.png)

1. **Request Interception**: All public traffic hitting the Cloud Run URL is intercepted at the Google Cloud front-end by the built-in IAP proxy layer before reaching the container.
2. **User Authentication**: Unauthenticated users are redirected to the Google OAuth consent screen. Native IAP requires this consent screen to be configured as **Internal** (restricted to members of your Google Workspace/Cloud Organization `123456789012`).
   > [!IMPORTANT]
   > **Domain Organization Constraint**: Because the OAuth Consent Screen for built-in IAP is configured as **Internal**, Google restricts logins exclusively to accounts belonging to the target organization domain (Workspace/Cloud Identity). When verifying access, you **must use an allowed user account from that exact same domain**. Personal `@gmail.com` accounts or credentials from external domains will be blocked immediately at the Google OAuth consent gate, even if added to `var.iap_access_emails`.
3. **User Access Authorization**: Once authenticated, IAP evaluates if the user's identity has been granted the **IAP-secured Web App User** (`roles/iap.httpsResourceAccessor`) role. If not, access is blocked at the edge with `HTTP 403 Forbidden`.
4. **Service Invocation**: If the user is authorized, the IAP proxy generates an OIDC token for its own system identity (the **IAP Service Agent**) and calls the underlying, private Cloud Run container. Cloud Run verifies that the IAP Service Agent is authorized to invoke the container via the **Cloud Run Invoker** (`roles/run.invoker`) IAM binding.

### Infrastructure Configuration (Terraform)

The architecture is managed cleanly in two Terraform files:

1. **Service Enablement ([service.tf](terraform/service.tf))**:
   The native integration is enabled directly on the Cloud Run resource with the `iap_enabled = true` parameter (which requires the `google-beta` provider).
2. **Identity Creation ([iam.tf](terraform/iam.tf))**:
   The Google-managed IAP Service Agent is explicitly provisioned in each project:
   ```hcl
   resource "google_project_service_identity" "iap_sa" {
     provider = google-beta
     service  = "iap.googleapis.com"
   }
   ```
   This generates an internal identity format: `service-PROJECT_NUMBER@gcp-sa-iap.iam.gserviceaccount.com`.
3. **Invoker IAM Binding ([iam.tf](terraform/iam.tf))**:
   The `google_cloud_run_v2_service_iam_member` resource grants `roles/run.invoker` to the generated IAP Service Agent.
4. **User Access Binding ([iam.tf](terraform/iam.tf))**:
   The `google_iap_web_cloud_run_service_iam_binding` resource maps your environment-specific `var.iap_access_emails` directly to the `roles/iap.httpsResourceAccessor` role.

### CLI Deployment & Parity Coordination

To prevent Terraform from trying to strip or revert the deployment-metadata and IAP signatures generated by `gcloud` builds, a `lifecycle` block is configured in [service.tf](terraform/service.tf) to ignore changes to the `annotations`, `client`, and `client_version` fields.

## Deployment Commands

Deploying FinSavant to the Gemini Enterprise Agent Runtime requires coordinating three distinct steps: provisioning infrastructure (Terraform), deploying the agent logic (Agent Runtime), and deploying the container BFF proxy (Cloud Run).

> [!IMPORTANT]
> **Deployment Sequence Dependency**: Every time you update and redeploy the backend agent logic via `make deploy-agent-runtime`, a new Agent Runtime (`reasoningEngine`) instance ID is created on Google Cloud. You **must** immediately redeploy the Cloud Run service (`make deploy-cloud-run`) afterwards so the front-end/BFF is updated to route user traffic to the new agent instance.

### 1. Provision Base Infrastructure (Terraform)

Terraform sets up all required service accounts, IAM permission bindings (like BigQuery and Cloud Asset viewer roles), logging storage buckets, and Google API enablement.

```bash
cd deployment/terraform
terraform init
terraform plan -var-file=vars/env.tfvars -out=tfplan
terraform apply tfplan
```

### 2. Deploy Agent Logic to Gemini Enterprise Agent Runtime

Compile the dependencies and package/upload the Python agent logic (configured in the `app/` folder) to the managed Gemini Enterprise Agent Runtime (Agent Platform):

```bash
make deploy-agent-runtime
```
*   **What this does**: It compiles staging dependencies to `agent/finops_agent/requirements.txt`, packages the `app` source files, and deploys it to the regional Agent Runtime in Google Cloud.
*   **Result**: A new Agent Runtime (`reasoningEngine`) resource instance is created on Agent Platform.

### 3. Deploy the Cloud Run BFF and Frontend

Deploy the unified frontend and BFF container. This target automatically fetches the latest deployed agent runtime ID and binds it.

```bash
make deploy-cloud-run
```
*   **How it resolves the ID**: During execution, the Makefile runs a helper Python script (`scripts/get-agent-runtime-id.py`) which queries Agent Platform for the most recently deployed Agent Runtime matching your backend service name (`smart-gcp-finops-backend`).
*   **How it routes**: The Makefile captures this newly retrieved ID and injects it as the `AGENT_RUNTIME_ID` environment variable in the Cloud Run deployment parameters. When the container boots, the FastAPI BFF detects this variable and automatically acts as a proxy, streaming chat sessions directly to the remote Agent Runtime instead of using a local container runner.

## CI/CD Pipeline Flow

All of the deployment orchestration steps above are fully automated in our GitHub Actions workflows:
- **Continuous Integration (Staging)**: Triggers automatically on pushes or merges to `main`. It runs tests, deploys the agent logic to the staging Agent Runtime, extracts the generated runtime ID, and deploys the container to the staging Cloud Run service. (Pull requests against branches only execute quality checks, like linting and pytest tests, but do not trigger any deployments).
- **Continuous Delivery (Production)**: Triggers manually via the Actions tab. It deploys the verified codebase to the production Agent Runtime, extracts the runtime ID, and deploys the BFF to Production Cloud Run.

## IAM Permissions & Validation
For the agent and the executive dashboard to discover GCP resources, query active recommendations, and run cost audits, the querying developer's account (and the deployed application service account) must have the appropriate IAM roles and enabled APIs across the organisation and any standalone/orgless projects.

> [!NOTE]
> **Terraform already manages all App SA bindings** (including standalone/orgless projects listed in `orgless_monitored_project_ids`). Use the script below for **initial bootstrapping, local developer user grants, or ad-hoc standalone projects** not yet added to `env.tfvars`.

### 1. Consolidated IAM Setup Script

Set the environment variables at the top of the block before running. Each command is idempotent (`--condition=None`):

```bash
# ==============================================================================
# Set your environment variables
# ==============================================================================
export ORG_ID="575085288570"                     # Your Google Cloud Organization ID
export DEVELOPER_EMAIL="real.dazbo@gmail.com"     # Primary developer user email
export DEVECO_EMAIL="derailed.dash@gmail.com"    # Backup/co-developer user email
export DEV_PROJECT="finops-admin-dev"             # Staging/Dev project ID
export PROD_PROJECT="finops-admin-prd"            # Production project ID

# App Service Account emails (created by Terraform)
export DEV_SA_EMAIL="smart-gcp-finops-app@${DEV_PROJECT}.iam.gserviceaccount.com"
export PROD_SA_EMAIL="smart-gcp-finops-app@${PROD_PROJECT}.iam.gserviceaccount.com"

# Arrays of members and standalone (orgless) billing-linked projects
export MEMBERS=(
  "user:${DEVELOPER_EMAIL}"
  "user:${DEVECO_EMAIL}"
  "serviceAccount:${DEV_SA_EMAIL}"
  "serviceAccount:${PROD_SA_EMAIL}"
)
export ORGLESS_PROJECTS=(
  "your-orgless-project-1"
  "your-orgless-project-2"
)

# ==============================================================================
# 1. Organization-Level Permissions (covers all projects INSIDE the org)
# ==============================================================================
# - roles/cloudasset.viewer: Discover resources and verify user IAM access.
# - roles/recommender.viewer: Query GA Cloud Recommender v1 rightsizing insights.
# - roles/cloudaicompanion.user, roles/geminicloudassist.user: Cloud Assist MCP (includes mcp.tools.call).
# - roles/monitoring.viewer, roles/logging.viewer: Telemetry & Audit Log forensics.
# ==============================================================================
for member in "${MEMBERS[@]}"; do
  echo "Binding Organization-level roles to $member..."
  for role in roles/cloudasset.viewer roles/recommender.viewer roles/cloudaicompanion.user roles/geminicloudassist.user roles/monitoring.viewer roles/logging.viewer; do
    gcloud organizations add-iam-policy-binding "$ORG_ID" \
      --member="$member" \
      --role="$role" \
      --condition=None
  done
done

# ==============================================================================
# 2. Standalone / Orgless Project-Level Permissions
# ==============================================================================
# Org-level bindings do NOT inherit to standalone billing-linked projects.
# - roles/cloudasset.viewer: Verify user IAM access via searchAllIamPolicies.
# - roles/browser: REQUIRED so projects.list(lifecycleState:ACTIVE) does not
#   silently prune the orgless project back out during project discovery.
# - roles/recommender.viewer, roles/monitoring.viewer, roles/logging.viewer,
#   roles/cloudaicompanion.user, roles/geminicloudassist.user.
# ==============================================================================
for proj in "${ORGLESS_PROJECTS[@]}"; do
  for member in "${MEMBERS[@]}"; do
    echo "Binding standalone project-level roles to $member on $proj..."
    for role in roles/cloudasset.viewer roles/browser roles/recommender.viewer roles/cloudaicompanion.user roles/geminicloudassist.user roles/monitoring.viewer roles/logging.viewer; do
      gcloud projects add-iam-policy-binding "$proj" \
        --member="$member" \
        --role="$role" \
        --condition=None
    done
  done
done
```

### 2. Required APIs Configuration

Ensure the following APIs are enabled in your projects:
- **Cloud Resource Manager API** (`cloudresourcemanager.googleapis.com`)
- **Recommender API** (`recommender.googleapis.com`)
- **Gemini Cloud Assist API** (`geminicloudassist.googleapis.com`)
- **Cloud AI Companion API** (`cloudaicompanion.googleapis.com`)

Staging and production projects managed by Terraform will automatically have these APIs enabled. For any standalone or scratch project (such as `scratch-dev-428715`), you must enable them manually:

```bash
# Enable required APIs on the scratch project
gcloud services enable cloudresourcemanager.googleapis.com --project="scratch-dev-428715"
gcloud services enable recommender.googleapis.com --project="scratch-dev-428715"
gcloud services enable geminicloudassist.googleapis.com --project="scratch-dev-428715"
gcloud services enable cloudaicompanion.googleapis.com --project="scratch-dev-428715"
```

### 3. Gemini Cloud Assist Permissions & Troubleshooting

If the `cloud_advisor` subagent logs reveal an HTTP `403 Forbidden` from `https://geminicloudassist.googleapis.com/mcp` during execution, ensure the following project-level roles are assigned to the querying identity (already configured automatically for SAs by Terraform):

* **Gemini Cloud Assist User** (`roles/geminicloudassist.user`)
* **Cloud AI Companion User** (`roles/cloudaicompanion.user`)

You can apply them manually for local testing:

```bash
# Grant to Local Developer User on Dev project
gcloud projects add-iam-policy-binding "finops-admin-dev" \
    --member="user:real.dazbo@gmail.com" \
    --role="roles/geminicloudassist.user"

gcloud projects add-iam-policy-binding "finops-admin-dev" \
    --member="user:real.dazbo@gmail.com" \
    --role="roles/cloudaicompanion.user"
```

### 4. External (`@gmail.com`) Users & Custom OAuth for Cloud Run IAP

By default, Cloud Run IAP uses a Google-managed OAuth client restricted to **Internal** (Google Workspace) identities. External `@gmail.com` accounts will receive `"You don't have access"` even when granted `roles/iap.httpsResourceAccessor`.

To allow external `@gmail.com` accounts alongside Workspace users, configure a **custom External OAuth client** once per environment (repeat for `finops-admin-dev` if desired):

1. **Configure Google Auth Platform Audience**:
   - In Cloud Console, open **Google Auth Platform → Audience** for the target project (e.g. `finops-admin-prd`).
   - Click **Get started** (or **Make external**), select **External**, and either **Publish app** (no verification required for basic sign-in scopes) or add your allowed emails under **Test users**.
2. **Create a Custom OAuth 2.0 Web Client**:
   - Open **Google Auth Platform → Clients → Create client → Web application** (e.g. `FinSavant IAP`).
   - Leave **"Use this client for an AI-powered agent"** **unchecked** (this client is strictly for human browser sign-in through IAP).
   - Add this exact **Authorised redirect URI** (replace `<CLIENT_ID>` with the generated Client ID) and click **Save**:
     ```text
     https://iap.googleapis.com/v1/oauth/clientIds/<CLIENT_ID>:handleRedirect
     ```
3. **Bind the Custom OAuth Client to Cloud Run IAP** (use a temporary file outside the repo and delete it immediately — never commit the client secret):
   ```bash
   cat <<'EOF' > /tmp/iap-oauth.yaml
   accessSettings:
     oauthSettings:
       clientId: YOUR_CLIENT_ID
       clientSecret: YOUR_CLIENT_SECRET
   EOF
   gcloud iap settings set /tmp/iap-oauth.yaml \
     --project=finops-admin-prd \
     --resource-type=cloud-run \
     --region=europe-west1 \
     --service=smart-gcp-finops
   rm -f /tmp/iap-oauth.yaml
   ```

> [!NOTE]
> **Why this isn't in Terraform**: Google deprecated and retired the programmatic IAP OAuth Admin APIs (`gcloud iap oauth-brands` / `oauth-clients`) in March 2026, so custom OAuth clients are created in Cloud Console and bound once via `gcloud iap settings set`. Keeping `clientSecret` out of Terraform state also avoids persisting secrets in remote state buckets.

### 5. Verification Command

To verify that your local user has the required access to search IAM policies, run:

```bash
gcloud asset search-all-iam-policies \
    --scope="organizations/$GOOGLE_CLOUD_ORGANIZATION" \
    --query="policy:$LOCAL_DEVELOPER_EMAIL"
```

## Optional Hourly Fast-Burn Alert Job

An opt-in Cloud Run Job and Cloud Scheduler trigger live in [fast_burn_job.tf](terraform/fast_burn_job.tf) (disabled by default: `enable_fast_burn_alert_job = false`). It invokes [scripts/fast_burn_alert.py](../scripts/fast_burn_alert.py) to probe API volume spikes, `429`/`5xx` error-rate surges, and hourly BigQuery burn, emitting deep links (`/?prompt=...`) back into FinSavant.

- `enable_fast_burn_alert_job` (`bool`, default `false`): Creates `google_cloud_run_v2_job.fast_burn_alert`, `google_cloud_run_v2_job_iam_member.fast_burn_scheduler_invoker` (`roles/run.invoker`), and `google_cloud_scheduler_job.fast_burn_alert_schedule`.
- `fast_burn_webhook_secret_id` (`string`, default `""`): Optional Secret Manager secret ID holding the HTTPS Slack/webhook URL (mounted via `secret_key_ref`, never stored in plaintext env vars); when empty, the job runs in safe dry-run logging mode.
- `fast_burn_projects` (`list(string)`, default `[]`): Optional project IDs passed via `FAST_BURN_PROJECTS` (defaults to `GOOGLE_CLOUD_BILLING_PROJECT`).
- `fast_burn_schedule` (`string`, default `"0 * * * *"`): UTC cron expression for Cloud Scheduler.
- **Image & IAM notes**: Point the job image at the built BFF container image (which bundles `scripts/fast_burn_alert.py` and runs `python scripts/fast_burn_alert.py` directly on the venv `PATH`). Ensure the App SA has `roles/monitoring.viewer` on monitored projects (and `roles/secretmanager.secretAccessor` on the webhook secret if configured).
- Local dry-run: `uv run python scripts/fast_burn_alert.py --projects my-project --finsavant-url https://smart-finops-dev.just2good.co.uk`.

For more details on the agent logic, refer to the [Architecture Guide](../docs/architecture-and-walkthrough.md).
