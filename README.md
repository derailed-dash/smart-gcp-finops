# FinSavant: Dazbo's Google Cloud FinOps Intelligence

An agentic FinOps solution for Google Cloud Platform (GCP) created by [Dazbo](https://dazbo.co.uk) that empowers Cloud Platform Engineers and FinOps Practitioners to manage, understand, and optimise cloud spend across their entire organisation.

![FinSavant](docs/images/finsavant-explain-spike.png)

## Table of Contents

- [Features](#features)
- [Documentation Index](#documentation-index)
- [Associated Articles](#associated-articles)
- [Target Audience & Success Metrics](#target-audience--success-metrics)
- [Project Structure](#project-structure)
- [Requirements](#requirements)
- [Quick Start](#quick-start)
- [Commands](#commands)
- [Local Development & Testing Flow](#local-development--testing-flow)
  - [Run as Standalone Services (Hot-Reloading)](#run-as-standalone-services-hot-reloading)
  - [Step 1: Initialise Dependencies](#step-1-initialise-dependencies)
  - [Step 2: Run the Application](#step-2-run-the-application)
  - [Run as a Single Docker Container](#run-as-a-single-docker-container)
  - [Step 3: Run Tests & Quality Gates](#step-3-run-tests--quality-gates)
  - [Interactive Notebook Prototyping](#interactive-notebook-prototyping)
- [CI/CD & Deployment Flow](#cicd--deployment-flow)
  - [GitHub Actions Pipelines](#github-actions-pipelines)
- [IAM Permissions & Validation](#iam-permissions--validation)
- [Technical Architecture](#technical-architecture)
- [Useful Links & References](#useful-links--references)
- [License](#license)

## Features

*   **Cost Exploration & Forecasting**: BQ billing data analysis.
*   **Zombie Asset Sweeps**: CAI-based scans of unattached disks and idle IPs.
*   **AI-powered Rightsizing Recommendations**: Gemini Cloud Assist and Developer Knowledge grounded best practices.

For detailed functional specifications, refer to the [Product Requirement Document](docs/PRODUCT.md).

[![My Google FinOps AI Agent using ADK, BQ, Cloud Asset Inventory, and Google Developer Knowledge MCP](https://img.youtube.com/vi/zs_IRUxIx4E/maxresdefault.jpg)](https://youtu.be/zs_IRUxIx4E)

## Documentation Index

| Document | Purpose |
| :--- | :--- |
| [docs/PRODUCT.md](docs/PRODUCT.md) | Product requirements, personas, functional scope, and success metrics |
| [docs/architecture-and-walkthrough.md](docs/architecture-and-walkthrough.md) | System blueprint, ADR table, 3-layer caching, and component data flows |
| [docs/DESIGN.md](docs/DESIGN.md) | Emerald Cyber visual identity, Stitch YAML tokens, and UI components |
| [docs/testing.md](docs/testing.md) | Test strategy, static quality gates, unit/integration suites, and ADK evals |
| [docs/RUBRIC.md](docs/RUBRIC.md) | 3-tier verification rubric (`B1`–`B18`) for `tiered-rubric-loop` |
| [docs/authentication-and-costs.md](docs/authentication-and-costs.md) | Authentication model (Gemini Platform IAM vs `GEMINI_API_KEY`) and cost drivers |
| [docs/UPGRADING-GEMINI-AND-INTERACTIONS.md](docs/UPGRADING-GEMINI-AND-INTERACTIONS.md) | Gemini 4 / Helium & Interactions API migration log |
| [docs/spec_multiagent_split.md](docs/spec_multiagent_split.md) | Multi-agent split technical specification |
| [docs/agent-bootstrap.md](docs/agent-bootstrap.md) | Historical Agent Runtime bootstrapping & migration log |
| [deployment/README.md](deployment/README.md) | Terraform IaC, secrets handling, IAM, and CI/CD pipelines |
| [TODO.md](TODO.md) | High-level roadmap and feature backlog |

## Associated Articles

This repository is associated with a multi-part series of articles documenting the design, implementation, and deployment of FinSavant:

1. Goals, Architecture, and Tech Stack: Capabilities, project goals, target architecture, technology stack, and design decisions.
2. Dev Environment Setup with Google Antigravity, ADK, Agents CLI, MCP & Skills
3. Building the dynamic UI with A2UI
4. Authentication with IAP, Terraform, and CI/CD
5. Observing, Evaluating & Tuning Our Agent with Agent Platform

## Target Audience & Success Metrics

For details on user personas, organizational scopes, and key success metrics, see the [Product Requirement Document](docs/PRODUCT.md).

## Project Structure

```text
smart-gcp-finops/
├── agent/                # ADK agent package Runtime Package (ADK Agent)
│   ├── finops_agent/          # Root agent
│   │   ├── app_utils/             # CAI, BQ tools, credential & cache helpers
│   │   ├── agent.py               # Root agent definitions & tool routing
│   │   ├── deploy_to_agent_runtime.py   # Deploys agent to Agent Runtime
│   │   ├── agent_runtime_app.py   # Bootstrapper for remote Agent Runtime
│   │   └── requirements.txt   # Dynamically generated at deploy time
│   ├── .env              # Agent specific environment vars
│   ├── agents-cli-manifest.yaml   # ADK Agent CLI manifest to support lifecycle
│   ├── Dockerfile             # For deploying agent to Agent Runtime
│   └── pyproject.toml         # Agent runtime dependencies
├── bff/                  # Backend-for-Frontend (API)
│   ├── Dockerfile             # UI/BFF-only Dockerfile
│   └── fast_api_app.py        # BFF FastAPI
├── deployment/           # Infrastructure & Setup
│   └── terraform/             # TF IaC
├── docs/                 # Project documentation
│   ├── images/                # Diagrams and architectural visual assets
│   ├── DESIGN.md              # Visual identity, components, and UI design
│   ├── PRODUCT.md             # Product requirements, specifications, and success metrics
│   ├── RUBRIC.md              # 3-tier verification rubric (B1–B18)
│   ├── UPGRADING-GEMINI-AND-INTERACTIONS.md # Gemini 4 / Helium & Interactions API upgrade log
│   ├── architecture-and-walkthrough.md # Solution blueprints, ADRs, and component data flows
│   ├── authentication-and-costs.md # Authentication model (Gemini Platform IAM vs API key) and cost drivers
│   └── testing.md             # Testing strategy and verification instructions
├── frontend/             # React UI frontend
│   ├── src/                   # Application source code
│   └── index.html             # Homepage
├── notebooks/            # Jupyter notebooks for prototyping and evaluation
│   └── adk_app_testing.ipynb  # Interactive playground for testing local and remote runs
├── scripts/              # Env setup and other utility scripts
├── tests/                # Unit and integration test suites
├── .agents/              # Workspace Gemini configuration (e.g. MCP settings)
├── .github/              # GitHub Actions workflows and CI/CD
├── .env                  # Root environment vars (dev setup, unified container)
├── .envrc                # Automatically launch when entering this directory
├── .gitignore            # Exclude from git
├── Dockerfile            # Configuration for the unified development image
├── Makefile              # Centralised developer convenience commands
├── GEMINI.md             # Development agent context & guidelines
├── LICENSE               # Standard open-source license file
├── pyproject.toml        # Root project configuration / dependencies
├── README.md             # Developer documentation homepage
└── TODO.md               # TODO list
```

## Dependency Management

> [!IMPORTANT]
> **This repository maintains two separate `pyproject.toml` files:**
*   **Root [pyproject.toml](./pyproject.toml)**: Governs the BFF (Backend-for-Frontend) container, serving FastAPI, Uvicorn, and client SDKs on Cloud Run.
*   **Agent [agent/pyproject.toml](./agent/pyproject.toml)**: Governs the standalone ADK (Agent Development Kit) agent environment deployed to the managed Agent Runtime.
>
> **Developers must maintain and synchronise both files** when adding or updating shared dependencies (such as `google-adk`, `google-genai`, or `google-cloud-asset`). After modifying either `pyproject.toml`, run `uv lock` in the project root to update the workspace-wide `uv.lock` file.

## Requirements

Before you begin, ensure you have:
- **uv**: Python package manager (Python 3.13+)
- **Google Cloud SDK**: Authenticated with your GCP project
- **Terraform**: For infrastructure deployment
- **make**: Build automation tool

## Quick Start

Install required packages and launch the local development environment:

```bash
make install && make playground
```

## Commands

| Command              | Description                                                       |
| -------------------- | ----------------------------------------------------------------- |
| `make install`       | Install dependencies using `uv`                                   |
| `make playground`    | Launch local development environment (ADK Dev UI)                 |
| `make run-backend`   | Run the Backend BFF Server locally (runs agent locally unless `AGENT_RUNTIME_ID` is set) |
| `make run-frontend`  | Launch the Vite Dev Server for the React UI                       |
| `make lint`          | Run backend code quality checks (`ruff`, `codespell`, `ty`)       |
| `make test-ui`       | Run frontend compiler and lint checks (TypeScript, ESLint)        |
| `make test`          | Run unit tests (`pytest tests/unit`)                              |
| `make eval`          | Run FinOps ADK evaluations (`finops_scenarios.evalset.json` via `tests/eval/finops_eval_agent`; see [docs/RUBRIC.md](docs/RUBRIC.md) for the 3-tier rubric) |
| `make build`         | Shortcut to build the unified production container image locally    |
| `make docker-build`  | Build the unified production container image (React + FastAPI) locally |
| `make docker-run`    | Run the built container locally (runs agent locally by default; set `DOCKER_AGENT_RUNTIME_ID` to proxy) |
| `make run`           | Shortcut for `make docker-run` to run the container locally        |
| `make tf-plan`       | Initialise Terraform and plan infrastructure deployment           |
| `make tf-apply`      | Initialise Terraform and apply deployment configuration           |
| `make deploy-agent-runtime` | Deploy backend agent code to Agent Runtime   |
| `make get-agent-runtime-id` | Retrieve the deployed Agent Runtime ID (resource URN)              |
| `make deploy-cloud-run` | Deploy BFF container to Cloud Run using Cloud Build. Pass `LOG_LEVEL=DEBUG` to enable debugging |


## Local Development & Testing Flow

The application can be run locally in two different ways:
1. **Standalone Services** (recommended for active development): Runs the React frontend and FastAPI backend as separate, hot-reloading processes.
2. **Unified Docker Container**: Runs the entire application (compiled React assets + FastAPI backend) inside a single local Docker container, replicating the production environment.

### Run as Standalone Services (Hot-Reloading)

To run the React frontend and FastAPI backend locally as standalone services, follow this developer workflow:

### Step 1: Initialise Dependencies

Install both the backend Python package dependencies (`uv sync`) and the React frontend package dependencies (`npm install`) automatically in one step:
```bash
make install
```

### Step 2: Run the Application

You will need two separate terminal sessions to run both servers concurrently with hot-reloading:

*   **Terminal 1 (Backend)**: Spin up the FastAPI Backend BFF on `http://localhost:8000`:
    ```bash
    make run-backend
    ```
*   **Terminal 2 (Frontend)**: Spin up the Vite dev server on `http://localhost:5173`:
    ```bash
    make run-frontend
    ```
Open your browser and navigate to `http://localhost:5173`. The frontend automatically proxies all `/api` and `/events` queries to the backend.

### Run as a Single Docker Container

Alternatively, you can run the entire unified container (which bundles both the compiled React frontend and the FastAPI backend) locally using Docker:

```bash
# Build the unified container image locally
make docker-build

# Run the container locally in fallback mode (executes agent locally in-container)
make docker-run

# Run the container locally in remote proxy mode (connects to remote Agent Runtime):
make docker-run DOCKER_AGENT_RUNTIME_ID=$(AGENT_RUNTIME_ID)
```
This launches the application on `http://localhost:8000`, running exactly as it would on Cloud Run.

### Step 3: Run Tests & Quality Gates
Before committing any changes to git, verify both the backend and frontend are healthy:

*   **Backend Linting & Types**: Run `ruff` linting/formatting and `ty` static typing checks:
    ```bash
    make lint
    ```
*   **Frontend Linting & Compile**: Run `eslint` checks and compile the production bundle to verify zero TypeScript errors:
    ```bash
    make test-ui
    ```
*   **Unit & Integration Tests**: Execute backend pytest coverage checks:
    ```bash
    make test
    ```
*   **ADK Evaluations & 3-Tier Rubric**: Validate routing, tool selection, and response quality against [tests/eval/evalsets/finops_scenarios.evalset.json](tests/eval/evalsets/finops_scenarios.evalset.json) and [docs/RUBRIC.md](docs/RUBRIC.md):
    ```bash
    make eval
    ```

### Interactive Notebook Prototyping

An interactive notebook is available at [adk_app_testing.ipynb](notebooks/adk_app_testing.ipynb) for testing the agent in a sandbox environment. This allows:
- **Local Testing**: Instantiating the agent logic locally within the project virtual environment.
- **Remote Testing (Agent Runtime)**: Interacting with the deployed Agent Runtime.
- **Remote Testing (Cloud Run)**: Triggering the deployed uvicorn server/SSE streaming interface.

For full usage instructions, refer to the [Testing Guide](docs/testing.md#interactive-testing-via-jupyter-notebook).

### Debug Logging

FinSavant is pre-configured with detailed debug logs to trace remote session creation, agent queries, and incoming event payloads.

To enable full debug logging in local development or deployed Cloud Run instances:

*   **Local Development**: Set the environment variable in your local `.env` file:
    ```env
    LOG_LEVEL=DEBUG
    ```
*   **Deployed Environments**: Redeploy the Cloud Run BFF passing the `LOG_LEVEL` make variable:
    ```bash
    make deploy-cloud-run LOG_LEVEL=DEBUG
    ```
    This updates the container's environment variables and outputs logs to Google Cloud Logging at the `DEBUG` level.

## CI/CD & Deployment Flow

FinSavant utilises a decoupled GitHub Actions pipeline to enforce a strict quality gate before releasing code to Production. The architecture splits the application into two deployed targets:
1. **Agent Logic (Agent Runtime)**: Managed serverless environment hosting the agent's Python code, callbacks, and tools.
2. **BFF + UI (Cloud Run)**: A lightweight container hosting the static React assets and a FastAPI thin proxy layer.

### GitHub Actions Pipelines

* **Continuous Integration (Staging)**: 
  - **Trigger**: Automatic on pushes or merges to the `main` branch. (Pull requests against branches only run linting, unit, and integration tests to ensure code health, but do not deploy anything to GCP).
  - **Actions**: The [.github/workflows/staging.yaml](.github/workflows/staging.yaml) workflow automatically packages and deploys the agent logic to the staging Agent Runtime (`finops-admin-dev`), extracts the resulting `AGENT_RUNTIME_ID`, builds the unified container image, and deploys it to the Staging Cloud Run BFF with the correct engine ID.
* **Verification**: Verify the staging environment to ensure all agent tools, BigQuery MCP connections, and React component renders function correctly.
* **Manual Gate (Production)**: 
  - **Trigger**: Manual trigger ("workflow dispatch") in GitHub Actions.
  - **Actions**: The [.github/workflows/deploy-to-prod.yaml](.github/workflows/deploy-to-prod.yaml) workflow deploys the agent to the production Agent Runtime (`finops-admin-prd`), extracts the production ID, and deploys the BFF container to Production Cloud Run.

For details on network variables, service accounts, and Terraform variable propagation, refer to the [Deployment README](deployment/README.md).

### Accessing the Environments

IAP is enabled. Access the deployments via their respective custom domain URLs:
* **Staging / Dev Endpoint**: [https://smart-finops-dev.just2good.co.uk/](https://smart-finops-dev.just2good.co.uk/)
* **Production Endpoint**: [https://smart-finops.just2good.co.uk/](https://smart-finops.just2good.co.uk/)

> **Using external `@gmail.com` accounts with IAP?** Cloud Run's default Google-managed OAuth client is Internal/Workspace-only. Follow [External (`@gmail.com`) Users & Custom OAuth for Cloud Run IAP](deployment/README.md#4-external-gmailcom-users--custom-oauth-for-cloud-run-iap) to bind a custom External OAuth client.


## IAM Permissions & Validation

For the agent and the executive dashboard to discover GCP resources, query active recommendations, and run cost audits, the querying developer's account (and the deployed application service account) must have the appropriate IAM roles and enabled APIs across all target projects and the organization.

Please refer to the [IAM Permissions Matrix](deployment/README.md#finops-permissions--roles) and [IAM Permissions & Validation](deployment/README.md#iam-permissions--validation) sections in the Deployment README for:
- The complete **IAM Permissions Matrix** (App SAs, Local Developer User, and CI/CD Runner SA across Billing, Org, Deploy, and Standalone/Orgless scopes).
- Why standalone/orgless billing-linked projects require **both** `roles/cloudasset.viewer` **and** `roles/browser` (plus `roles/recommender.viewer` and `roles/cloudaicompanion.user` for live `optimize_costs` insights) — either via `orgless_monitored_project_ids` in Terraform (recommended) or the **Consolidated IAM Setup Script**.
- Required API activation checklist (`cloudresourcemanager.googleapis.com`, `recommender.googleapis.com`, `geminicloudassist.googleapis.com`, `cloudaicompanion.googleapis.com`) on standalone/scratch projects.
- Gemini Cloud Assist troubleshooting and the validation command to verify your user's permissions.

## Technical Architecture

- **Orchestration**: Built with **Google ADK** for robust multi-agent orchestration, session context management, and telemetry.
- **APIs**: Google Cloud Assist API, Google Developer Knowledge API, and Cloud Asset Inventory.
- **Data Layer**: Direct semantic schema access to BigQuery via native ADK `BigQueryToolset` and cached SQL query execution.
- **Infrastructure**: GCS-backed remote state for consistent multi-environment management managed via Terraform.
- **Frontend**: React (TypeScript) built with **Stitch** for high information density, utilising **Agent-to-UI (A2UI)** to dynamically render rich components like tables and charts.
- **Security Boundary, Fail-Closed Auth & Row-Level Filtering**: **Identity-Aware Proxy (IAP)** natively integrated with Cloud Run for enterprise-grade authentication. The FastAPI BFF extracts the user's identity from the `x-goog-authenticated-user-email` header (failing closed with HTTP `401` in remote mode), isolates remote sessions per user, resolves project/org IAM permissions (before any tenant-scoped cache lookup), and wraps all BigQuery queries in a subquery to enforce strict row-level security.
- **Hybrid Execution**: Supports two run modes:
  - *Remote Execution Mode*: The BFF acts as a stateless proxy to the remote agent running on the Google Agent Runtime.
  - *Local Fallback Mode*: If no remote runtime ID is configured, the BFF loads the agent locally inside the container, running the ADK engine using developer Application Default Credentials (ADC).
- **Deployment**: **Unified Container** architecture (bundling compiled React assets + FastAPI) hosted on **Google Cloud Run**.

For a detailed breakdown of authentication options (Gemini Platform IAM vs `GEMINI_API_KEY`) and system cost drivers, refer to the [Authentication & Cost Model Guide](docs/authentication-and-costs.md).

## Useful Links & References

### Dazbo's Portfolio & Publications
- [Dazbo's Portfolio](https://dazbo.co.uk)
- [Using Google IAP with Cloud Run without a Load Balancer (Dazbo on Medium)](https://medium.com/google-cloud/using-google-identity-aware-proxy-iap-with-cloud-run-without-a-load-balancer-27db89b9ed49?sharedUserId=derailed.dash)
- [FinSavant Video Demo (YouTube)](https://youtu.be/zs_IRUxIx4E)

### Agent Platform & ADK
- [Gemini Enterprise Agent Platform Overview](https://docs.cloud.google.com/gemini-enterprise-agent-platform/overview?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)
- [Agent Runtime (ADK Hosting)](https://docs.cloud.google.com/gemini-enterprise-agent-platform/build/runtime?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)
- [ADK Agent Building Guide](https://docs.cloud.google.com/gemini-enterprise-agent-platform/build/adk?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)
- [Agents CLI Documentation](https://google.github.io/agents-cli/?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)
- [ADK BigQuery Tool Integration](https://adk.dev/integrations/bigquery/?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)
- [Agent Registry Overview](https://docs.cloud.google.com/agent-registry/overview?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)
- [GEAP Memory Bank](https://docs.cloud.google.com/gemini-enterprise-agent-platform/scale/memory-bank?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)
- [Agent Gateway Documentation](https://docs.cloud.google.com/gemini-enterprise-agent-platform/govern/gateways/agent-gateway-overview?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)
- [Model Armor Security Overview](https://docs.cloud.google.com/model-armor/overview?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)
- [GEAP Observability & Telemetry](https://docs.cloud.google.com/gemini-enterprise-agent-platform/optimize/observability/overview?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)
- [Agent Evaluations](https://docs.cloud.google.com/gemini-enterprise-agent-platform/optimize/evaluation/agent-evaluation?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)

### Google Cloud Services & APIs
- [Cloud Run Overview](https://docs.cloud.google.com/run/docs/overview/what-is-cloud-run?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)
- [Identity-Aware Proxy (IAP) Overview](https://docs.cloud.google.com/iap/docs/concepts-overview?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)
- [Google Cloud Assist](https://docs.cloud.google.com/cloud-assist/overview?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)
- [Cloud Asset Inventory (CAI) API](https://docs.cloud.google.com/asset-inventory/docs/overview?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)
- [Developer Knowledge MCP Server](https://developers.google.com/knowledge/mcp?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)

### GCP Billing & FinOps
- [Google Cloud FinOps Hub](https://docs.cloud.google.com/billing/docs/how-to/finops-hub?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)
- [BigQuery Billing Exports Setup](https://docs.cloud.google.com/billing/docs/how-to/export-data-bigquery?utm_campaign=DEVECO_GDEMembers&utm_source=deveco)

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.
