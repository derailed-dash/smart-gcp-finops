# Product Specification: FinSavant

**FinSavant** is a serverless, agentic FinOps solution for Google Cloud Platform (GCP) designed to help organisations understand, manage, and optimise their cloud infrastructure spend.

---

## 1. Product Goals

*   **Orchestration**: Leverage Google Agent Development Kit (ADK `2.17+`) with hybrid model routing (`gemini-4-neon` at `MEDIUM` thinking for analytical subagents; `gemini-helium` at `LOW` thinking for the coordinator, `CloudAdvisor`, `KnowledgeAssistant`, and semantic caching) and the Gemini Interactions API.
*   **Billing Auditing**: Query and aggregate billing datasets hosted in BigQuery (GCP Standard and Resource-level billing exports) using a single shared KPI calculation model for calendar MTD spend, end-of-month forecast, and statistical anomaly detection.
*   **Infrastructure Auditing**: Integrate with Google Cloud Asset Inventory (CAI) to audit live resource states and track configuration history.
*   **Active Optimisation**: Invoke Gemini Cloud Assist MCP (`optimize_costs` for rightsizing/cost optimisation, `investigate_issue` for operational anomalies) with transparent `403` fallback guidance.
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
*   **Live Rightsizing Recommendations**: Fetch real-time optimisation recommendations via Gemini Cloud Assist MCP (`optimize_costs`). Target projects should grant `roles/recommender.viewer` and `roles/cloudaicompanion.user` to the calling identity; when `403 Forbidden` is returned, the agent clearly discloses affected projects and provides grounded, service-specific fallback guidance.

### 3.3 Root Cause Analysis (Spike Investigation)

*   Run deterministic SKU, usage-unit, billing-label (`TO_JSON_STRING(labels)`), and hour-over-hour (`TIMESTAMP_TRUNC(usage_start_time, HOUR)`) spike forensics via `get_spike_forensics()`, using a `+2 DAY` `export_time` upper buffer so late-arriving API/Gemini billing rows are not clipped.
*   Classify top spike movers across 5 forensic domains (`gemini_ai`, `serverless`, `bigquery`, `external_apis`, `persistent_infra`) and dispatch the matching probe over the peak-hour UTC window: historical Cloud Monitoring `serviceruntime` + Cloud Audit Logs (`investigate_service_telemetry_window()`, with explicit Data Access log disclosure) for usage-based spend, and CAI configuration drift history strictly for persistent infrastructure.
*   For intra-day ("today") checks, dynamically target the top 7-day spend projects from Billing Export rather than hardcoded project-name heuristics, scoping Audit Log queries per project and using Cloud Monitoring `serviceruntime` as the primary API signal.

### 3.4 Best Practice Alignment
*   Ground recommendation summaries in official GCP documentation (e.g. storage tiers, VM scheduling, committed use discounts) via Developer Knowledge MCP.
*   Scope recommendations strictly to confirmed active or explicitly requested services without inventing workload labels from project names alone.

---

## 4. User Experience & Interface (A2UI)

The UI utilises the **Agent-to-UI (A2UI)** protocol to render structured widgets returned from the agent:
*   **`explorer` Component**: Interactive cost tables breaking down project and service drivers.
*   **`dashboard` Component**: Renders calendar Month-to-Date KPIs, forecasts, and daily cost timeline charts (consistent with `/api/dashboard`).
*   **`recommendations` Component**: Shows individual optimisation suggestions with cost impact and a target "Apply" workflow.
*   **Header & Table Ergonomics**: Shows a `SCOPED: N PROJECTS` transparency badge alongside the dataset label, prevents overlapping x-axis peak labels, and keeps chat Markdown tables horizontally scrollable without clipping numeric columns.

---

## 5. Deployment, Telemetry & V2 Roadmap

*   **Hosting**: Decoupled architecture with the UI/BFF hosted on Google Cloud Run (secured by Identity-Aware Proxy, failing closed on missing IAP headers in remote mode) and the cognitive loop hosted in **Agent Runtime**.
*   **Telemetry**: Instrument OpenTelemetry tracing on all LLM calls, tool execution callbacks, and agent-to-agent delegation handoffs.
*   **Planned V2 Enhancements**:
    *   Interactive **Gross vs Net (after credits)** UI toggle across dashboard KPIs and Explorer tables (backend `costBasis=gross|net` support is implemented in Batch 1; UI toggle scheduled in Phase 3 Batch 6).
    *   Proactive **scheduled anomaly and budget-drift digests** pushed to Slack/email.
