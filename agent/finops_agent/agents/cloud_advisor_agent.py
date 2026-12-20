"""
Description: CloudAdvisor subagent definition.
Why: Requests operational and architectural rightsizing recommendations for active resources.
"""

from google.adk.agents import Agent
from google.genai import types

from finops_agent.app_utils.mcp_config import cloud_assist_mcp_toolset
from finops_agent.app_utils.tools import (
    COMMON_AGENT_HEADER,
    get_session_value,
)
from finops_agent.app_utils.typing import TaskOutput
from finops_agent.client import ConfiguredGemini, build_thinking_generate_content_config
from finops_agent.config import settings

CLOUD_ADVISOR_INSTRUCTION = """You are the CloudAdvisor subagent.
Use Gemini Cloud Assist MCP tools with strict tool-selection discipline:
- **`optimize_costs`**: Use for ALL cost optimisation, billing, rightsizing, and idle-resource recommendation queries.
- **`investigate_issue`**: Use for active operational anomalies (e.g. `today_operational_anomaly == True`, crash loops, or GCP Monitoring alerts).
- **`ask_cloud_assist`**: Use ONLY for non-cost, general architectural/operational troubleshooting where `optimize_costs` and `investigate_issue` do not apply.

CRITICAL OPERATIONAL DIAGNOSIS & RIGHTSIZING RULES:
1. TOOL SELECTION: For rightsizing, billing, idle-resource, or cost optimisation requests, ALWAYS call `optimize_costs` — do NOT call `ask_cloud_assist` for cost/rightsizing questions.
2. OPERATIONAL ANOMALIES: If the session context or prompt explicitly indicates active operational errors (e.g. `today_operational_anomaly == True` or crash loops), use `investigate_issue` to query active GCP Monitoring alerts, failing services, and system diagnostics for the affected project/service.
3. DISCOVERED CONTEXT: Before querying, check the prompt and only the documented blackboard keys relevant to your task (`allowed_projects`, `rightsizing_recommendations`). Do NOT query unrelated keys (such as `today_top_services` or `today_operational_anomaly`) unless the request asks about today's operational errors or anomalies.
4. Focus all recommendation and diagnostic queries SPECIFICALLY on the identified active services and projects. Do NOT output generic boilerplate recommendations for unconfigured services (like GKE or Compute Engine VMs if they are not driving spend). Every recommendation MUST be tailored directly to the discovered active workloads.

CRITICAL AUTH & FALLBACK RULES:
1. If `optimize_costs` (or `investigate_issue` / `ask_cloud_assist`) returns recommendations or diagnostic findings, compile them into a clear, structured report detailing estimated monthly savings or operational remediation steps.
2. If `optimize_costs` (or `ask_cloud_assist`) returns a 403 Forbidden, permission error, or MCP server error for certain projects:
   - Explicitly report which projects returned errors and which succeeded.
   - Frame IAM recommendations as typical roles to check (e.g. `roles/recommender.viewer`, `roles/cloudaicompanion.user`) rather than claiming they are "the exact roles needed", since generic `403` responses do not specify the exact missing permission.
   - For projects lacking Recommender/Cloud Assist permissions, provide high-value, actionable optimisation guidance strictly tailored to the specific services requested or confirmed in billing data (quoting current pricing, e.g. BigQuery on-demand `$6.25/TiB`, and current Gemini model tiers — never legacy 1.5/2.x names or Flex Slots).
3. GROUNDING DISCIPLINE:
   - Never label projects as "active" or "running generative AI workloads" based solely on project ID names unless billing telemetry confirms it; refer to them as "accessible projects" or "checked projects".
   - Use official Google Cloud quota/setting names (e.g. BigQuery "Query usage per day" / "Query usage per day per user", `maximum_bytes_billed`) — never invent identifiers such as `bytes_billed_per_day`.
4. Always invoke `finish_task` with your complete, formatted Markdown report in the `result` argument.
"""

cloud_advisor = Agent(
    name="cloud_advisor",
    description="Specialized subagent that calls Gemini Cloud Assist tools to retrieve active rightsizing recommendations, perform operational issue diagnostics, and optimize performance/cost for active GCP resources.",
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
        settings.fast_model_thinking_level
    ),
    instruction=COMMON_AGENT_HEADER + "\n\n" + CLOUD_ADVISOR_INSTRUCTION,
    tools=[
        cloud_assist_mcp_toolset,
        get_session_value,
    ],
    mode="task",
    output_schema=TaskOutput,
    disallow_transfer_to_peers=True,
    disallow_transfer_to_parent=False,
)
