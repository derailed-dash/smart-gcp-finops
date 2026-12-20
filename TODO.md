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
[~] Create blog series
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
[ ] (Future Phase) Implement Dynamic Server-Side Chart Rendering (PNG) for text-centric channels like Gemini Enterprise
