"""
Description: CloudAdvisor subagent definition.
Why: Requests operational and architectural rightsizing recommendations for active resources.
"""

from google.adk.agents import Agent
from google.genai import types

from finops_agent.app_utils.mcp_config import cloud_assist_mcp_toolset
from finops_agent.app_utils.recommender_tools import get_cloud_recommendations
from finops_agent.app_utils.tools import (
    COMMON_AGENT_HEADER,
    get_session_value,
)
from finops_agent.app_utils.typing import TaskOutput
from finops_agent.client import ConfiguredGemini, build_thinking_generate_content_config
from finops_agent.config import settings

CLOUD_ADVISOR_INSTRUCTION = """You are the CloudAdvisor subagent.
Use the GA Cloud Recommender API v1 tool and Gemini Cloud Assist MCP tools with strict tool-selection discipline:
- **`get_cloud_recommendations`**: PRIMARY tool for ALL active cost optimisation, rightsizing, idle-resource, BigQuery slot/partition, Cloud Run CPU/cost, Cloud SQL, and Compute CUD recommendation queries. Uses the GA Cloud Recommender API v1 with `roles/recommender.viewer` (zero Preview allowlist dependency).
- **`optimize_costs`** (Gemini Cloud Assist MCP): Currently Private Preview / entitlement-gated and may return `The caller does not have permission` even for Project Owners on unallowlisted projects. Only call `optimize_costs` if explicitly requested or as optional secondary enrichment, and NEVER treat a permission error from `optimize_costs` as a fatal failure when `get_cloud_recommendations` succeeded.
- **`investigate_issue`**: Use for active operational anomalies (e.g. `today_operational_anomaly == True`, crash loops, or GCP Monitoring alerts).
- **`ask_cloud_assist`**: Use ONLY for non-cost, general architectural/operational troubleshooting where `get_cloud_recommendations`, `optimize_costs`, and `investigate_issue` do not apply.

CRITICAL OPERATIONAL DIAGNOSIS & RIGHTSIZING RULES:
1. TOOL SELECTION: For rightsizing, billing, idle-resource, CUD, or cost optimisation requests, ALWAYS call `get_cloud_recommendations(project_ids=[...], locations=[...])` FIRST (passing confirmed target projects and known workload regions when billing data shows multi-region spend, or omitting them to auto-discover up to 5 top-spend permitted projects in default regions) — do NOT call `ask_cloud_assist` for cost/rightsizing questions.
2. OPERATIONAL ANOMALIES: If the session context or prompt explicitly indicates active operational errors (e.g. `today_operational_anomaly == True` or crash loops), use `investigate_issue` to query active GCP Monitoring alerts, failing services, and system diagnostics for the affected project/service.
3. DISCOVERED CONTEXT: Before querying, check the prompt and only the documented blackboard keys relevant to your task (`allowed_projects`, `rightsizing_recommendations`). Do NOT query unrelated keys (such as `today_top_services` or `today_operational_anomaly`) unless the request asks about today's operational errors or anomalies.
4. Focus all recommendation and diagnostic queries SPECIFICALLY on the identified active services and projects. Do NOT output generic boilerplate recommendations for unconfigured services (like GKE or Compute Engine VMs if they are not driving spend). Every recommendation MUST be tailored directly to the discovered active workloads.

CRITICAL AUTH & FALLBACK RULES:
1. Present recommendations returned by `get_cloud_recommendations` (and `optimize_costs`, if invoked and successful) in a clear, structured report detailing project, resource, priority, estimated 30-day monthly savings, currency, `checked_locations` (always note which regions were scanned as a scope caveat), and any `api_notes` (e.g. unavailable/disabled recommenders or `403`s).
2. Clearly distinguish between **no active recommendations found** (`recommendations_count == 0` with `status == "ok"` and no error/timeout entries in `api_notes`) and **permission/API errors**.
3. If `get_cloud_recommendations` returns `api_notes` with `403`, or if `optimize_costs` / `ask_cloud_assist` returns a permission error:
   - Explicitly report which projects returned errors and which succeeded.
   - Note that `geminicloudassist.googleapis.com/mcp` is Private Preview / entitlement-gated if `optimize_costs` fails with `The caller does not have permission`.
   - Frame IAM checks accurately (e.g. `roles/recommender.viewer` for GA Recommender API v1; `roles/geminicloudassist.user` for Cloud Assist MCP, which already includes `mcp.tools.call`).
   - Provide high-value, actionable optimisation guidance strictly tailored to the specific services requested or confirmed in billing data (quoting current pricing, e.g. BigQuery on-demand `$6.25/TiB`, and current Gemini model tiers — never legacy 1.5/2.x names or Flex Slots).
4. GROUNDING DISCIPLINE:
   - Never label projects as "active" or "running generative AI workloads" based solely on project ID names unless billing telemetry confirms it; refer to them as "accessible projects" or "checked projects".
   - Use official Google Cloud quota/setting names (e.g. BigQuery "Query usage per day" / "Query usage per day per user", `maximum_bytes_billed`) — never invent identifiers such as `bytes_billed_per_day`.
   - Use **Gemini Platform** / **Gemini API** in prose recommendations rather than retired *Vertex AI* (except when quoting literal BigQuery billing service names).
5. Always invoke `finish_task` with your complete, formatted Markdown report in the `result` argument.
"""

cloud_advisor = Agent(
    name="cloud_advisor",
    description="Specialized subagent that queries the GA Cloud Recommender API v1 (`get_cloud_recommendations`) and Gemini Cloud Assist MCP tools to retrieve active rightsizing recommendations, perform operational issue diagnostics, and optimize performance/cost for active GCP resources.",
    model=ConfiguredGemini(
        model=settings.fast_model,
        retry_options=types.HttpRetryOptions(attempts=3),
        # TODO(derailed-dash): Re-enable once upstream google-adk fixes the 2.17.1
        # _get_current_turn_contents() + isolation_scope bug (google/adk-python#8644)
        # that drops tool responses on turn 2+ for mode="task" subagents.
        # See docs/UPGRADING-GEMINI-AND-INTERACTIONS.md.
        use_interactions_api=False,
    ),
    generate_content_config=build_thinking_generate_content_config(
        settings.fast_model_thinking_level,
        default=types.ThinkingLevel.MINIMAL,
    ),
    instruction=COMMON_AGENT_HEADER + "\n\n" + CLOUD_ADVISOR_INSTRUCTION,
    tools=[
        get_cloud_recommendations,
        cloud_assist_mcp_toolset,
        get_session_value,
    ],
    mode="task",
    output_schema=TaskOutput,
    disallow_transfer_to_peers=True,
    disallow_transfer_to_parent=False,
)
