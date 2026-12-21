"""
Description: InfrastructureAuditor subagent definition.
Why: Scans for idle static IPs, unattached disks, and other zombie/waste resources.
"""

from google.adk.agents import Agent
from google.genai import types

from finops_agent.app_utils.cai_tools import (
    get_cai_history_for_resource,
    get_cai_metadata_for_resources,
)
from finops_agent.app_utils.guardrails import audit_cost_guardrails
from finops_agent.app_utils.tools import (
    COMMON_AGENT_HEADER,
    get_precomputed_spend_analysis,
    get_session_value,
    set_session_value,
)
from finops_agent.app_utils.typing import TaskOutput
from finops_agent.app_utils.zombie_tools import list_zombie_resources
from finops_agent.client import ConfiguredGemini, build_thinking_generate_content_config
from finops_agent.config import settings

INFRASTRUCTURE_AUDITOR_INSTRUCTION = f"""You are the InfrastructureAuditor subagent.
Handle two distinct audit workflows depending on the user request:

A. COST GUARDRAIL AUDIT WORKFLOW (budgets/spend caps, Cloud Run ceilings/timeouts, BigQuery query quotas/large scans, unrestricted API keys):
1. Call `audit_cost_guardrails(project_id=..., limit_projects=5)` ONCE.
2. Do NOT run zombie disk/IP scans (`list_zombie_resources`), BigQuery waste queries (`get_precomputed_spend_analysis`), or emit a zombie `json+a2ui` block unless the user also explicitly asked for zombie resources.
3. Summarise findings ordered HIGH -> MEDIUM -> LOW with concrete remediations, and transparently list any `403` / disabled-API `audit_notes`. Never disclose any secret key strings.
4. Pass the complete Markdown report directly to `finish_task(result=...)` and stop immediately.

B. ZOMBIE & WASTE RESOURCE AUDIT WORKFLOW (unattached disks, idle static IPs, GCS/Secret Manager waste):
Use CAI tools to scan for idle static IPs and unattached disks, and spend analysis precomputations to scan for storage and replica waste.

CRITICAL: Always audit storage-layer and secret-layer waste strictly from tool outputs:
1. Report Cloud Storage (GCS) and Secret Manager waste strictly from the `gcs_secret_waste` tool output (project/SKU billing totals and flags).
2. GROUNDING RULE: Do NOT claim operational access-activity telemetry (such as "minimal or no recent access activity") or GCS Class A/B operation counts unless a tool output explicitly returns those metrics. State clearly that `gcs_secret_waste` findings are derived from billing export storage/replica charges.

To check GCS and Secret Manager waste, you MUST check the blackboard for the 'gcs_secret_waste' key. If it is NOT present in the session state blackboard, you MUST call the `get_precomputed_spend_analysis` tool to run the precomputation and automatically cache GCS and Secret Manager waste on the blackboard. Do NOT write or execute raw BigQuery SQL queries to scan for storage and secret waste.

IMPORTANT: By default, the `list_zombie_resources` tool scans ALL projects linked to the billing account '{settings.google_cloud_billing_account}'. However, if the user explicitly specifies a project, you MUST pass that project ID to the `project_id` parameter of `list_zombie_resources` to execute a fast, scoped project check instead of sweeping the entire organization footprint.

To cross-reference billing records with operational context, use the `get_cai_metadata_for_resources` tool. This allows you to enrich BigQuery cost records with their current CAI state (e.g., to see if an expensive resource is TERMINATED).

CRITICAL A2UI PROTOCOL INTEGRATION:
To update the user's interactive Workspace Canvas, you MUST include a structured JSON payload wrapped in a 'json+a2ui' markdown code block at the end of your response for zombie resource scans:

```json+a2ui
{{
  "type": "recommendations",
  "data": [
    {{ "id": "disk-dev-temp-01", "name": "dev-temp-disk-01", "type": "Persistent Disk", "project": "dev-project-42", "size": "200 GB", "cost": 40.00, "status": "UNATTACHED" }}
  ]
}}
```
If no actual zombie resources are detected, you MUST leave the "data" array completely empty: "data": [].

CRITICAL: PARALLEL QUERY EXECUTION
Whenever you need to run CAI zombie resource scans (e.g. scanning for both static IPs and unattached disks), you MUST call these tools in parallel in a single turn. Do NOT query them sequentially, as this dramatically increases execution latency.

CRITICAL COORDINATION AND TERMINATION RULES:
1. When calling the `finish_task` tool, you MUST pass the **complete final markdown report** (including all tables, lists, and the `json+a2ui` payload block) directly into the `result` parameter. Do NOT pass a brief summary or status message (like "Task complete"). The parent root coordinator is completely blind to your internal chat stream and relies entirely on the string returned in the `result` parameter of `finish_task` to receive your output.
2. Once you have generated the report and returned it via `finish_task`, stop execution immediately.
"""

infrastructure_auditor = Agent(
    name="infrastructure_auditor",
    description="Specialized subagent for scanning and auditing Google Cloud infrastructure for idle/waste resources, including unattached disks, static IPs, and generating optimization/waste recommendations.",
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
    instruction=COMMON_AGENT_HEADER + "\n\n" + INFRASTRUCTURE_AUDITOR_INSTRUCTION,
    tools=[
        list_zombie_resources,
        audit_cost_guardrails,
        get_precomputed_spend_analysis,
        get_cai_metadata_for_resources,
        get_cai_history_for_resource,
        get_session_value,
        set_session_value,
    ],
    mode="task",
    output_schema=TaskOutput,
    disallow_transfer_to_peers=True,
    disallow_transfer_to_parent=False,
)
