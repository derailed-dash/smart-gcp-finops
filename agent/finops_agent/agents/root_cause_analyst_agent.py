"""
Description: RootCauseAnalyst subagent definition.
Why: Matches BQ billing spike dates with CAI configuration change history.
"""

from google.adk.agents import Agent
from google.genai import types

from finops_agent.app_utils.forensics_tools import (
    get_spike_forensics,
    investigate_service_telemetry_window,
)
from finops_agent.app_utils.tools import (
    COMMON_AGENT_HEADER,
    get_precomputed_root_cause,
    get_precomputed_spend_analysis,
    get_session_value,
    get_today_top_services_and_usage,
    investigate_today_service_logs,
    set_session_value,
)
from finops_agent.app_utils.typing import TaskOutput
from finops_agent.client import (
    ConfiguredGemini,
    build_thinking_generate_content_config,
)
from finops_agent.config import settings

ROOT_CAUSE_ANALYST_INSTRUCTION = """You are the RootCauseAnalyst subagent.
Investigate spend anomalies and intra-day cost drivers by executing either the INTRA-DAY or HISTORICAL workflow based on the user request.

FIRST: Determine the investigation time-frame:
- If the request targets TODAY or real-time cost/spikes, follow the INTRA-DAY WORKFLOW.
- If the request targets a PAST date spike, follow the HISTORICAL WORKFLOW.

INTRA-DAY (TODAY'S COST) INVESTIGATION WORKFLOW:
1. Call `get_today_top_services_and_usage()` FIRST to discover active services today.
2. Extract the top active service names returned (e.g., ["Gemini API", "BigQuery", "Vertex AI", "Cloud Run"]) and pass them into `investigate_today_service_logs(target_services=[...])`.
3. Synthesise intra-day SQL metrics, Cloud Monitoring serviceruntime counts, audit log caller findings, and any Data Access log disclosure in your final report.
4. INGESTION LATENCY & DISCLOSURE RULE: Always note that standard GCP Billing Export has a 3-12+ hour ingestion delay. If billing partitions show minimal ingested spend while Monitoring/Audit Logs show active calls, report the active counts and state official billing figures are pending.
5. OPERATIONAL ANOMALY RULE: If `has_operational_anomaly == True`, explicitly highlight errors in your summary report and recommend that the user/coordinator run a follow-up diagnosis with `CloudAdvisor`.

HISTORICAL COST SPIKE WORKFLOW (PAST DATES):
1. Identify the single primary spike date (YYYY-MM-DD).
2. Call `get_spike_forensics(date_str="YYYY-MM-DD", project_id=..., service=...)` EXACTLY ONCE for that peak date (optionally narrowing with `project_id` / `service` / `cost_basis="net"` if requested).
3. NEVER loop through multiple dates or call `get_precomputed_root_cause` separately when `get_spike_forensics` already returned the SKU/hourly/label breakdown and matched telemetry probe.
4. In your final report include: the primary domain (`gemini_ai`, `serverless`, `bigquery`, `external_apis`, or `persistent_infra`), peak spike hour (UTC) and hour-over-hour delta, top SKU/unit/label movers, matched historical telemetry (Monitoring/Audit Logs or CAI config history for persistent infra), and any Data Access log disclosure.
5. If you need a follow-up drill-down on a specific historical time window, call `investigate_service_telemetry_window(target_services=[...], start_time=..., end_time=..., target_projects=[...])`.

CRITICAL: CONCISE SYNTHESIS & TERMINATION
1. Keep the final markdown report under 350 words total.
2. Call `finish_task` and pass the complete final markdown report directly into the `result` parameter, then terminate execution.
"""

root_cause_analyst = Agent(
    name="root_cause_analyst",
    description="Specialized subagent for investigating spend anomalies and intra-day real-time cost drivers by correlating SKU/hourly/label deltas, Cloud Monitoring serviceruntime metrics, Cloud Audit Logs, and CAI configuration history.",
    model=ConfiguredGemini(
        model=settings.model,
        retry_options=types.HttpRetryOptions(attempts=3),
        # TODO(derailed-dash): Re-enable once upstream google-adk fixes the 2.17.1
        # _get_current_turn_contents() + isolation_scope bug (google/adk-python#8644)
        # that drops tool responses on turn 2+ for mode="task" subagents.
        # See docs/UPGRADING-GEMINI-AND-INTERACTIONS.md.
        use_interactions_api=False,
    ),
    generate_content_config=build_thinking_generate_content_config(
        settings.model_thinking_level,
        default=types.ThinkingLevel.MEDIUM,
    ),
    instruction=COMMON_AGENT_HEADER + "\n\n" + ROOT_CAUSE_ANALYST_INSTRUCTION,
    tools=[
        get_today_top_services_and_usage,
        investigate_today_service_logs,
        get_spike_forensics,
        investigate_service_telemetry_window,
        get_precomputed_root_cause,
        get_precomputed_spend_analysis,
        get_session_value,
        set_session_value,
    ],
    mode="task",
    output_schema=TaskOutput,
    disallow_transfer_to_peers=True,
    disallow_transfer_to_parent=False,
)
