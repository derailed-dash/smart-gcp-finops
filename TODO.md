[x] Create Dev Google Cloud project
[x] Create Prod (CI/CD) Google Cloud project
[x] Create workspace with Agent-Starter-Pack
[x] Initialise git repo
[x] Create .env file
[x] Setup git-crypt
[x] Create env script and .envrc
[x] Create GEMINI.md
[x] Add missing APIs
[x] Initialise Conductor
[x] Create initial docs
[x] Deploy the Control Plane (Prod project) resources using Terraform
[x] Migrate TF state to GCS
[x] Verify manual production deployment via 'Run workflow' in Actions tab
[x] Add DNS to Cloud Run service
[x] Optimise Cloud Run services with min of 0 and max of 1, and sensible CPU / memory
[x] Add IAP to Cloud Run
[x] Setup run-gemini-cli CI/CD
[x] Ensure TF deploy of Cloud Run service does not overwrite gcloud parameters
[x] Add startup CPU boost to Cloud Run services
[x] Add support env var for Google project that hosts Billing Export BQ
[x] Allow Cloud Run service view on BQ billing export dataset
[x] Add BQ Remote MCP to developer workspace
[x] Integrate BigQuery remote MCP into ADK agent logic and test with ADK Web
[x] Integrate Google Asset Inventory search into ADK agent logic and test with ADK Web
[x] Integrate Google Asset Inventory metadata and history enrichment into ADK agent logic
[x] Integrate Google Knowledge MCP API into ADK agent logic and test with ADK Web
[x] Design initial UI using Stitch
[x] Implement the initial UI, using a framework that supports A2UI and a streaming chat interface
[x] Implement A2UI rich components for billing tables and cost charts
[x] Add AI-powered cost forecasting tool to the agent logic
[x] Implement anomaly detection triggers and notification system
[x] Finalise the React dashboard with Stitch-accelerated components
[x] Make tool usage feedback in chat window more "user friendly"
[x] Add more sample questions to the chatbot
[x] Overhaul and refactor for ADK 2 and update packages
[x] Use fast model to check if a question has semantic same meaning as a previous question and cache response
[x] Test in single unified container locally
[x] Deploy and test on Cloud Run, and ensure it works with IAP
[x] Setup continuous deployment (CI/CD) of the frontend and backend
[x] Cache repeating queries, e.g. duplicate queries for zombie resources.
[x] Migrate to Gemini Enterprise Agent Runtime, with UI in separate Cloud Run
[x] Swap out BigQuery MCP in the agent to use ADK native BigQueryToolset. Update blog accordingly; we still use MCP from our dev environment, but not in the agent.
[x] Remove env var redundancy in architecture walkthrough md
[x] Bootstrap new ADK agent folder with agents-cli
  - [x] Delete existing empty `app` directory to allow clean bootstrapping.
  - [x] Run `agents-cli scaffold create app` as a prototype with `GEMINI.md` guidance.
  - [x] Create `docs/agent-bootstrap.md` to track bootstrapping, migration, and deployment progress.
  - [x] Implement up-front project discovery in `before_agent_callback` and save to ADK session state.
  - [x] Adapt/re-implement business logic from `app-old` (zombie resources, CAI tools, BigQuery SQL caching) to retrieve scoping configuration from ADK state.
  - [x] Run local smoke tests (`agents-cli run`) to verify agent and tool execution.
  - [x] Clean separation of BFF and Agent with separate deployable Dockerfiles
  - [x] Verify local BFF and Agent work together
  - [x] Verify unified container build still works
  - [x] Update documentation to reflect clean separation
  - [x] Deploy/enhance to Agent Runtime once validated.
  - [x] Update Terraform and CI/CD to ensure all is working.
[x] Fix Vertex branding in UI
[x] Implement API rate limiting
[x] Update Terraform variables and CI/CD pipelines to ensure `google_cloud_location` / `GOOGLE_CLOUD_LOCATION` is explicitly set to `"global"` to prevent regional Gemini model routing errors (like 404 on `gemini-3.5-flash`).
[~] Create blog series *(drafts live in private sibling repo `../blogs-and-whitepapers/articles/finsavant-blog-series/`)*
  - [x] Arch diagram should show the Agent running in Agent Runtime, MCPs and other tools, and Agent Registry link
  - [x] Blog part 1
  - [x] Blog part 2
  - [x] Blog part 3
  - [ ] Blog part 4
  - [ ] Blog part 5
  - [ ] Blog part 6
  - [ ] Blog part 7
[x] Convert arch diagrams to renders
[x] Create a UI/BFF-only Dockerfile for Cloud Run; keep the unified for local
[x] Separate monolithic prompt with subagents
  - [x] Create multi-agent spec [doc](docs/spec_multiagent_split.md)
  - [x] Write unit/integration test harnesses for the coordinator and each subagent domain (TDD)
  - [x] Implement `FinOpsCoordinator` (Root router) delegating requests via auto-generated tools
  - [x] Implement `BillingExplorer` subagent (Mode: `task`) containing BQ tools and SQL caching logic
  - [x] Implement `InfrastructureAuditor` subagent (Mode: `task`) containing zombie resource scans and CAI tools
  - [x] Implement `CloudAdvisor` subagent (Mode: `task`) containing Gemini Cloud Assist MCP tools
  - [x] Implement `KnowledgeAssistant` subagent (Mode: `single_turn`) containing Developer Knowledge MCP tools
  - [x] Implement `RootCauseAnalyst` subagent (Mode: `task`) correlating BQ cost spike dates with CAI history
  - [x] Configure the coordinator to retrieve active service IDs, cost spikes, and project scopes from `session.state` to scope and align best-practices queries dynamically
  - [x] Coordinate `KnowledgeAssistant` and `CloudAdvisor` to generate optimization advice grounded in official GCP documentation and active resource metrics
  - [x] Instrument OpenTelemetry tracing to track subagent handoffs, token consumption, and model call execution paths
  - [x] Profile and tune system instructions and loop thresholds to minimize routing latency and prevent runaway token consumption
[x] n-day review is not updating the graph
[x] Perform ADK best practices review
[x] Make tools multi-threaded
[x] Introduce ADK-based evaluation, including rubric-based tool-use and response quality (`tests/eval/evalsets/finops_scenarios.evalset.json`).
[x] Introduce 3-tier verification rubric (`docs/RUBRIC.md`).
[x] Phase 2: Migrate to Gemini 4 / Helium & Gemini Interactions API (`feat/migrate-gemini-4-interactions`)
  - [x] Create `docs/UPGRADING-GEMINI-AND-INTERACTIONS.md` to track versions, resolver constraints, gotchas, eval deltas, and skill feedback
  - [x] Upgrade SDKs in `pyproject.toml` and `agent/pyproject.toml` (`google-adk[a2a,mcp]>=2.17.1`, `google-genai>=2.34.0,<3.0.0`, `google-cloud-aiplatform>=2.13.0`, `mcp>=2.4.0`), re-lock root `uv.lock` and standalone `agent/uv.lock`
  - [x] Externalise `MODEL_THINKING_LEVEL` (default `MEDIUM`) and `FAST_MODEL_THINKING_LEVEL` (default `LOW`) in `config.py`, `.env` / `.env.enc`, Terraform (`variables.tf`, `github.tf`, `env.tfvars`), and CI/CD workflows
  - [x] Migrate `root_agent` and `knowledge_assistant` (`mode="single_turn"`) to `use_interactions_api=True` (keeping `mode="task"` subagents on `use_interactions_api=False` until upstream `google-adk` fixes the `2.17.1` `_get_current_turn_contents` + `isolation_scope` bug, `google/adk-python#8644`), attach `ThinkingConfig` via `generate_content_config` on `Agent(...)`, and remove explicit `ContextCacheConfig` from `App(...)`
  - [x] Migrate direct `client.models.generate_content` in `callbacks.py` (`before_agent_cache_lookup`) to stateless `client.interactions.create(..., store=False)`
  - [x] Filter `part.thought` blocks in `callbacks.py` and `bff/fast_api_app.py`, and verify SSE `[DONE]` / `asyncio.timeout(...)` handling
  - [x] Sweep model defaults & configs to `MODEL=gemini-4-neon` and `FAST_MODEL=gemini-helium` across `config.py`, `.env.enc`, `agent/.env.enc`, `agent/.env.example`, `env.tfvars.enc`, and `deployment/README.md`
  - [x] Extend `docs/RUBRIC.md` (`B9`–`B12`), update unit/integration tests, run 3-tier rubric + `make eval`, and compare against Phase 1 `gemini-3.8-flash` baseline
  - [x] Run `make tf-plan` / `make tf-apply`
  - [x] Raise PR and deploy Staging & Production
[x] Phase 3: Fast Spend Forensics for APIs, Gemini & Serverless *(Per-batch gate: docs sync, ADK eval additions, `docs/RUBRIC.md` + `tiered-rubric-loop`, `local-code-review`, and `make eval`)*
  - [x] Batch 1: Telemetry Accuracy, Accounting Hygiene & Fast Dashboard Baseline
    - [x] Add a `+2 DAY` `export_time` upper buffer in `get_precomputed_root_cause()` (`agent/finops_agent/app_utils/tools.py`) while keeping `usage_start_time` pinned to the target dates so late-arriving API/Gemini billing rows are not clipped
    - [x] Replace the hardcoded `["scratch", "dev", "prd", "admin", "video"]` project-name heuristic in `get_today_top_services_and_usage()` with dynamic top-spend projects from the last 7 days of Billing Export
    - [x] Scope `investigate_today_service_logs()` strictly to spiking/target projects (preventing `max_results=100` truncation across all allowed projects), use Cloud Monitoring `serviceruntime` metrics as the primary API signal, and explicitly disclose when Data Access audit logs are disabled
    - [x] Exclude/separate `cost_type IN ('tax', 'adjustment')` from anomaly/spike detection and support Gross vs Net (`cost + credits`, direct-discount CUD schema compatible) calculations in `dashboard_data.py` and `get_precomputed_spend_analysis()`
    - [x] Remove `list_zombie_resources` CAI calls from the hot initial dashboard load in `dashboard_data.py` (keep zombie sweeps on-demand via `InfrastructureAuditor`)
    - [x] Batch 1 quality gate: sync docs & `docs/RUBRIC.md`, run `tiered-rubric-loop`, `local-code-review`, and affected ADK evals
  - [x] Batch 2: Core SKU, Hourly & Label Spend Forensics (`RootCauseAnalyst` Overhaul)
    - [x] Add deterministic `get_spike_forensics(date_str, project_id?, service?)` precomputation tool computing day-over-day and hour-over-hour (`TIMESTAMP_TRUNC(usage_start_time, HOUR)`) deltas grouped by `(project.id, service.description, sku.description, usage.unit, labels)`
    - [x] Auto-classify top spike movers into Gemini/AI, Serverless (Cloud Run / Functions), BigQuery, External/Google APIs, or Persistent Infra, dispatching the matching forensic probe instead of defaulting to `resource.name` + CAI config history
    - [x] Generalise Cloud Monitoring and Cloud Audit Log probes to accept arbitrary historical `(start_time, end_time, project_ids)` windows so past spike hours correlate directly with telemetry
    - [x] Batch 2 quality gate: add `historical_spike_forensics` ADK eval case, sync docs & `docs/RUBRIC.md`, run `tiered-rubric-loop`, `local-code-review`, and `make eval`
  - [x] Batch 3: Gemini & Agentic AI Spend Forensics
    - [x] Add AI SKU token-economics parser breaking down Gemini / Agent Platform spend into Input, Output, Thinking/Reasoning, Cached, Grounding/Search, and Media SKUs
    - [x] Surface AI cost multipliers: effective cache hit ratio, output-to-input / thinking ratio, `>200k` long-context pricing cliff exposure, and model-tier drift (e.g. Flash/Helium vs Pro/Neon)
    - [x] Add caller & API-key attribution by correlating Cloud Monitoring `serviceruntime.googleapis.com/api/request_count` (`credential_id`, `method`, `response_code_class`) with Cloud Audit Logs (`principalEmail`), flagging `429`/`5xx` retry storms
    - [x] Slice AI spend by billing `labels` / `system_labels` and report percentage of unlabelled "dark AI spend"
    - [x] Batch 3 quality gate: add Gemini/AI spike ADK eval case, sync docs & `docs/RUBRIC.md`, run `tiered-rubric-loop`, `local-code-review`, and `make eval`
  - [x] Batch 4: Serverless (Cloud Run) & BigQuery Fast Forensics + Unit Economics
    - [x] Add Cloud Run forensic probe querying Cloud Monitoring (`container/billable_instance_time`, `request_count` by `revision_name` & `response_code_class`, CPU/memory utilisation), correlating with revision deployments (`ReplaceService`/`CreateService` + deployer `principalEmail`) in Audit Logs, and flagging `min-instances > 0` / always-allocated CPU in non-prod
    - [x] Add `get_top_bigquery_cost_jobs(hours=24)` querying `INFORMATION_SCHEMA.JOBS_BY_PROJECT` across active BQ projects/regions (or `JOBS_BY_ORGANIZATION` where permitted) for top jobs by `total_bytes_billed` with `user_email`, `job_id`, `referenced_tables`, `labels`, and truncated SQL
    - [x] Add unit-cost vs volume metrics (cost per 1M tokens, per 1k API requests, per TB scanned) to separate healthy traffic growth from efficiency regressions
    - [x] Batch 4 quality gate: add Cloud Run/BigQuery forensic ADK eval case, sync docs & `docs/RUBRIC.md`, run `tiered-rubric-loop`, `local-code-review`, and `make eval`
  - [x] Batch 5: Blast-Radius Guardrail Audits & Proactive Fast-Burn Alerting
    - [x] Add `audit_cost_guardrails` tool auditing top active AI/API/serverless projects for missing Cloud Billing Budgets / Spend Caps (Budgets API), Cloud Run `max-instances` ceilings & request timeouts, BigQuery daily query quotas / `maximum_bytes_billed`, and unrestricted Gemini/Google API keys
    - [x] Implement lightweight scheduled hourly intra-day fast-burn anomaly check (Cloud Run Job + Cloud Scheduler) probing Cloud Monitoring burn rates + BQ `INFORMATION_SCHEMA` and pushing a pre-investigated forensic digest with a deep link into FinSavant to Slack/email
    - [x] Batch 5 quality gate: add guardrail-audit ADK eval case, sync docs & `docs/RUBRIC.md`, run `tiered-rubric-loop`, `local-code-review`, and `make eval`
  - [x] Batch 6: Forensic Investigation UI, A2UI & Eval/Docs Alignment
    - [x] Replace the top-level Zombie Waste dashboard KPI card with AI & Serverless Spend Share / Biggest Mover (DoD / MoM) and add an interactive Gross vs Net (after credits) toggle across dashboard KPIs and Cost Explorer tables
    - [x] Add a structured `forensics` A2UI component (hourly spike chart, SKU/unit delta table, caller/revision/query evidence, and 1-click guardrail/`gcloud` action) and wire 1-click drill-down from daily chart peaks and Cost Explorer rows
    - [x] Add expandable chatbot panel toggle (inspired by `localdev/gemini-ecosystem`) and copy-chat-contents button (Markdown clipboard export)
    - [x] SPA delivery & UX polish: add `Cache-Control: no-cache, no-store, must-revalidate` to `index.html` in `bff/fast_api_app.py` (preventing stale Vite asset `404`s after deploys), add a custom FinSavant favicon (replacing `vite.svg`), shorten initial chat status from `"Routing query to Gemini Enterprise Agent Runtime..."` to `"Routing query..."`, add `httplib2.Http(timeout=15)` socket timeouts in `build_google_api_client`, enforce Gemini Platform naming in `CloudAdvisor`, and broaden the `Active Recommendations` starter chip to `Recommendations`
    - [x] Batch 6 quality gate: finalise `docs/PRODUCT.md`, `docs/DESIGN.md`, `docs/RUBRIC.md`, UI build/lint, `tiered-rubric-loop`, `local-code-review`, and full `make eval`
[ ] (Future Phase) Historical Budget Alert Log & Auto-Investigation (Pub/Sub -> BigQuery/Cloud Logging sink for exact historical trigger timestamps and automated spike forensics)
[ ] (Future Phase) Implement Dynamic Server-Side Chart Rendering (PNG) for text-centric channels like Gemini Enterprise
[~] (Future Phase) Publish FinSavant to Gemini Enterprise (prep complete; run `make tf-plan` / `make tf-apply` to apply Terraform changes)
  - [x] Enable `discoveryengine.googleapis.com` in `deployment/terraform/locals.tf` (`deploy_project_services`)
  - [x] Grant explicit `roles/mcp.toolUser` (`mcp.tools.call`) in `deployment/terraform/variables.tf` (`var.app_sa_roles`) and sync `deployment/README.md`
  - [ ] Run `make tf-plan` and `make tf-apply` to roll out API enablement and `roles/mcp.toolUser` bindings
  - [ ] Confirm active Gemini Enterprise licence, create Discovery Engine app (`engine`), and record `GEMINI_ENTERPRISE_APP_ID`
  - [ ] Grant `roles/aiplatform.user` to `service-${PROJECT_NUMBER}@gcp-sa-discoveryengine.iam.gserviceaccount.com` (and `roles/discoveryengine.editor` + `roles/aiplatform.user` to the publisher/CI identity) in `deployment/terraform/iam.tf`
  - [ ] Enforce per-user identity / `allowed_projects` scoping inside Agent Runtime for direct `:streamQuery` calls from Gemini Enterprise (which bypass the FastAPI BFF / IAP layer)
  - [ ] Publish via `agents-cli publish gemini-enterprise --deployment-target="agent_runtime" --registration-type="adk"` (or add to CI/CD) and verify end-to-end in Gemini Enterprise
