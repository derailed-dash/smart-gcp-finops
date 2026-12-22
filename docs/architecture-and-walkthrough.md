---
type: "Architecture"
title: "FinSavant — Architecture & Walkthrough"
description: "System blueprint, ADR table, component diagrams, multi-agent workflows, and caching/security architecture."
status: "stable"
---

# FinSavant - Architecture & Walkthrough

This document serves as the "Blueprint" for the **FinSavant** system (developed by [Dazbo](https://dazbo.co.uk)), detailing the architectural decisions and service relationships.

## Design Decisions (ADRs)

| ADR | Status | Rationale |
|-----|--------|-----------|
| **Vite-React SPA Workspace** | Use an isolated, type-safe React + TypeScript SPA compiled via Vite. Rationale: Vite provides instant Hot Module Replacement (HMR) during dev; TypeScript ensures robust parsing of complex `application/json+a2ui` payloads; compiling to clean static assets maintains a tiny Python container footprint (no Node.js in production). |
| **BFF Architecture** | Use FastAPI as a Backend for Frontend (BFF) to decouple agent logic from the React UI while serving static assets. |
| **For Dev: Unified Container for UI and BFF** | Package React and FastAPI into a single Cloud Run image to simplify CORS, authentication (IAP), and TCO. Only used in the local development environment. |
| **ADK Orchestration** | Google ADK for robust multi-agent coordination, session management, and standardized tool calling. |
| **A2UI Protocol** | Agent-driven rich UI generation (tables, charts, cards) to maintain a professional, information-dense UX. |
| **Native IAP** | Identity-Aware Proxy directly on Cloud Run avoiding the cost and complexity of a Global Load Balancer while maintaining enterprise security. |
| **GCS Remote State** | Store Terraform state on GCS (`finops-admin-prd-tfstate`) to ensure a shared source of truth across CI/CD environments and enable state locking. |
| **Custom Domain Mapping**| Use Cloud Run Domain Mappings over an External ALB + Cloud DNS setup for simplicity and cost optimization. |
| **Cross-Project Billing**| Grant the Application Service Account cross-project access to the BigQuery billing export project (`var.google_cloud_billing_project`) via project-level IAM roles, enabling centralised cost analysis. |
| **BigQuery MCP for local development** | In our development workspace, the BigQuery MCP server (`https://bigquery.googleapis.com/mcp`) is configured in the local `.agents/mcp_config.json` file. This enables developers to have natural language interactions with BigQuery during development, without deploying any code. |
| **BigQuery ADK Toolset (Agent)** | The ADK agent uses the native `BigQueryToolset` (from `google.adk.integrations.bigquery`) with Application Default Credentials (ADC) to query dataset metadata and schemas. By avoiding a separate remote MCP layer, it simplifies authentication, reduces runtime latency, and aligns with ADK best practices. |
| **Organisational CAI Scoping** | Prioritise Organisation-level scopes for CAI lookups but fall back to project-level lookups for any resources not found in the organisation. This ensures complete visibility across all projects linked to the billing account, even those residing in independent projects outside the primary organization. Graceful handling of `403 Forbidden` errors at the organisation level allows for silent fallback to project-level "sniper" queries if the service account lacks top-level permissions. |
| **CAI Zombie Detection** | Specialised Cloud Asset Inventory (CAI) queries as native ADK Python tools rather than using an MCP. This provides efficient, precise identification of unused resources like unattached disks. |
| **Developer Knowledge MCP** | The remote Google Developer Knowledge MCP server (`https://developerknowledge.googleapis.com/mcp`) allows our agent to cross-reference identified infrastructure issues and cost spikes against official GCP best practices, and to provide grounding for general Google-related queries. Additionally, it is fully-managed by Google, so no MCP servers to deploy and manage ourselves. |
| **Direct Table Binding**   | Programmatically resolve and inject the exact standard and resource-level table IDs into the agent system instructions at startup to eliminate table listing/schema exploration latency and avoid self-correction query loops. (_Potentially fragile?_) |
| **Keep-Alive Heartbeat SSE** | Implemented a custom `/api/chat/stream` post-endpoint in FastAPI that streams agent responses via Server-Sent Events, running the agent in a dedicated background thread and writing event logs to an `asyncio.Queue` (with a `: heartbeat\n\n` comment every 15 seconds). Rationale: Prevents event loop blockages and thread pool starvation, ensuring reliable connection streaming on serverless runtimes like Cloud Run. |
| **Context Caching** | Explicit `ContextCacheConfig` was removed during the Gemini 4 / Helium upgrade; `gemini-helium` uses automatic **implicit caching** only. |
| **3-Layer Investigation Caching** | Combines three bounded, LRU-evicted, fail-closed caching layers that share `agent/finops_agent/app_utils/cache_utils.py` helpers (`compute_project_scope_hash`, `resolve_query_cache_ttl`, `strip_force_refresh_directive`): **Layer 1 (BFF SSE cache)** in `bff/fast_api_app.py` (128 entries, keyed on user email + `allowed_projects` hash + normalised prompt, skipped for zero-project users and errors, surfaced with a UI `Refresh` button); **Layer 2 (Agent Runtime query cache)** in `agent/finops_agent/callbacks.py` (128 entries, exact + `FAST_MODEL` semantic match, skipping semantic LLM calls for deterministic 1-click prompts and mismatched ISO dates); and **Layer 3 (Cross-session forensics caches)** in `forensics_tools.py` and `ai_forensics.py` (64 entries each, `copy.deepcopy()` isolated). Smart TTLs apply **60 min** to settled past UTC dates and **5 min** (Layers 1–2) / **2 min** (Layer 3 + live-date session blackboard) to rolling or live queries. Clicking **Refresh** propagates `force_refresh: true` → `[FORCE_REFRESH]`, bypassing reads across Layers 1–3 and overwriting the clean canonical keys. All auth and project-scoping checks run strictly **before** any cache read. |
| **Agent Runtime Hosting** | Agent Runtime on Agent Platform for agent execution, with automatic registration/synchronisation in the central Google Cloud Console Agent Registry catalogue. |
| **BFF Rate Limiting & Fail-Closed IAP** | Implemented `slowapi` rate limiting on the FastAPI BFF endpoints (`/api/chat/stream`, `/api/dashboard`) keyed by the authenticated IAP email, protecting against Denial of Wallet (DoW) on a single Cloud Run instance. In remote mode (`K_SERVICE` or `AGENT_RUNTIME_ID` set), missing IAP headers fail closed with HTTP `401`; remote sessions are isolated per user in `AppState.remote_sessions` and `SessionNotFoundError` retries retain `[SECURITY CONSTRAINT: ...]`. |
| **Gemini Interactions API** | Adopted in hybrid mode (`google-adk 2.17.1`, `google-genai 2.34.0`): enabled (`use_interactions_api=True`) on `FinOpsCoordinator`, `KnowledgeAssistant` (`mode="single_turn"`), and stateless `client.interactions.create(..., store=False)` in semantic cache lookup. Temporarily `False` on the 4 `mode="task"` subagents pending upstream fix for `google/adk-python#8644` (`_get_current_turn_contents()` drops tool results inside `isolation_scope`). See [UPGRADING-GEMINI-AND-INTERACTIONS.md](UPGRADING-GEMINI-AND-INTERACTIONS.md). |
| **ADK Global Plugins** | Register custom plugins subclassing `BasePlugin` at the global `App` level. Rationale: Avoids repeating logging, tracing, and tool error-handling callbacks in individual subagent constructors. Observability, logging, and defensive error-handling hooks automatically apply to all subagents globally. |
| **Parallel Function Calling (PFC)** | Instructed subagents (specifically `BillingExplorer`) via prompt rules to call `execute_cached_bigquery_sql` concurrently in a single turn for independent queries. Rationale: Exploits Gemini's native Parallel Function Calling capabilities to reduce turn latency by up to 60%. |
| **Tiered `gemini-helium` Model & Thinking Routing** | Run all 6 agents on `gemini-helium` (global endpoint, ~2× cheaper per token than `gemini-4-neon`) with empirically tuned per-agent thinking levels: `MINIMAL` for `FinOpsCoordinator`, `CloudAdvisor`, `KnowledgeAssistant`, and semantic cache lookup; `MEDIUM` for `BillingExplorer` and `InfrastructureAuditor`; and `HIGH` for `RootCauseAnalyst` (`ROOT_CAUSE_THINKING_LEVEL=HIGH`). Rationale: 3-way ADK evals proved `MINIMAL` matches `LOW` (`1.00`), `MEDIUM` prevents `BillingExplorer` over-exploration (`net_spend_after_credits`: 178.7k → 33.8k tokens), and `HIGH` is required for forensic precision (`RootCauseAnalyst` dipped `1.00 → 0.75` on 2 of 3 forensics scenarios at `MEDIUM`). |
| **Default Gemini Platform Inferences** | Use Gemini Platform mode (`GOOGLE_GENAI_USE_VERTEXAI=True`) with Google Cloud IAM credentials (ADC in local dev, Service Account identity in production) as the primary model inference route, avoiding raw `GEMINI_API_KEY` dependencies for enterprise security and unified billing. |
| **2-Stage Intra-Day Discovery** | Use BQ `INFORMATION_SCHEMA.JOBS_BY_PROJECT`, intra-day billing partitions, and dynamic top 7-day spend projects (`_get_recent_top_spend_projects`) to discover active top services today (`get_today_top_services_and_usage`), write them to the session blackboard (`state['today_top_services']`), and run scoped per-project Cloud Monitoring `serviceruntime` (primary API signal) + Cloud Audit Log queries (`investigate_today_service_logs`) with explicit Data Access log disclosure. Rationale: Standard GCP Billing Export has a 3 to 12+ hour ingestion delay and Data Access audit logs are disabled by default on many GCP projects. |
| **Usage-Based Spike Forensics & Accounting Hygiene** | Exclude `cost_type IN ('tax', 'adjustment')` from trends and anomaly detection, support Gross vs Net (`UNNEST(credits)`, direct-discount CUD compatible) on `/api/dashboard?costBasis=gross|net` and `get_precomputed_spend_analysis()`, drop CAI zombie sweeps from the hot initial dashboard load, apply a `+2 DAY` `export_time` upper buffer for late-arriving API/Gemini rows, and route historical spike investigations through `get_spike_forensics()` (SKU/unit/label/hourly deltas + 5-domain dispatch to arbitrary-window `investigate_service_telemetry_window()` or CAI only for `persistent_infra`). Rationale: Most cost spikes stem from APIs, Gemini, and serverless where `resource.name` is `NULL`. |
| **Gemini & Agentic AI Spend Forensics** | Add `ai_forensics.py` (`parse_ai_sku`, `analyse_ai_sku_economics`, `analyse_ai_caller_attribution`, `get_ai_spend_forensics`) and enrich `gemini_ai` spikes in `get_spike_forensics()`. Rationale: AI bills are driven by hidden multipliers (broken caching, runaway thinking/output, `>200k` cliffs, model-tier drift, `429`/`5xx` retry storms) and unlabelled "dark AI spend" rather than raw request counts. |
| **Serverless & BigQuery Fast Forensics + Unit Economics** | Add `serverless_forensics.py` (`investigate_cloud_run_forensics`, `get_cloud_run_forensics`, `get_top_bigquery_cost_jobs`, `compute_unit_economics`) using `googleapiclient.discovery` for Cloud Run Admin v2 (no new dependencies) and parallel `INFORMATION_SCHEMA.JOBS_BY_PROJECT` scans; enrich `serverless`/`bigquery` probes and attach `unit_economics` in `get_spike_forensics()`. Rationale: Serverless/warehouse spikes stem from revision configs, idle non-prod warm instances, or expensive SQL scans where `resource.name` is `NULL`, and unit-cost deltas distinguish volume growth from efficiency regressions. |
| **Blast-Radius Cost Guardrails & Fast-Burn Alerting** | Add `guardrails.py` (`audit_cost_guardrails` using isolated per-thread `googleapiclient` clients under `_DISCOVERY_BUILD_LOCK` and never exposing `keyString`), `fast_burn_monitor.py`, `scripts/fast_burn_alert.py`, and opt-in `deployment/terraform/fast_burn_job.tf` (`enable_fast_burn_alert_job = false`). Route guardrail audits exclusively to `InfrastructureAuditor`. Rationale: Capping blast radius (budgets, Cloud Run ceilings, BQ quotas, restricted API keys) and catching fast burns hourly prevents runaway bills during the 3–12+ hour billing-export lag. |
| **Conditional Cloud Assist Anomaly Diagnosis** | Trigger Gemini Cloud Assist (`investigate_issue` / `ask_cloud_assist`) conditionally ONLY when `investigate_today_service_logs` detects operational errors (`has_operational_anomaly == True`, error severities, or status code failures) or when explicit operational diagnostics are requested. Rationale: Eliminates unnecessary Cloud Assist MCP execution latency on clean, routine cost queries while preserving deep infrastructure diagnostics when anomalies occur. |
| **GA Cloud Recommender API v1 Primary Tool (`get_cloud_recommendations`)** | Query the GA Cloud Recommender API v1 directly via `recommender_tools.py` (`roles/recommender.viewer`, zero new dependencies, isolated per-thread `googleapiclient` clients under `credentials.DISCOVERY_BUILD_LOCK`) for Cloud Run, BigQuery, Cloud SQL, and Compute CUD recommendations. Rationale: The remote Gemini Cloud Assist MCP server (`geminicloudassist.googleapis.com/mcp`) is currently Private Preview / entitlement-gated and returns tool-level `HTTP 200 Forbidden` (`The caller does not have permission`) even for Project Owners on unallowlisted projects with all required APIs enabled. Routing `CloudAdvisor` to GA Recommender v1 first keeps **Active Recommendations** reliable while retaining Cloud Assist MCP as an optional enrichment/diagnostic path. |
| **Multi-Threaded Concurrency & TTL Caching** | Parallelise project IAM checks (`ProjectDiscoveryManager.get_user_accessible_projects`), org project searches (`get_projects_in_org`), dashboard metric queries (`get_actual_dashboard_metrics`), active service probes (`investigate_today_active_services`), and unscoped CAI asset history searches (`get_cai_history_for_resource`) using `ThreadPoolExecutor` and thread-safe in-memory TTL caching. Rationale: Eliminates serial gRPC and BigQuery network roundtrip latency, reducing application startup and initial dashboard load time from ~19.3s to < 2.5s (~8x speedup). |

## BigQuery Query Optimization

To maintain sub-second response times and prevent high scan costs on massive billing export datasets (which contain millions of resource-level entries), the query execution wrapper (`execute_cached_bigquery_sql`) enforces the following optimization, caching, and security strategies:

### 1. Partition Pruning (Double-Temporal Filtering)

Standard Google Cloud Billing exports are partitioned by `export_time`. The query engine dynamically extracts temporal/partition filters (`export_time`, `usage_start_time`, and `usage_end_time`) from the agent's outer query and pushes them down directly into the inner scoping subqueries:
```sql
FROM (SELECT * FROM `table` WHERE project.id IN (...) AND export_time >= ... AND usage_start_time >= ...)
```
This forces BigQuery to prune partitions at the table-scan level, dropping execution time from over a minute to less than a second.

### 2. Targeted Scoping (Project Filter Intersection)

When the agent queries a single project, the scoping subquery is narrowed to that single project instead of listing all 38 allowed projects. The tool parses explicit project filters (`project.id = '...'` or `project.id IN (...)`) from the SQL query and intersects them with the user's `allowed_projects` context, accelerating clustering index lookups.

### 3. Dynamic Table Routing

Queries targeting the massive resource-level billing table (`gcp_billing_export_resource_v1_*`) that do not query or reference any `resource.` fields (e.g. general cost spikes or aggregations by project/SKU) are automatically rewritten at runtime to query the standard billing table (`gcp_billing_export_v1_*`). This instantly shrinks the scanned data footprint by ~100x.

### 4. Defensive Temporal Guardrail

If a query is issued with no date or partition filters on `export_time` (e.g. exploratory min/max date checks), the tool automatically injects a default partition constraint:
```sql
export_time >= TIMESTAMP(DATE_SUB(CURRENT_DATE(), INTERVAL 90 DAY))
```
This prevents unconstrained queries from scanning the full historical footprint of the table.

### 5. Private In-Memory Caching & Blackboard Auto-Caching

- **Private In-Memory Caching (`_IN_MEMORY_BQ_CACHE`)**: Raw BigQuery SQL caches are kept in a private, thread-safe in-memory Python dictionary mapped by `session_id` rather than ADK `SessionState` (`tool_context.state`). Because `SessionState` is serialized and persisted to disk or network stores on every turn, keeping the heavy SQL rows in a private process-level map avoids significant database I/O, network latency, trace/telemetry log bloat, and framework deepcopy CPU spikes.
- **Blackboard Auto-Caching**: Query execution results are automatically written to standard blackboard keys in python memory (`'daily_service_costs_30d'`, `'sku_period_costs_60d'`, and `'gcs_secret_waste'`). Subagents are instructed via prompt guidelines to consult the blackboard first and **not** call `set_session_value` with database results, completely eliminating the latency of the LLM generating large JSON lists.

### 6. Deterministic Python Precomputation & Subagent Tool Stripping

To completely eliminate model reasoning token generation and multi-turn conversational loop latency during heavy telemetry investigations:
- **Python Precomputation Tools (`get_precomputed_spend_analysis`, `get_spike_forensics`, and `get_precomputed_root_cause`)**: Heavy data analysis, cost summation, SKU/unit/label deltas, hour-over-hour spike grouping, and domain-dispatched telemetry or Cloud Asset Inventory correlation are executed natively in Python. The LLM receives clean, pre-aggregated summary metrics instead of raw database rows, slashing subagent execution time to under 1.5 seconds.
- **Accounting Hygiene & Fast Dashboard Baseline**: Shared constants (`NON_USAGE_COST_TYPE_FILTER`, `NET_COST_SQL_EXPR`) exclude `tax`/`adjustment` rows and support Gross vs Net calculations consistently across `dashboard_data.py`, `tools.py`, and `forensics_tools.py`. Initial dashboard loads skip live CAI zombie sweeps (`list_zombie_resources` stays on-demand via `InfrastructureAuditor`).
- **Late-Arriving Billing Buffer**: Historical spike queries in `get_precomputed_root_cause()` and `get_spike_forensics()` apply a `+2 DAY` upper buffer on `export_time` (`INTERVAL 3 DAY`) while keeping `usage_start_time` pinned strictly to the target dates (`INTERVAL 1 DAY`) so late-arriving API/Gemini rows are not clipped.
- **Subagent Tool Stripping**: By removing raw database/CAI tools (`get_cai_history_for_resource`) from the `RootCauseAnalyst` subagent and exposing only deterministic precomputation helpers (`get_spike_forensics`, `investigate_service_telemetry_window`, `get_precomputed_root_cause`), we avoid redundant query loops and self-correcting chains. (`BillingExplorer` retains `execute_cached_bigquery_sql` for edge-case drill-downs alongside `get_precomputed_spend_analysis`.)
- **Failed Optimization (Thinking Budget Overrides)**: We attempted to override the model's reasoning/thinking budget to `0` at the request config level. However, testing confirmed that for reasoning-enabled models like `gemini-3.5-flash`, forcing `thinking_budget = 0` causes the model to return empty response blocks, which violates ADK framework output validation rules ("model output must contain either output text or tool calls, these cannot both be empty"). We reverted request-level overrides and instead relied on shifting analytical calculations from the LLM reasoning loop to native Python to resolve reasoning token overhead.

### 7. Dynamic Regional Metadata Resolution

To ensure compatibility across both European and US deployments without hardcoding region qualifiers, `get_today_top_services_and_usage` dynamically resolves `region-eu` vs `region-us` in BigQuery `INFORMATION_SCHEMA.JOBS_BY_PROJECT` queries based on `settings.google_cloud_billing_location`:
```python
location_lower = (settings.google_cloud_billing_location or "us").lower()
bq_region = "region-eu" if any(loc in location_lower for loc in ["europe", "eu", "west4"]) else "region-us"
```
This ensures that BigQuery metadata queries automatically target the correct regional catalog, avoiding `Table not found` errors in non-US environments.

## Solution Architecture

### Data Flow

1. **User Request**: User interacts with the React UI (Natural Language or Dashboard) or the Gemini CLI (Local Dev).
2. **IAP Layer**: Identity-Aware Proxy intercepts the request, verifies the Google Identity, and checks IAM permissions (`roles/iap.httpsResourceAccessor`).
3. **FastAPI BFF Layer**: Receives the authenticated request and either routes it to the remote **Gemini Enterprise Agent Runtime** (in production/staging execution) or runs it locally (in-container fallback mode for dev).
4. **Agent Runtime (or Local ADK Runner)**: Orchestrates tools based on intent:
    - **BigQuery native toolset**: Directly inspects datasets and schemas using native `BigQueryToolset` semantic tools like `list_dataset_ids` and `get_table_info`.
    - **Developer Knowledge API**: Fetching architectural best practices.
    - **Cloud Asset Inventory**: Analyzing infrastructure state across projects.
5. **Rich UI Response**: Agent returns `application/json+a2ui` payloads via Server-Sent Events (SSE).
6. **Client Rendering**: React client renders interactive components based on the A2UI spec.

### Hybrid Execution Mode (Local vs. Remote Agent Runtime)

To facilitate seamless local development and robust managed execution, the system employs a **hybrid execution architecture** controlled by the `AGENT_RUNTIME_ID` environment variable:

*   **Local Fallback Mode (`AGENT_RUNTIME_ID` is unset/empty)**:
    *   **Trigger**: Default behavior when running the local backend (`make local-backend`), starting the playground (`make playground`), or running the Docker container locally (`make run`).
    *   **Behavior**: FastAPI loads the agent logic directly from the Python codebase (`from app.agent import root_agent`). It runs the ADK engine locally in a dedicated background thread of the application process. All tools (BigQuery, CAI, etc.) are executed locally using the developer's Application Default Credentials (ADC).
*   **Remote Execution Mode (`AGENT_RUNTIME_ID` is set)**:
    *   **Trigger**: Deployed environments (Staging and Production Cloud Run services).
    *   **Behavior**: FastAPI bypasses local execution and acts as a Backend-for-Frontend (BFF) proxy. It uses the `google-genai` client SDK to connect to the remote Agent Runtime instance matching the `AGENT_RUNTIME_ID` resource name. User queries are streamed directly to the Gemini Enterprise Agent Runtime, which manages agent execution and tool invocations remotely.
*   **Automatic Agent Registry Cataloging**: When deployed in Remote Execution Mode, the agent is automatically enrolled in the Google Cloud Console **Agent Registry** catalogue (found under **Agent Platform Deployments**). This registration requires zero manual API or configuration calls; Agent Platform auto-synchronises URN mapping (e.g. `urn:agent:...`) and deployment metrics in real time, providing immediate centralised cataloguing and administrative visibility for organisational governance.

### Component Diagram

![FinSavant Component Architecture](./images/component_architecture.png)

### Docker Containerisation & Deployment Options

To support clean isolation, local testing, and separate scaling in production, the workspace is structured with **three separate Dockerfiles**:

1. **Unified Container ([Dockerfile](../Dockerfile) at root)**:
   - **Purpose**: Combines both the compiled static React frontend assets and the FastAPI BFF backend into a single image.
   - **Use Case**: Used for local container testing (`make docker-run`) where the frontend, BFF, and agent execution run together in-container.
   - **Build Mode**: Multi-stage build (Node.js stage for Vite compiler, Python stage for FastAPI).

2. **Standalone FastAPI BFF Container ([bff/Dockerfile](../bff/Dockerfile))**:
   - **Purpose**: Packages only the FastAPI application and the compiled React frontend static assets.
   - **Use Case**: Deployed to Google Cloud Run in production and staging. It routes queries to the remote Agent Runtime in Gemini Enterprise.
   - **Dependencies**: Includes `fastapi`, `uvicorn`, and `google-genai` client packages.

3. **Standalone Agent Runtime Container ([agent/Dockerfile](../agent/Dockerfile))**:
   - **Purpose**: Packages the core ADK agent code (`finops_agent`) and the `agent_runtime_app.py` bootstrapper.
   - **Use Case**: Deployed to Gemini Enterprise Agent Runtime to execute the cognitive loops and run tools.
   - **Dependencies**: Includes `google-adk`, `mcp`, and Google Cloud client libraries, with all web-serving and database dependencies (`fastapi`, `uvicorn`, `asyncpg`, etc.) completely pruned.


### Developer Configuration & Deployment "Sets"

To manage the decoupled lifecycle of the UI/BFF and the Agent, the project maintains two isolated configuration sets. It is crucial to understand which files govern each deployment:

#### 1. The Root Deployment Set (FastAPI BFF & React UI)

This set manages the web container deployed to Cloud Run, which hosts the static frontend assets and exposes the endpoints to the user client.
*   **Dependencies**: Governed by the root [pyproject.toml](../pyproject.toml) and root `uv.lock`. This includes web frameworks (`fastapi`, `uvicorn`), database drivers (`asyncpg`), and the client SDK (`google-genai`) to communicate with the remote agent.
*   **Build Target**: Governed by [bff/Dockerfile](../bff/Dockerfile) for Cloud Run deployment. This is a multi-stage Docker build that compiles the React application using Node.js/Vite and mounts the static dist output directly inside the FastAPI Python runtime.
    - *Note on Cloud Build:* Because the build context must remain the repository root (`.`) to copy sibling packages like `finops_agent`, but the target Dockerfile is nested at `bff/Dockerfile`, we use a custom Cloud Build configuration file ([cloudbuild-bff.yaml](../deployment/cloudbuild-bff.yaml)) to run the build. The default `gcloud builds submit --tag` shortcut is limited to building a file named `Dockerfile` at the root of the upload directory and does not support specifying custom Dockerfile paths.
    - The root [Dockerfile](../Dockerfile) remains in place for building local unified containers.
*   **Configuration**: Initialised locally via `.env` and secured in the repository using the `.env.enc` git-crypt file.
*   **Deploy Command**: Triggers building the standalone BFF+UI image using `deployment/cloudbuild-bff.yaml` and pushing it to Artifact Registry via Cloud Build, then deploying to Cloud Run:
    ```bash
    make deploy-cloud-run
    ```

#### 2. The Agent Deployment Set (ADK Agent & Agent Runtime)

This set manages the Agent container deployed to Gemini Enterprise Agent Runtime, which executes the cognitive loops and calls tools.
*   **Dependencies**: Governed by [agent/pyproject.toml](../agent/pyproject.toml) and `agent/uv.lock`. This contains only the execution dependencies (`google-adk`, `mcp`, `google-cloud-logging`, `gcsfs`, `google-cloud-aiplatform`).
*   **Build Target**: Governed by [agent/Dockerfile](../agent/Dockerfile). This builds the python serving container wrapping the ADK agent logic, exposing port `8080` with the `google.adk.cli` API server as its CMD.
*   **Configuration**: Initialised locally via `agent/.env` and secured in the repository using the `agent/.env.enc` git-crypt file. The deployment metadata is also tracked in [agent/agents-cli-manifest.yaml](../agent/agents-cli-manifest.yaml).
*   **Deploy Command**: Executes `agents-cli deploy` inside the `agent/` folder to build and deploy the container image directly to Gemini Enterprise Agent Runtime:
    ```bash
    make deploy-agent-runtime
    ```

#### 3. Automatic Requirements Compilation (`requirements.txt`)

In the `agent/finops_agent/` directory, there is a [requirements.txt](../agent/finops_agent/requirements.txt) file. 
*   **Purpose**: Agent Platform requires a standard `requirements.txt` file inside the agent source directory during Agent registration/serialisation to map package dependencies.
*   **Maintenance**: **Developers must not edit this file manually.** Instead, define all dependencies inside `agent/pyproject.toml` and run the compilation target to generate it automatically:
    ```bash
    make export-requirements
    ```
    This compiles the frozen dependencies from `agent/pyproject.toml` directly into `agent/finops_agent/requirements.txt`.


### Project Relationships & Cross-Project Interactions

The FinSavant system relies on a multi-project GCP architecture to isolate operational environments, billing assets, and build pipelines. The relationships and interactions between these components are summarised below:

| Project | Role | Key Resources | Cross-Project IAM / Interactions |
| :--- | :--- | :--- | :--- |
| **Central Billing Project** (`finops-admin-473520`) | Financial data source of truth | BigQuery Billing Export dataset (`all_billing_data`) | Grants `roles/bigquery.dataViewer` and `roles/bigquery.jobUser` to both Staging and Prod application service accounts. |
| **Prod / CI/CD Project** (`finops-admin-prd`) | Control plane & Production host | WIF pool, Artifact Registry repo, Prod Cloud Run service, Prod SA | Serves container images to both Prod and Staging Cloud Run; Prod SA holds `roles/billing.viewer` on the Billing Account. |
| **Dev / Staging Project** (`finops-admin-dev`) | Staging host & local assets | Staging Cloud Run service, Staging SA, local CAI assets | Pulls images from Prod Artifact Registry; Staging SA holds `roles/billing.viewer` on the Billing Account. |

#### 1. Project Ownership and Identity

- **Central Billing Project (`finops-admin-473520`)**: Hosts the primary BigQuery billing export dataset (`all_billing_data`). No application services are deployed here; it serves strictly as the financial data source of truth.
- **Prod / CICD Project (`finops-admin-prd`)**: Hosts the CI/CD pipeline assets (GitHub Workload Identity Pool/Providers, central Artifact Registry repository) and the **Production** deployment of the Cloud Run app and its production-specific application Service Account.
- **Dev / Staging Project (`finops-admin-dev`)**: Hosts the **Staging** deployment of the Cloud Run application, its staging-specific application Service Account, and any local assets or staging databases.

#### 2. Cross-Project Interactions

- **Artifact Registry Sharing**: The Artifact Registry repository is centralized in the Prod/CICD project. Both the Staging Cloud Run service (in `finops-admin-dev`) and the Production Cloud Run service (in `finops-admin-prd`) pull their container images from this registry. To support this cross-project interaction, Terraform grants `roles/artifactregistry.reader` to the serverless robot service agents of both projects on the central registry repository.
- **Cross-Project BigQuery Cost Analysis**: Neither staging nor production copies billing data into their own projects. Instead, both the staging Service Account (`smart-gcp-finops-app@finops-admin-dev...`) and the production Service Account (`smart-gcp-finops-app@finops-admin-prd...`) are granted `roles/bigquery.dataViewer` and `roles/bigquery.jobUser` on the Central Billing Project. The ADK agent uses the native `BigQueryToolset` with Application Default Credentials (ADC) to interact with BigQuery directly, with query execution quota routed through the quota project by passing the central billing project in the client credentials, so query processing quotas and costs are billed to the central project.
- **Billing Account Discovery**: The Service Accounts are granted `roles/billing.viewer` at the **GCP Billing Account** level to dynamically discover which projects are currently linked to the billing footprint.
- **Cloud Asset Inventory Inspection**: The Service Accounts are granted `roles/cloudasset.viewer` at the Organization level (for all org projects) and `roles/cloudasset.viewer` + `roles/browser` on standalone/orgless projects listed in `orgless_monitored_project_ids` (`roles/browser` is required so `projects.list(filter="lifecycleState:ACTIVE")` does not prune orgless projects back out).
- **Cloud Assist, Recommender, Monitoring & Logging Access**: The Service Accounts are granted `roles/recommender.viewer`, `roles/cloudaicompanion.user`, `roles/geminicloudassist.user`, `roles/monitoring.viewer`, and `roles/logging.viewer` at the Organization level and on each monitored orgless project (plus `roles/geminicloudassist.user` on the deploy projects; it already includes `mcp.tools.call`) for live GA Cloud Recommender v1 insights, Cloud Monitoring `serviceruntime`/Cloud Run probes, and Cloud Audit Log forensics. *(In multi-team enterprise environments, narrow Org-level `roles/logging.viewer` to Prod or scoped Log Views.)* See the canonical [IAM Permissions Matrix](../deployment/README.md#finops-permissions--roles).

#### 3. API Rate Limiting & Denial of Wallet (DoW) Protection

To prevent financial spikes (accumulating large BigQuery scan costs or excessive Gemini API usage) and protect the system from quota exhaustion, the FastAPI BFF enforces user-level rate limiting using the `slowapi` library.
* **Authentication Keying:** Limits are keyed by the authenticated user's email address extracted from the IAP headers (`X-Goog-Authenticated-User-Email`), falling back to local credentials strictly in local dev mode (when neither `K_SERVICE` nor `AGENT_RUNTIME_ID` is set; remote mode returns HTTP `401`). Local `cli-user`/`test_user` remapping in `project_discovery.py` is similarly restricted to local dev mode.
* **Endpoint Quotas:**
  * **Dashboard Endpoint (`/api/dashboard`):** Limited to **10 requests per minute** and **100 per day**.
  * **Chat Stream Endpoint (`/api/chat/stream`):** Limited to **5 requests per minute** and **100 per day** to protect the backend background thread pool from execution starvation.
* **Single-Instance Accuracy:** Because our Cloud Run setup is configured to run a maximum of 1 instance to control costs, a local in-memory token-bucket storage backend is fully accurate and requires no external Redis / Memorystore setup.


## Multi-Agent Collaborative Architecture

To scale our cognitive processing and prevent instruction bloat, we have evaluated splitting the monolithic agent into a coordinated multi-agent system. Below is the architecture options, design decisions, and rationale for this change.

### Orchestration Evaluation

1. **Coordinator and Dispatcher**:
   * *Structure*: A central coordinator (`FinOpsCoordinator`) handles conversation flow and routes user queries to specialized leaf subagents.
   * *Pros*: High scope isolation, clean context window per subagent, native task delegation/clarification using ADK `task` mode with automatic return to parent via `finish_task`.
   * *Cons*: Minor routing latency on the first turn.
2. **Parallel Fan-Out and Gather**:
   * *Structure*: Runs multiple subagents concurrently (`ParallelAgent`) and combines their outputs via a subsequent synthesizer (`SequentialAgent`).
   * *Pros*: Low latency when running multiple independent tools/network fetches.
   * *Cons*: Subagents must run in `single_turn` mode; no user interaction or clarifications allowed.
3. **Hierarchical Task Decomposition**:
   * *Structure*: A deep, multi-level tree of agents recursively decomposing sub-tasks.
   * *Pros*: Solves deep, complex planning problems.
   * *Cons*: Excessive latency, token cost, and trace stacks; overkill for our flat domains.

### Selected Design & Rationale

We selected the **Coordinator and Dispatcher** pattern as the core layout, with a custom sequential-parallel fallback for complex root cause analysis (RCA). This isolates specialized tools (such as SQL query generation vs. Gemini Cloud Assist recommendations) to prevent model confusion and slashes input token count on every conversational turn.

#### Schematic Architecture Diagram

![FinSavant Multi-Agent Collaborative Architecture](./images/illustrated_agent_architecture.png)

* **`FinOpsCoordinator` (Root)**: Acts as the conversation router, utilising `gemini-helium` (`MINIMAL`) for low routing and delegation latency with `use_interactions_api=True`. Exposes no direct tools but routes prompts via auto-generated delegation tools.
* **`BillingExplorer` (Mode: `task`)**: Specialised in spend queries and live Cloud Billing Budgets evaluation (`get_budget_status_and_alerts`, matching `service.id` and `creditTypesTreatment` including `INCLUDE_SPECIFIED_CREDITS`), running on `gemini-helium` (`MEDIUM`) to query SQL safely, calculate costs, and output exact A2UI cost explorer/dashboard payloads.
* **`InfrastructureAuditor` (Mode: `task`)**: Specialised in scanning unattached disks or idle IPs, guardrail blast-radius sweeps, and retrieving live CAI asset metadata, running on `gemini-helium` (`MEDIUM`).
* **`CloudAdvisor` (Mode: `task`)**: Specialised in live resource optimisation, running on `gemini-helium` (`MINIMAL`) to query the GA Cloud Recommender API v1 (`get_cloud_recommendations`) first, with Gemini Cloud Assist MCP (`optimize_costs`, `investigate_issue`, `ask_cloud_assist`) retained for optional enrichment and operational anomaly diagnosis.
* **`KnowledgeAssistant` (Mode: `single_turn`)**: Handles conceptual reference Q&A with the Developer Knowledge MCP, running on `gemini-helium` (`MINIMAL`, `use_interactions_api=True`) for fast document summarisation (RAG) and low latency.
* **`RootCauseAnalyst` (Mode: `task`)**: Investigates billing spikes and intra-day cost drivers on `gemini-helium` (`HIGH`, `ROOT_CAUSE_THINKING_LEVEL`) via `get_spike_forensics` (SKU/unit/label/hourly deltas + 5-domain dispatch to Monitoring/Audit Logs or CAI for `persistent_infra`) and `investigate_service_telemetry_window`.

#### Agent Model, Thinking & Billing Config Matrix

| Agent / Component | ADK Mode | Model Env / Default | Thinking Env / Default | Interactions API | Inference Endpoint & Billing Project |
| :--- | :---: | :--- | :--- | :---: | :--- |
| **`FinOpsCoordinator`** (`root_agent`) | `root` | `FAST_MODEL` (`gemini-helium`) | `ROOT_AGENT_THINKING_LEVEL` (`MINIMAL`) | `True` | Gemini Platform `global` → `GOOGLE_CLOUD_PROJECT` |
| **`BillingExplorer`** (`billing_explorer`) | `task` | `MODEL` (`gemini-helium`) | `MODEL_THINKING_LEVEL` (`MEDIUM`) | `False`\* | Gemini Platform `global` → `GOOGLE_CLOUD_PROJECT` |
| **`InfrastructureAuditor`** (`infrastructure_auditor`) | `task` | `MODEL` (`gemini-helium`) | `MODEL_THINKING_LEVEL` (`MEDIUM`) | `False`\* | Gemini Platform `global` → `GOOGLE_CLOUD_PROJECT` |
| **`RootCauseAnalyst`** (`root_cause_analyst`) | `task` | `MODEL` (`gemini-helium`) | `ROOT_CAUSE_THINKING_LEVEL` (`HIGH`) | `False`\* | Gemini Platform `global` → `GOOGLE_CLOUD_PROJECT` |
| **`CloudAdvisor`** (`cloud_advisor`) | `task` | `FAST_MODEL` (`gemini-helium`) | `FAST_MODEL_THINKING_LEVEL` (`MINIMAL`) | `False`\* | Gemini Platform `global` → `GOOGLE_CLOUD_PROJECT` |
| **`KnowledgeAssistant`** (`knowledge_assistant`) | `single_turn` | `FAST_MODEL` (`gemini-helium`) | `FAST_MODEL_THINKING_LEVEL` (`MINIMAL`) | `True` | Gemini Platform `global` → `GOOGLE_CLOUD_PROJECT` |
| **Semantic Cache Matcher** (`callbacks.py`) | stateless | `FAST_MODEL` (`gemini-helium`) | `FAST_MODEL_THINKING_LEVEL` (`MINIMAL`) | `True` (`store=False`) | Gemini Platform `global` → `GOOGLE_CLOUD_PROJECT` |
| **ADK Eval Judge** (`eval_config.json`) | eval only | `judgeModel` (`gemini-helium`) | *(default)* | N/A | Gemini Platform `global` → dev/eval project ADC |

*\*Temporarily `use_interactions_api=False` on `mode="task"` subagents pending upstream fix for `google/adk-python#8644`. When `GOOGLE_GENAI_USE_VERTEXAI=False` (optional local dev), LLM inference routes to Google AI Studio via `GEMINI_API_KEY`, while BigQuery/CAI/Budgets still authenticate via Google Cloud ADC and bill to `GOOGLE_CLOUD_BILLING_PROJECT` / `GOOGLE_CLOUD_PROJECT`.*


### State Sharing and Resiliency Guidelines

Since users can invoke subagents directly (or via UI action chips) without a strict sequential order (e.g. clicking "Align with best practices" immediately upon opening a clean chat session), the system enforces two state-resiliency rules:

1. **Bootstrap Project Discovery**:
   The root `FinOpsCoordinator` executes `before_agent_discover_projects` during the initial connection handshake. This populates `session.state.allowed_projects` immediately on turn 1, establishing the tenant boundaries.
2. **Lazy Context Hydration**:
   If a subagent (such as `KnowledgeAssistant` or `CloudAdvisor`) is invoked but finds cost spikes or active service lists are missing from `session.state`, it must not fail or return generic suggestions. Instead, it lazily triggers a fast, cached lookup query to BigQuery to resolve the top cost-driving services for the allowed projects, populating the session state on-the-fly.
3. **Global Plugin Observability and Error Interception**:
   We register custom plugins subclassing `BasePlugin` globally on the ADK `App` runner container. Observability (OpenTelemetry logging/tracing) and defensive error handling (such as `DefensiveToolErrorPlugin`, returning dict payloads including `{"anomalies": []}` for `detect_anomalies`) are handled globally. `before_tool_check_limit` degrades gracefully by recording `last_tool_error` and returning an error dict instead of raising outside ADK's `on_tool_error_callback`, and both `before_agent_clean_history` (Case 3) and `before_model_bypass` (Scenarios A & B) collect all subagent responses so multi-subagent `json+a2ui` payloads are preserved verbatim.

### Proposed Multi-Agent Orchestration Flows

To design the decoupled execution paths, the table below maps each standard use case and UI chip action directly to the subagents invoked, tracing how session state is shared and how the final A2UI layout is generated:

| User Intent / UI Action | Entrypoint (Root) | Subagent Invoked (Mode) | Data/State Updates | Final Output / UI Component |
| :--- | :--- | :--- | :--- | :--- |
| **Initial Dashboard Load / MTD Summary**<br>*(e.g. "Show MTD spend")* | `FinOpsCoordinator` | `BillingExplorer` (`task`) | Invokes `get_precomputed_spend_analysis` to aggregate MTD costs, PoP trends, spikes, and zombie waste. Writes descriptions, total costs, and metrics into `session.state`. | Renders `dashboard` A2UI payload with spend curves and MTD KPI indicators. |
| **Zombie Asset Sweep**<br>*(e.g. "Scan for unused resources")* | `FinOpsCoordinator` | `InfrastructureAuditor` (`task`) | Scans CAI and populates `session.state` with details of unattached disks and idle IP configurations. | Renders `recommendations` A2UI payload showing individual zombie resources. |
| **GCP Best Practices Chip**<br>*(e.g. "Align with best practices")* | `FinOpsCoordinator` | Combination: `KnowledgeAssistant` (`single_turn`) + `CloudAdvisor` (`task`) | Reads active services, cost spikes, and project scopes from `session.state`. Queries Cloud Assist for live recommendations and Developer Knowledge to ground the advice. | Renders rightsizing/configuration suggestions grounded in official GCP best practices. |
| **Get Optimization Advice Chip**<br>*(e.g. "Optimize active resources")* | `FinOpsCoordinator` | `CloudAdvisor` (`task`) | Reads the user's active cloud project from state to scope Gemini Cloud Assist API queries. | Renders architectural/rightsizing suggestions for active infrastructure. |
| **Investigate Cost Spike**<br>*(e.g. "Why did costs spike yesterday?")* | `FinOpsCoordinator` | `RootCauseAnalyst` (`task`) | Invokes `get_spike_forensics` to compute SKU/unit/label/hourly deltas, classify the top domain, and dispatch historical Monitoring/Audit Log probes (`investigate_service_telemetry_window`) or CAI config history (for `persistent_infra`). | Renders spike domain, peak hour (UTC), SKU movers, matched telemetry findings, and Data Access log disclosures. |
| **Intra-Day Real-Time Cost Query**<br>*(e.g. "What drove costs today?")* | `FinOpsCoordinator` | `RootCauseAnalyst` (`task`) or `BillingExplorer` (`task`) | Invokes `get_today_top_services_and_usage` (targeting dynamic top 7-day spend projects), populates `state['today_top_services']`, and calls `investigate_today_service_logs` (Monitoring `serviceruntime` primary signal + per-project Audit Logs). If operational errors are detected, sets `state['today_operational_anomaly'] = True`. | Renders intra-day SQL/metric figures, Monitoring API counts, Audit Log caller findings, Data Access disclosures, and optional Gemini Cloud Assist diagnostic suggestions. |

---

### Agent Evaluation Trajectories & Expected Tool Paths

To support automated agent evaluation (ADK Evaluation Flywheel & Trajectory Analysis), the system defines strict expected trajectories, tool execution chains, input parameters, and output contracts for each core user intent domain:

#### Trajectory 1: Month-to-Date Spend & Trend Analysis

- **User Prompts**: `"Show MTD spend"`, `"What is my cost forecast?"`, `"Summarise 30-day spend"`.
- **Target Subagent**: `BillingExplorer` (`mode="task"`, Model: `gemini-helium`, Thinking: `MEDIUM`).
- **Expected Tool Trajectory**:
  1. `get_precomputed_spend_analysis(days=30)`
  2. `finish_task(result=...)`
- **Data & Output Contract**:
  - `days`: Default 30 (or user specified: 7, 14, 60, 90).
  - Output MUST contain a concise Markdown summary (<250 words) AND two structured ```json+a2ui ... ``` code blocks (`explorer` dashboard block and `dashboard` overview block).

#### Trajectory 2: Real-Time Intra-Day Cost Investigation

- **User Prompts**: `"What drove costs today?"`, `"Why is my bill high today?"`, `"Who is running queries right now?"`.
- **Target Subagent**: `RootCauseAnalyst` (`mode="task"`, Model: `gemini-helium`, Thinking: `HIGH`) or `BillingExplorer`.
- **Expected Tool Trajectory**:
  1. `get_today_top_services_and_usage()` ➔ Populates `state['today_top_services']`.
  2. `investigate_today_service_logs(target_services=[...])` ➔ Uses `state['today_top_services']` or explicit service names to query Cloud Audit Logs.
  3. *(Conditional)* If `has_operational_anomaly == True`, suggests or delegates to `CloudAdvisor` (`investigate_issue`).
  4. `finish_task(result=...)`
- **Data & Output Contract**:
  - Returns intra-day query metrics (bytes billed, estimated cost USD) combined with Cloud Audit Log caller identities (`principalEmail`) and API method counts. Explicitly includes GCP billing export ingestion latency disclaimer.

#### Trajectory 3: Historical Cost Spike Root Cause Analysis

- **User Prompts**: `"Why did costs spike on July 18th?"`, `"Investigate cost surge on 2026-07-18"`.
- **Target Subagent**: `RootCauseAnalyst` (`mode="task"`, Model: `gemini-helium`, Thinking: `HIGH`).
- **Expected Tool Trajectory**:
  1. `get_spike_forensics(date_str="YYYY-MM-DD", project_id=..., service=...)` (AT MOST ONCE).
  2. *(Optional drill-down)* `investigate_service_telemetry_window(target_services=[...], start_time=..., end_time=..., target_projects=[...])`.
  3. `finish_task(result=...)`
- **Data & Output Contract**:
  - Computes day-over-day SKU/usage-unit/billing-label deltas and hour-over-hour spikes (`+2 DAY` `export_time` buffer, excluding `tax`/`adjustment`).
  - Reports primary domain (`gemini_ai`, `serverless`, `bigquery`, `external_apis`, or `persistent_infra`), peak spike hour (UTC), matched peak-hour Cloud Monitoring/Audit Log findings (or CAI config history only for `persistent_infra`), and Data Access log disclosures where applicable.

#### Trajectory 3b: Gemini & Agentic AI Spend Forensics

- **User Prompts**: `"Break down my Gemini and Vertex AI spend by token type, cache hit ratio, dark AI spend, and API callers"`.
- **Target Subagent**: `RootCauseAnalyst` (`mode="task"`, Model: `gemini-helium`, Thinking: `HIGH`).
- **Expected Tool Trajectory**:
  1. `get_ai_spend_forensics(days=7, date_str=..., project_id=..., cost_basis=...)` (AT MOST ONCE).
  2. `finish_task(result=...)`
- **Data & Output Contract**:
  - Reports Input/Cached/Output/Thinking/Grounding/Media breakdown, cache hit ratio, output/thinking ratio, `>200k` long-context exposure, model-tier drift, unlabelled dark AI spend (`labels` + `system_labels`), credential/API-key & principal attribution, `429`/`5xx` retry-storm flags, and Data Access disclosures where applicable.

#### Trajectory 3c: Serverless (Cloud Run) & BigQuery Job Forensics

- **User Prompts**: `"Investigate my Cloud Run revision costs and non-prod min-instances, and show the top most expensive BigQuery queries over the last 24 hours."`.
- **Target Subagent**: `RootCauseAnalyst` (`mode="task"`, Model: `gemini-helium`, Thinking: `HIGH`).
- **Expected Tool Trajectory**:
  1. `get_cloud_run_forensics(days=7, date_str=..., project_id=..., service_name=...)`
  2. `get_top_bigquery_cost_jobs(hours=24, project_id=..., location=..., limit=10)`
  3. `finish_task(result=...)`
- **Data & Output Contract**:
  - Cloud Run: billable instance seconds, request/5xx counts and CPU/memory utilisation per revision, recent revision deployments (`ReplaceService`/`CreateService`/`UpdateService` + deployer `principal`), and non-prod `min-instances > 0` / always-allocated CPU flags (plus permission notes where unavailable).
  - BigQuery: top jobs by `total_bytes_billed` with `user_email`, `job_id`, `referenced_tables`, `labels`, truncated SQL snippet, `$6.25/TiB` on-demand estimate disclosure, and per-project error notes.

#### Trajectory 4: Zombie Resource Audit

- **User Prompts**: `"Scan for unused resources"`, `"Audit zombie disks and idle IPs"`.
- **Target Subagent**: `InfrastructureAuditor` (`mode="task"`, Model: `gemini-helium`, Thinking: `MEDIUM`).
- **Expected Tool Trajectory**:
  1. `list_zombie_resources()`
  2. `get_cai_metadata_for_resources(...)`
  3. `finish_task(result=...)`
- **Data & Output Contract**:
  - Populates `state['zombie_resources']`. Output MUST contain Markdown audit report and structured ```json+a2ui ... ``` code block (`recommendations`).

#### Trajectory 4b: Blast-Radius Cost Guardrail Audit

- **User Prompts**: `"Audit my cost guardrails across budgets, Cloud Run max-instances, BigQuery quotas, and unrestricted API keys"`.
- **Target Subagent**: `InfrastructureAuditor` (`mode="task"`, Model: `gemini-helium`, Thinking: `MEDIUM`).
- **Expected Tool Trajectory**:
  1. `audit_cost_guardrails(project_id=..., limit_projects=5)` (AT MOST ONCE; no zombie sweep unless also requested).
  2. `finish_task(result=...)`
- **Data & Output Contract**:
  - Returns severity-ordered findings (`HIGH` → `MEDIUM` → `LOW`) across Cloud Billing Budgets, Cloud Run ceilings/timeouts/non-prod warm instances, BigQuery daily query quotas/large scans, and unrestricted API keys (never exposing `keyString`), plus transparent `403`/disabled-API `audit_notes`.

#### Trajectory 5: Active Resource Optimization

- **User Prompts**: `"Optimize active resources"`, `"How can I reduce Cloud Run / Vertex AI costs?"`.
- **Target Subagent**: `CloudAdvisor` (`mode="task"`, Model: `gemini-helium`, Thinking: `MINIMAL`).
- **Expected Tool Trajectory**:
  1. `get_cloud_recommendations(project_ids=[...], locations=[...])` (GA Cloud Recommender API v1, primary)
  2. *(Optional)* `optimize_costs` / `investigate_issue` (Gemini Cloud Assist MCP — Private Preview / entitlement-gated)
  3. `finish_task(result=...)`
- **Data & Output Contract**:
  - Must inspect discovered active services/projects from context to provide tailored optimization advice rather than generic unconfigured boilerplate.

#### Trajectory 6: Architectural Guidelines & Best Practices Q&A

- **User Prompts**: `"Align with GCP best practices"`, `"What is the best practice for Cloud Storage tiering?"`.
- **Target Subagent**: `KnowledgeAssistant` (`mode="single_turn"`, Model: `gemini-helium`, Thinking: `MINIMAL`).
- **Expected Tool Trajectory**:
  1. `gde_mcp_answer_query(query=...)` or `gde_mcp_search_documents(...)`
  2. Direct single-turn Markdown answer with official GCP documentation citations.

---

## Agent Implementation Details

### BigQuery Native Toolset Integration

The agent logic in `agent/finops_agent/agent.py` uses the native ADK `BigQueryToolset` to query and inspect BigQuery dataset metadata. This native toolset simplifies agent deployment by removing the dependency on remote MCP protocols while preserving performance.

**Configuration Key Points**:
- **Authentication**: Configured via `BigQueryCredentialsConfig` using standard Application Default Credentials (ADC), which allows seamless authentication locally and on Cloud Run.
- **Tool Filtering**: Instantiated with a custom `bq_tool_filter` function that excludes raw query execution tools (`execute_sql` and `ask_data_insights`). This guarantees that the agent executes all SQL queries through the optimized, cached `execute_cached_bigquery_sql` tool.
- **System Context**: The agent's system prompt is dynamically generated to include the target billing project and dataset IDs, ensuring it always targets the correct source of truth.

```python
# agent/finops_agent/agent.py snippet
# Configure native BigQuery Toolset using Application Default Credentials (ADC)

import google.auth
from google.adk.integrations.bigquery import BigQueryToolset, BigQueryCredentialsConfig

credentials, _ = google.auth.default()
credentials_config = BigQueryCredentialsConfig(credentials=credentials)

def bq_tool_filter(tool, ctx=None) -> bool:
    """Excludes SQL execution and query tools from the exposed tool list to prevent bypass of execute_cached_bigquery_sql."""
    name = tool.name.lower()
    return "execute" not in name and "query" not in name

bigquery_toolset = BigQueryToolset(
    credentials_config=credentials_config,
    tool_filter=bq_tool_filter,
)
```

### MCP Server Use-Case Alignment & Routing Decision Tree

To deliver a high-performance FinOps analyst while keeping interaction latency to a minimum, FinSavant enforces a strict separation of concerns across its Model Context Protocol (MCP) servers and native tools. Rather than chaining multiple remote queries in a single turn, the system classifies the user's intent and routes it directly to a single, specialised toolset.

#### 1. Use-Case to MCP / Tool Alignment

The table below outlines how operational and financial use cases map to our integration endpoints:

| Use Case Category | Target Server / Tool | Key Capabilities | Why This Option? |
|:---|:---|:---|:---|
| **Financial Aggregation & Cost Trends** | **Precomputation helper**<br>`get_precomputed_spend_analysis` | • Month-to-Date (MTD) totals<br>• Project & service cost drivers<br>• Daily trend forecasting | Orchestrates BQ billing export queries and aggregates metrics in Python. Bypasses model-side math latency. |
| **Active Resource Optimisation** | **GA Cloud Recommender API v1 + Cloud Assist MCP**<br>`get_cloud_recommendations`, `optimize_costs`, `investigate_issue` | • Live Cloud Run, BigQuery, Cloud SQL & Compute CUD recommendations<br>• Active operational issue & alert diagnostics | Uses GA Cloud Recommender v1 (`roles/recommender.viewer`) as primary so recommendations work reliably without depending on the Private Preview / entitlement-gated Cloud Assist MCP (`geminicloudassist.googleapis.com/mcp`), falling back gracefully with role guidance on `403`. |
| **Operational State Auditing & RCA** | **Forensics & Zombie Helpers**<br>`get_spike_forensics`<br>`investigate_service_telemetry_window`<br>`get_precomputed_root_cause`<br>`list_zombie_resources` | • SKU/unit/label/hourly spike deltas (`+2 DAY` `export_time` buffer)<br>• Arbitrary-window Cloud Monitoring `serviceruntime` + Audit Logs<br>• On-demand scanning for unattached disks / idle IPs<br>• CAI configuration history strictly for `persistent_infra` | Classifies each spike domain in Python and matches it to the right telemetry probe rather than defaulting API/Gemini/serverless spikes to CAI. |
| **Best-Practice Reference Q&A** | **Developer Knowledge MCP**<br>`answer_query`<br>`search_documents` | • Autoclass vs Standard storage lookups<br>• Conceptual billing terms<br>• GCP architecture guidelines | Connects directly to Google's official product documentation and best-practices repository. |

#### 2. Latency-Aware Agent Routing Flow

To prevent execution overlap (e.g. running slow asset scans when asking for a simple database query or Cloud Run rightsizing), the system prompt in [agent.py](../agent/finops_agent/agent.py) injects a strict classification tree.

The agent evaluates the incoming prompt and routes it into one of four mutually exclusive execution lanes, actively blocking/banning the tools belonging to other routes:

![Model Context Protocol (MCP) Routing Decision Tree](./images/mcp_routing_architecture.png)

* **Route 1: Spend & Historical Trends**: Restricts execution strictly to `get_precomputed_spend_analysis`. Calls to CAI, Developer Knowledge, and Cloud Assist are explicitly banned.
* **Route 2: Active Infrastructure Optimisation & Recommendations**: Invokes `get_cloud_recommendations` (GA Cloud Recommender API v1) first, optionally supplementing with Gemini Cloud Assist MCP (`optimize_costs` / `investigate_issue`). Calls to BigQuery, local CAI/zombie tools, and Developer Knowledge are banned.
* **Route 3: Structured Asset Auditing, Spike Forensics & Drift**: Restricts execution to `get_spike_forensics`, `investigate_service_telemetry_window`, `get_precomputed_root_cause`, and `list_zombie_resources`. Calls to Developer Knowledge and Cloud Assist are banned.
* **Route 4: Conceptual Reference Q&A**: Queries only the Developer Knowledge base. All database and operational asset tools are banned.

## Key User Journeys

### 1. Cost Anomaly Investigation

- **User**: "Why did my GCP costs spike yesterday?"
- **Agent**: Runs `get_spike_forensics(date_str="YYYY-MM-DD")` to isolate day-over-day SKU/unit/label movers and peak hour (UTC), then dispatches historical Cloud Monitoring `serviceruntime` + Cloud Audit Logs for usage-based spend (or CAI config history only for `persistent_infra`).
- **Output**: Domain classification, peak hour delta, top SKU movers, matched telemetry findings, and Data Access log disclosures where applicable.

### 2. Architectural Best Practice Alignment

- **User**: "How can I optimize my current Cloud Storage spend?"
- **Agent**: Scans storage buckets, compares usage with Developer Knowledge API guidelines (e.g., Autoclass vs. Standard), and provides a specific optimization plan.
- **Output**: A recommendation list with a "Apply Changes" button for approved items.

## Implementation Notes

- **Language**: Python 3.13+ (Backend), TypeScript (Frontend).
- **Package Management**: `uv` for backend, `npm`/`pnpm` for frontend.
- **Observability & Tracing**:
  - **Standard ADK Telemetry**: Programmatically configured via OpenTelemetry using `google.adk.telemetry` wrappers. Spans trace the full agent execution flow (spawning LLM calls and tool execution hierarchies).
  - **Custom Dockerfile Flag (`--otel_to_cloud`)**: `google.adk.cli api_server` defaults `otel_to_cloud=False` and ignores `OTEL_TO_CLOUD=true` / `GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY=true` at runtime (those env vars are only inspected by `adk deploy` when generating a Dockerfile). Because [agent/Dockerfile](../agent/Dockerfile) invokes `api_server` directly — bypassing `AgentRuntimeApp.set_up()` — it **must** pass `--otel_to_cloud` explicitly so Cloud Trace spans flow into Agent Runtime's trace-based Dashboard charts (`Token usage by input/output`, model call/latency/error charts). Note that ADK's `_setup_gcp_telemetry()` currently keeps `enable_cloud_metrics=False` until upstream shutdown errors are resolved.
  - **Local Agent Tracing**: When running `adk web` / `adk api_server` locally, pass `--otel_to_cloud` alongside standard Google Application Default Credentials to route local execution traces directly to Google Cloud Trace.
  - **Agent Runtime Integration**: Alongside GCS/BigQuery structured logs and platform infrastructure metrics (`cpu`/`memory` allocation), trace trajectories populate Agent Platform observability dashboards once `--otel_to_cloud` is enabled.


## A2UI Rationale & Gemini Enterprise Portability

### Rationale for A2UI Protocol

The **Agent-to-UI (A2UI)** protocol decouples the backend agent's cognitive loops from the specific frontend rendering framework. Rather than returning hardcoded HTML, CSS, or framework-specific elements, the agent generates structured JSON payloads conforming to a standardized MIME type (`application/json+a2ui`). 

This architecture guarantees that the backend is fully **frontend-agnostic**:
* **Platform Portability**: The same agent backend can power a React/Vite web application, a native iOS/Android mobile dashboard, or an administrative command-line interface. Each client simply implements an interpreter to map standard JSON elements (e.g. `type: "table"`, `type: "chart"`) to native rendering widgets.
* **Independent Evolution**: The design system or front-end layout can be completely overhauled without changing a single line of Python agent code or altering tool logic.

### Fallback & Execution Mode Visual Indicator

To ensure full operational visibility for developers and operators, the React UI includes a visual execution indicator badge located in the main header of the chat panel. 
* **State Check**: On initialisation, the React client queries the thin BFF status endpoint (`GET /api/status`).

---

## Future Phase: Gemini Enterprise Portability

Surfacing this backend through text-centric enterprise interfaces like **Gemini Enterprise (GE)** or standard chat channels introduces a markdown limitation: standard Markdown natively renders tables and code blocks, but does not support interactive HTML5 Canvas or SVG charts.

To bring rich cost trends and cost curves to Gemini Enterprise without building custom frontend web components, we will implement **Dynamic Server-Side Chart Rendering (Solution 1)** in a future phase:

### Dynamic PNG Charting Architecture

* **Request Flow**: Gemini Enterprise sends a request to the FastAPI BFF Gateway, which detects the text-only client channel.
* **Server-Side Render**: On intercepting an A2UI chart payload, the BFF renders a static PNG via `matplotlib` / `Plotly`, stores it under `/static` or an IAP-exempt GCS bucket/CDN, and returns standard Markdown with an inline image link.

1. **Client-Channel Identification**: During API request routing, FastAPI will inspect request headers (e.g., `X-Client-Type`) or user session metadata to identify if the request originates from a text-only channel (like GE).
2. **Channel-Based Format Negotiation**:
   * **React Client**: The agent continues to stream rich A2UI JSON payloads to render the interactive Stitch-accelerated dashboard curves.
   * **Gemini Enterprise Client**: The backend intercepts the agent's A2UI payloads and executes a server-side charting tool (e.g. using `matplotlib` or a microservice) to generate a static PNG chart representing the cost curve.
3. **Static Image Storage**: The generated PNG is saved to the Cloud Run `/static/` directory or uploaded to a secure, public/IAP-exempt GCS bucket.
4. **Markdown Rendering Inline**: The agent returns a standard Markdown response containing the inline image tag:
   ```markdown
   Based on the last 3-month cost analysis, here is your forecasted spend:
   
   ![Forecast Spend Chart](https://smart-finops.just2good.co.uk/static/temp/chart_123.png)
   ```
   Gemini Enterprise will automatically fetch and display this high-quality PNG inline within the chat bubble, providing clean cost visualizations without requiring frontend code changes.

For details on how to verify these features — including the 3-tier verification rubric (`B1`–`B18` in [RUBRIC.md](./RUBRIC.md) via `tiered-rubric-loop`) and the FinOps ADK evaluation suite ([finops_scenarios.evalset.json](../tests/eval/evalsets/finops_scenarios.evalset.json) via `make eval` and `tests/eval/eval_config.json`) — refer to the [Testing Guide](./testing.md).

