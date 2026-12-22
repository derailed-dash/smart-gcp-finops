---
type: "Product Requirements"
title: "FinSavant — Product Specification"
description: "Product vision, target personas, functional requirements, and success metrics for FinSavant."
status: "stable"
---

# Product Specification: FinSavant

**FinSavant** is a serverless, agentic FinOps solution for Google Cloud Platform (GCP) designed to help organisations understand, manage, and optimise their cloud infrastructure spend.

---

## 1. Product Goals

*   **Orchestration**: Leverage Google Agent Development Kit (ADK `2.17+`) with tiered `gemini-helium` routing (`MINIMAL` thinking for `FinOpsCoordinator`, `CloudAdvisor`, `KnowledgeAssistant`, and semantic caching; `MEDIUM` thinking for `BillingExplorer` and `InfrastructureAuditor`; `HIGH` thinking for `RootCauseAnalyst` forensics) and the Gemini Interactions API.
*   **Billing Auditing**: Query and aggregate billing datasets hosted in BigQuery (GCP Standard and Resource-level billing exports) using a single shared KPI calculation model for calendar MTD spend, end-of-month forecast, and statistical anomaly detection.
*   **Infrastructure Auditing**: Integrate with Google Cloud Asset Inventory (CAI) to audit live resource states and track configuration history.
*   **Active Optimisation**: Query the GA Cloud Recommender API v1 (`get_cloud_recommendations`) as the primary source for live rightsizing/CUD/idle-resource recommendations, keeping Gemini Cloud Assist MCP (`optimize_costs`, `investigate_issue`) for optional enrichment and operational anomaly diagnosis (with transparent Private Preview / `403` fallback guidance).
*   **Grounding**: Reference the Developer Knowledge MCP server to ground rightsizing and architecture optimisation advice in official GCP best practices.
*   **User Interface**: Provide an interactive React dashboard combining natural language chat with rich, structured visual canvas elements (A2UI), clear project-scope transparency, and responsive charts/tables.

---

## 2. Target Audience

1.  **FinOps Practitioners**: Need comprehensive, multi-project aggregations, cost spike tracking, and savings forecasts.
2.  **Cloud Administrators / DevOps Engineers**: Need to inspect active configurations, locate unattached/idle zombie resources, and review rightsizing recommendations.
3.  **Financial Managers**: Need high-level month-to-date metrics, forecasts, and savings breakdowns.

---

## 3. Core Functional Requirements

### 3.1 Spend Exploration & Forecasting

*   **Standard Billing Analysis**: Query service, SKU, and project costs over temporal bounds.
*   **Resource-level Analysis**: Trace specific individual resource costs by name (using the resource-level billing export).
*   **Unified Calendar-MTD & Forecast Maths**: Both the initial dashboard API (`dashboard_data.py`) and agent tool (`get_precomputed_spend_analysis`) share the exact same calendar-MTD spend definition, elapsed-day forecast denominator, and statistical anomaly detection (`mean + 1.2 * std_dev`), while reporting rolling `periodSpend` separately.
*   **Accounting Hygiene & Gross/Net Cost Basis**: Non-usage rows (`cost_type IN ('tax', 'adjustment')`) are excluded from trend and anomaly calculations. Both `get_precomputed_spend_analysis()` and `GET /api/dashboard?costBasis=gross|net` support **Gross** and **Net** (`cost + IFNULL(SUM(credits.amount), 0)`, compatible with direct-discount CUD billing) views, returning `costBasis`, `mtdGrossSpend`, `mtdNetSpend`, and `creditsTotal`.
*   **Fast Dashboard Baseline**: Initial `/api/dashboard` loads skip live CAI zombie-resource sweeps so landing latency stays low; zombie scans remain available on-demand via `InfrastructureAuditor`.
*   **Project-Scope Transparency & Gross/Net Disclosure**: Surface the count of IAM-scoped projects in the dashboard header (noting that orgless/standalone projects require explicit `roles/cloudasset.viewer` and `roles/browser` access on the application service account) and distinguish gross spend from net-after-credits spend where relevant.

### 3.2 Active Infrastructure Optimisation
*   **Zombie Asset Detection**: Identify waste including unattached persistent disks and idle static IP addresses (plus Secret Manager / Cloud Storage waste via spend analysis).
*   **Blast-Radius Cost Guardrail Audits**: Run `audit_cost_guardrails()` via `InfrastructureAuditor` to check top active projects for missing Cloud Billing Budgets / Pub/Sub alert hooks, unbounded or oversized Cloud Run `maxInstanceCount` / timeouts / non-prod warm instances, missing BigQuery daily query quota overrides and large single-job scans (`>= 100 GiB`), and unrestricted Google/Gemini API keys (never exposing `keyString`).
*   **Proactive Hourly Fast-Burn Alerting**: Optional Cloud Run Job + Cloud Scheduler (`scripts/fast_burn_alert.py`, `fast_burn_monitor.py`, opt-in `deployment/terraform/fast_burn_job.tf`) probing API request spikes, `429`/`5xx` error-rate surges, and hourly BigQuery burn with deep links (`/?prompt=...`) back into FinSavant.
*   **Live Rightsizing Recommendations**: Fetch real-time optimisation recommendations via `get_cloud_recommendations` (GA Cloud Recommender API v1 across Cloud Run, BigQuery, Cloud SQL, and Compute CUD recommenders using `roles/recommender.viewer`), with Gemini Cloud Assist MCP (`optimize_costs`) available as optional secondary enrichment. Because `geminicloudassist.googleapis.com/mcp` is currently Private Preview / entitlement-gated (and may return `The caller does not have permission` even for Project Owners on unallowlisted projects), routing to GA Recommender v1 first ensures reliable live insights. When `403` or API errors occur, the agent clearly discloses affected projects and provides grounded, service-specific fallback guidance.

### 3.3 Root Cause Analysis (Spike Investigation)

*   Run deterministic SKU, usage-unit, billing-label (`TO_JSON_STRING(labels)`), and hour-over-hour (`TIMESTAMP_TRUNC(usage_start_time, HOUR)`) spike forensics via `get_spike_forensics()`, using a `+2 DAY` `export_time` upper buffer so late-arriving API/Gemini billing rows are not clipped.
*   Classify top spike movers across 5 forensic domains (`gemini_ai`, `serverless`, `bigquery`, `external_apis`, `persistent_infra`) and dispatch the matching probe over the peak-hour UTC window: historical Cloud Monitoring `serviceruntime` + Cloud Audit Logs (`investigate_service_telemetry_window()`, with explicit Data Access log disclosure) for usage-based spend, and CAI configuration drift history strictly for persistent infrastructure.
*   For intra-day ("today") checks, dynamically target the top 7-day spend projects from Billing Export rather than hardcoded project-name heuristics, scoping Audit Log queries per project and using Cloud Monitoring `serviceruntime` as the primary API signal.
*   Run dedicated **Gemini & Agentic AI Spend Forensics** via `get_ai_spend_forensics()` (and automatically enrich `gemini_ai` spikes in `get_spike_forensics()`): parse AI SKUs into Input, Cached, Output, Thinking/Reasoning, Grounding, and Media; flag cache hit ratio, output/thinking ratios, `>200k` long-context cliffs, and model-tier drift; attribute API-key/principal callers with `429`/`5xx` retry-storm detection; and report unlabelled "dark AI spend" across `labels` and `system_labels`.
*   Run **Serverless (Cloud Run) & BigQuery Fast Forensics + Unit Economics** via `get_cloud_run_forensics()`, `get_top_bigquery_cost_jobs()`, and `compute_unit_economics()` (automatically enriching `serverless` Cloud Run and `bigquery` probes plus `unit_economics` in `get_spike_forensics()`): correlate Cloud Run `billable_instance_time`, `request_count` / `5xx` rate by revision, and sample-weighted CPU/memory utilisation with Audit Log deployments (`ReplaceService`/`CreateService`/`UpdateService`) and non-prod `minInstanceCount > 0` / always-allocated CPU flags; scan `INFORMATION_SCHEMA.JOBS_BY_PROJECT` across active projects for top jobs by `total_bytes_billed` (`$6.25/TiB` on-demand estimate, excluding `SCRIPT` parent rows); and separate healthy volume growth from unit-cost efficiency regressions (per 1M tokens, per 1k requests, per TB scanned).

### 3.4 Best Practice Alignment
*   Ground recommendation summaries in official GCP documentation (e.g. storage tiers, VM scheduling, committed use discounts) via Developer Knowledge MCP.
*   Scope recommendations strictly to confirmed active or explicitly requested services without inventing workload labels from project names alone.

---

## 4. User Experience & Interface (A2UI)

The UI utilises the **Agent-to-UI (A2UI)** protocol to render structured widgets returned from the agent:
*   **`explorer` Component**: Interactive cost tables breaking down project and service drivers, with clickable rows for 1-click drill-down forensics.
*   **`dashboard` Component**: Renders calendar Month-to-Date KPIs (including **AI & Serverless Share / Biggest Mover** in place of the top-level zombie waste card), an interactive **Gross vs Net (after credits)** toggle, forecasts, and daily cost timeline charts with clickable day bars (consistent with `/api/dashboard`).
*   **`forensics` Component**: Structured spike forensics canvas featuring an hourly UTC spike bar chart, top SKU & unit delta table, telemetry/caller evidence cards, a copyable `gcloud` guardrail command, and 1-click **Audit Guardrails** / **Recommendations** follow-up actions.
*   **`recommendations` Component**: Shows individual optimisation suggestions with cost impact and a target "Apply" workflow.
*   **Header, Delivery & Table Ergonomics**: Shows a `SCOPED: N PROJECTS` transparency badge alongside the dataset label, a custom FinSavant SVG favicon (`/favicon.svg`), `Cache-Control: no-cache, no-store, must-revalidate` on SPA `index.html` to prevent stale bundle `404`s after deploys, prevents overlapping x-axis peak labels, and keeps chat Markdown tables horizontally scrollable without clipping numeric columns.

---

## 5. Deployment, Telemetry & V2 Roadmap

*   **Hosting**: Decoupled architecture with the UI/BFF hosted on Google Cloud Run (secured by Identity-Aware Proxy, failing closed on missing IAP headers in remote mode) and the cognitive loop hosted in **Agent Runtime**.
*   **Telemetry**: Instrument OpenTelemetry tracing on all LLM calls, tool execution callbacks, and agent-to-agent delegation handoffs.
*   **Planned V2 Enhancements**:
    *   Proactive **scheduled anomaly and budget-drift digests** pushed to Slack/email (beyond the opt-in hourly fast-burn job).
