"""
Description: Unit tests for orchestrator subagent registration, configurations, and state sharing.
Why: Ensures the multi-agent graph, dispatch routing rules, and inter-agent context sharing behave correctly.
"""

import pytest
from finops_agent.agent import root_agent


def test_coordinator_has_all_five_subagents():
    """Assert that the root agent (FinOpsCoordinator) has all 5 subagents registered."""
    subagents = root_agent.sub_agents
    assert len(subagents) == 5, "Coordinator must have exactly 5 subagents registered"

    subagent_names = {sa.name for sa in subagents}
    expected_names = {
        "billing_explorer",
        "infrastructure_auditor",
        "cloud_advisor",
        "knowledge_assistant",
        "root_cause_analyst",
    }
    assert subagent_names == expected_names, f"Expected {expected_names}, got {subagent_names}"


def test_subagent_prompts_have_no_unresolved_placeholders():
    """Verify that subagent system instructions do not contain raw unescaped curly brace placeholders.
    Any placeholder `{key}` that isn't escaped as `{{key}}` or marked as optional (`{key?}`)
    will raise a KeyError at runtime.
    """
    import re
    import string

    subagents = root_agent.sub_agents
    formatter = string.Formatter()

    # Pattern matches standard python variables, optionally ending in '?'
    var_pattern = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*\??$")

    for sa in subagents:
        if not sa.instruction:
            continue
        parsed = list(formatter.parse(sa.instruction))
        for _, field_name, _, _ in parsed:
            if field_name is not None:
                # Strip spaces and verify if it matches a valid variable name
                clean_field = field_name.strip()
                if var_pattern.match(clean_field):
                    # Optional parameters in ADK template engine end with '?'
                    assert clean_field.endswith("?"), (
                        f"Subagent '{sa.name}' instruction has unescaped template placeholder: "
                        f"'{clean_field}'. Either escape it as '{{{{{clean_field}}}}}' or make it "
                        f"optional by appending '?' (e.g., '{{{clean_field}?}}') to prevent runtime KeyErrors."
                    )


def test_subagents_have_correct_modes_and_interactions_config():
    """Verify agents use Interactions API, externalised thinking levels, and implicit caching only."""
    from finops_agent.agent import app
    from finops_agent.client import resolve_thinking_level
    from finops_agent.config import settings
    from google.genai import types

    subagents_dict = {sa.name: sa for sa in root_agent.sub_agents}

    # Modes
    assert subagents_dict["billing_explorer"].mode == "task"
    assert subagents_dict["infrastructure_auditor"].mode == "task"
    assert subagents_dict["cloud_advisor"].mode == "task"
    assert subagents_dict["knowledge_assistant"].mode == "single_turn"
    assert subagents_dict["root_cause_analyst"].mode == "task"

    # Explicit ContextCacheConfig must be removed (Gemini 4 / Helium use implicit caching only)
    assert app.context_cache_config is None

    # use_interactions_api is True on root_agent and single_turn knowledge_assistant,
    # and False on mode="task" subagents due to an upstream google-adk 2.17.1 bug
    # where _get_current_turn_contents() drops tool responses inside isolation_scope.
    assert root_agent.model.use_interactions_api is True
    assert root_agent.generate_content_config.thinking_config.thinking_level == (
        resolve_thinking_level(
            settings.root_agent_thinking_level, default=types.ThinkingLevel.MINIMAL
        )
    )

    reasoning_agents = {"billing_explorer", "infrastructure_auditor", "root_cause_analyst"}
    fast_agents = {"cloud_advisor", "knowledge_assistant"}
    interactions_enabled_subagents = {"knowledge_assistant"}

    for name, sa in subagents_dict.items():
        expected_interactions = name in interactions_enabled_subagents
        assert sa.model.use_interactions_api is expected_interactions, (
            f"Subagent {name} must have use_interactions_api={expected_interactions}"
        )
        if name == "root_cause_analyst":
            expected_level = resolve_thinking_level(
                settings.root_cause_thinking_level, default=types.ThinkingLevel.HIGH
            )
        elif name in reasoning_agents:
            expected_level = resolve_thinking_level(
                settings.model_thinking_level, default=types.ThinkingLevel.MEDIUM
            )
        else:
            expected_level = resolve_thinking_level(
                settings.fast_model_thinking_level, default=types.ThinkingLevel.MINIMAL
            )
        assert name in reasoning_agents | fast_agents
        assert sa.generate_content_config is not None
        assert sa.generate_content_config.thinking_config.thinking_level == expected_level


def test_coordinator_exposes_no_direct_domain_tools():
    """Verify the coordinator (root agent) has no direct BQ or CAI tools in its tools list."""
    tool_names = {getattr(t, "__name__", str(t)) for t in root_agent.tools}

    # The coordinator should only delegate to subagents.
    # It must not contain BQ execution, BQ toolset, CAI zombie lists, etc.
    forbidden_tools = {
        "execute_cached_bigquery_sql",
        "bigquery_toolset",
        "list_zombie_resources",
        "get_cai_metadata_for_resources",
        "get_cai_history_for_resource",
        "ask_cloud_assist",
        "answer_query",
        "search_documents",
    }

    intersecting = tool_names.intersection(forbidden_tools)
    assert not intersecting, f"Coordinator must not contain direct domain tools: {intersecting}"


@pytest.mark.asyncio
async def test_telemetry_plugin_callbacks():
    """Verify FinOpsTelemetryPlugin callbacks run successfully without throwing attribute errors."""
    from unittest.mock import MagicMock

    from finops_agent.callbacks import FinOpsTelemetryPlugin
    from google.adk.agents.callback_context import CallbackContext
    from google.adk.models.llm_request import LlmRequest

    plugin = FinOpsTelemetryPlugin()

    mock_agent = MagicMock()
    mock_agent.name = "test_agent"

    mock_session = MagicMock()
    mock_session.id = "test-session-123"

    mock_ctx = MagicMock(spec=CallbackContext)
    mock_ctx.session = mock_session
    mock_ctx.agent = mock_agent
    mock_ctx.node = mock_agent

    # Test before_agent_callback
    res_agent = await plugin.before_agent_callback(agent=mock_agent, callback_context=mock_ctx)
    assert res_agent is None

    # Test before_model_callback
    mock_request = MagicMock(spec=LlmRequest)
    mock_request.model = "gemini-4-neon"
    res_model = await plugin.before_model_callback(
        callback_context=mock_ctx, llm_request=mock_request
    )
    assert res_model is None


def test_inter_agent_state_sharing():
    """Verify that cached objects in session state can be shared and read between different agents' contexts."""
    import time
    from unittest.mock import MagicMock, patch

    from finops_agent.app_utils.zombie_tools import list_zombie_resources
    from google.adk.tools import ToolContext

    # Initialize a single, shared session state dictionary
    shared_state = {
        "allowed_projects": ["test-project"],
        "zombies_UNATTACHED_DISKS_None": (time.time() + 300, [{"name": "shared_zombie_disk"}]),
    }

    # Simulate Agent 1 (InfrastructureAuditor) using ToolContext linked to the shared state
    ctx_agent1 = MagicMock(spec=ToolContext)
    ctx_agent1.state = shared_state
    ctx_agent1.user_id = "test-user"

    # Simulate Agent 2 (BillingExplorer) using a separate ToolContext but sharing the exact same state reference
    ctx_agent2 = MagicMock(spec=ToolContext)
    ctx_agent2.state = shared_state
    ctx_agent2.user_id = "test-user"

    # Verify Agent 2 hits the session cache set by Agent 1 (or manually injected) without running any query
    with patch("finops_agent.app_utils.zombie_tools.search_zombie_resources") as mock_search:
        results = list_zombie_resources(
            category="UNATTACHED_DISKS", project_id=None, tool_context=ctx_agent2
        )
        assert len(results) == 1
        assert results[0]["name"] == "shared_zombie_disk"
        mock_search.assert_not_called()


def test_blackboard_get_set_session_value():
    """Verify that get_session_value and set_session_value correctly read and write custom keys in the shared ToolContext state."""
    from unittest.mock import MagicMock

    from finops_agent.app_utils.tools import get_session_value, set_session_value
    from google.adk.tools import ToolContext

    shared_state = {}
    mock_context = MagicMock(spec=ToolContext)
    mock_context.state = shared_state

    # 1. Initially get should return None
    assert get_session_value("gcs_secret_waste", mock_context) is None

    # 2. Set the value
    sample_waste = [{"resource": "bucket-1", "cost": 12.50}]
    set_res = set_session_value("gcs_secret_waste", sample_waste, mock_context)
    assert "Successfully stored" in set_res
    assert shared_state["gcs_secret_waste"] == sample_waste

    # 3. Get should now return the stored value
    retrieved = get_session_value("gcs_secret_waste", mock_context)
    assert retrieved == sample_waste


def test_subagent_instructions_have_blackboard_naming_standards():
    """Verify that all subagents have the central BLACKBOARD_KEY_INSTRUCTIONS appended to their instructions."""
    from finops_agent.agents.billing_explorer_agent import billing_explorer
    from finops_agent.agents.cloud_advisor_agent import cloud_advisor
    from finops_agent.agents.infrastructure_auditor_agent import infrastructure_auditor
    from finops_agent.agents.root_cause_analyst_agent import root_cause_analyst
    from finops_agent.app_utils.tools import BLACKBOARD_KEY_INSTRUCTIONS

    for agent in [billing_explorer, infrastructure_auditor, cloud_advisor, root_cause_analyst]:
        assert BLACKBOARD_KEY_INSTRUCTIONS in agent.instruction, (
            f"Subagent {agent.name} is missing the shared BLACKBOARD_KEY_INSTRUCTIONS naming standards."
        )


def test_blackboard_dynamic_key_lookups():
    """Verify that all standard blackboard keys can be dynamically written and read from the shared state."""
    from unittest.mock import MagicMock

    from finops_agent.app_utils.tools import get_session_value, set_session_value
    from google.adk.tools import ToolContext

    shared_state = {}
    mock_context = MagicMock(spec=ToolContext)
    mock_context.state = shared_state

    keys_to_test = [
        ("daily_service_costs_30d", [{"date": "2026-07-18", "cost": 100.0}]),
        ("sku_period_costs_60d", [{"sku": "SKU-1", "cost": 50.0}]),
        ("gcs_secret_waste", [{"bucket": "b-1", "cost": 5.0}]),
        ("zombie_resources", [{"resource": "disk-1", "type": "disk"}]),
        ("rightsizing_recommendations", [{"rec": "rightsize Cloud Run", "savings": 20.0}]),
    ]

    for key, value in keys_to_test:
        assert get_session_value(key, mock_context) is None
        set_session_value(key, value, mock_context)
        assert get_session_value(key, mock_context) == value


@pytest.mark.asyncio
async def test_before_model_bypass_preserves_single_and_multiple_a2ui_payloads():
    """Verify Scenario A and Scenario B passthrough preserve all subagent json+a2ui blocks verbatim."""
    from unittest.mock import MagicMock

    from finops_agent.callbacks import before_model_bypass
    from google.adk.agents.callback_context import CallbackContext
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types

    billing_block = (
        'Spend summary.\n```json+a2ui\n{"type": "dashboard", "data": {"mtdSpend": 42.5}}\n```'
    )
    infra_block = 'Zombie summary.\n```json+a2ui\n{"type": "recommendations", "data": []}\n```'

    # Scenario A: consolidated subagent results inside user event parts
    ev_a = MagicMock()
    ev_a.role = "user"
    ev_a.content = types.Content(
        role="user",
        parts=[
            types.Part(
                text=f"[Context: Subagent 'billing_explorer' returned result:\n{billing_block}]"
            ),
            types.Part(
                text=f"[Context: Subagent 'infrastructure_auditor' returned result:\n{infra_block}]"
            ),
        ],
    )
    ctx_a = MagicMock(spec=CallbackContext)
    ctx_a.agent_name = "root_agent"
    ctx_a.user_id = "test-user@example.com"
    ctx_a.state = {"allowed_projects": ["proj-1"]}
    ctx_a.session = MagicMock(events=[ev_a])

    resp_a = await before_model_bypass(ctx_a)
    assert isinstance(resp_a, LlmResponse)
    text_a = resp_a.content.parts[0].text
    assert billing_block in text_a
    assert infra_block in text_a

    # Scenario B: multiple subagent function_response entries in the last event
    fr_billing = MagicMock()
    fr_billing.name = "billing_explorer"
    fr_billing.response = {"task_result": billing_block}
    fr_infra = MagicMock()
    fr_infra.name = "infrastructure_auditor"
    fr_infra.response = {"output": infra_block}

    ev_b = MagicMock()
    ev_b.role = "user"
    ev_b.content = types.Content(role="user", parts=[])
    ev_b.get_function_responses.return_value = [fr_billing, fr_infra]

    ctx_b = MagicMock(spec=CallbackContext)
    ctx_b.agent_name = "root_agent"
    ctx_b.user_id = "test-user@example.com"
    ctx_b.state = {"allowed_projects": ["proj-1"]}
    ctx_b.session = MagicMock(events=[ev_b])

    resp_b = await before_model_bypass(ctx_b)
    assert isinstance(resp_b, LlmResponse)
    text_b = resp_b.content.parts[0].text
    assert billing_block in text_b
    assert infra_block in text_b


@pytest.mark.asyncio
async def test_clean_history_chained_into_bypass_preserves_a2ui_payloads():
    """Verify before_agent_clean_history -> before_model_bypass preserves single and multi-subagent json+a2ui blocks."""
    from unittest.mock import MagicMock

    from finops_agent.callbacks import before_agent_clean_history, before_model_bypass
    from google.adk.agents.callback_context import CallbackContext
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types

    billing_block = (
        'Spend summary.\n```json+a2ui\n{"type": "dashboard", "data": {"mtdSpend": 42.5}}\n```'
    )
    infra_block = 'Zombie summary.\n```json+a2ui\n{"type": "recommendations", "data": []}\n```'

    def _run_chain(
        subagent_responses: list[tuple[str, dict[str, str]]],
        include_root_fc: bool = False,
        call_ids: dict[str, str | None] | None = None,
    ) -> CallbackContext:
        user_ev = MagicMock()
        user_ev.author = "user"
        user_ev.role = "user"
        user_ev.content = types.Content(
            role="user", parts=[types.Part(text="Run a full FinOps audit.")]
        )
        user_ev.get_function_calls.return_value = []
        user_ev.get_function_responses.return_value = []

        events = [user_ev]
        fcs = []
        frs = []
        for idx, (name, payload) in enumerate(subagent_responses):
            call_id = call_ids[name] if call_ids and name in call_ids else f"call-{idx}"
            fc = MagicMock()
            fc.id = call_id
            fc.name = name
            fcs.append(fc)

            fr = MagicMock()
            fr.id = call_id
            fr.name = name
            fr.response = payload
            frs.append(fr)

        if include_root_fc:
            fc_ev = MagicMock()
            fc_ev.author = "root_agent"
            fc_ev.role = "model"
            fc_ev.content = types.Content(
                role="model",
                parts=[types.Part(text="thinking...", thought=True)],
            )
            fc_ev.get_function_calls.return_value = fcs
            fc_ev.get_function_responses.return_value = []
            events.append(fc_ev)

        resp_ev = MagicMock()
        resp_ev.author = "user"
        resp_ev.role = "user"
        resp_ev.content = types.Content(role="user", parts=[])
        resp_ev.get_function_calls.return_value = []
        resp_ev.get_function_responses.return_value = frs
        events.append(resp_ev)

        ctx = MagicMock(spec=CallbackContext)
        ctx.agent_name = "root_agent"
        ctx.user_id = "test-user@example.com"
        ctx.state = {"allowed_projects": ["proj-1"]}
        ctx.session = MagicMock(id="sess-chain", events=events)

        return ctx

    # Single subagent turn — CASE 3 must consolidate resp_ev into user_ev (1 event remaining)
    ctx_single = _run_chain([("billing_explorer", {"result": billing_block})])
    await before_agent_clean_history(ctx_single)
    assert len(ctx_single.session.events) == 1
    resp_single = await before_model_bypass(ctx_single)
    assert isinstance(resp_single, LlmResponse)
    assert billing_block in resp_single.content.parts[0].text

    # Realistic [user_ev, root_agent_fc_ev, resp_ev] sequence — consolidated FC must be stripped
    ctx_with_fc = _run_chain(
        [("billing_explorer", {"result": billing_block})],
        include_root_fc=True,
    )
    await before_agent_clean_history(ctx_with_fc)
    assert len(ctx_with_fc.session.events) == 1
    assert ctx_with_fc.session.events[0].author == "user"
    resp_with_fc = await before_model_bypass(ctx_with_fc)
    assert isinstance(resp_with_fc, LlmResponse)
    assert billing_block in resp_with_fc.content.parts[0].text

    # Fallback name-matching when call IDs are None
    ctx_no_ids = _run_chain(
        [("billing_explorer", {"result": billing_block})],
        include_root_fc=True,
        call_ids={"billing_explorer": None},
    )
    await before_agent_clean_history(ctx_no_ids)
    assert len(ctx_no_ids.session.events) == 1
    resp_no_ids = await before_model_bypass(ctx_no_ids)
    assert isinstance(resp_no_ids, LlmResponse)
    assert billing_block in resp_no_ids.content.parts[0].text

    # Multi-subagent turn (including 'output' key fallback) with root_agent FC event
    ctx_multi = _run_chain(
        [
            ("billing_explorer", {"task_result": billing_block}),
            ("infrastructure_auditor", {"output": infra_block}),
        ],
        include_root_fc=True,
    )
    await before_agent_clean_history(ctx_multi)
    assert len(ctx_multi.session.events) == 1
    resp_multi = await before_model_bypass(ctx_multi)
    assert isinstance(resp_multi, LlmResponse)
    text_multi = resp_multi.content.parts[0].text
    assert billing_block in text_multi
    assert infra_block in text_multi

    # Asymmetric ID case A: FC has an id while FR has id=None -> still pruned cleanly
    user_a = MagicMock()
    user_a.author = "user"
    user_a.role = "user"
    user_a.content = types.Content(role="user", parts=[types.Part(text="Check spend")])
    user_a.get_function_calls.return_value = []
    user_a.get_function_responses.return_value = []

    fc_with_id = MagicMock()
    fc_with_id.id = "call-1"
    fc_with_id.name = "billing_explorer"
    fc_ev_a = MagicMock()
    fc_ev_a.author = "root_agent"
    fc_ev_a.role = "model"
    fc_ev_a.content = types.Content(role="model", parts=[])
    fc_ev_a.get_function_calls.return_value = [fc_with_id]
    fc_ev_a.get_function_responses.return_value = []

    fr_without_id = MagicMock()
    fr_without_id.id = None
    fr_without_id.name = "billing_explorer"
    fr_without_id.response = {"result": billing_block}
    resp_ev_a = MagicMock()
    resp_ev_a.author = "user"
    resp_ev_a.role = "user"
    resp_ev_a.content = types.Content(role="user", parts=[])
    resp_ev_a.get_function_calls.return_value = []
    resp_ev_a.get_function_responses.return_value = [fr_without_id]

    ctx_asym_a = MagicMock(spec=CallbackContext)
    ctx_asym_a.agent_name = "root_agent"
    ctx_asym_a.user_id = "test-user@example.com"
    ctx_asym_a.state = {"allowed_projects": ["proj-1"]}
    ctx_asym_a.session = MagicMock(id="sess-asym-a", events=[user_a, fc_ev_a, resp_ev_a])
    await before_agent_clean_history(ctx_asym_a)
    assert len(ctx_asym_a.session.events) == 1
    assert ctx_asym_a.session.events[0].author == "user"

    # Asymmetric ID case B: FR has id="call-1"; unrelated un-ID'd FC with same name MUST stay
    unrelated_fc = MagicMock()
    unrelated_fc.id = None
    unrelated_fc.name = "billing_explorer"
    fc_ev_b = MagicMock()
    fc_ev_b.author = "root_agent"
    fc_ev_b.role = "model"
    fc_ev_b.content = types.Content(role="model", parts=[])
    fc_ev_b.get_function_calls.return_value = [unrelated_fc]
    fc_ev_b.get_function_responses.return_value = []

    fr_with_id = MagicMock()
    fr_with_id.id = "call-1"
    fr_with_id.name = "billing_explorer"
    fr_with_id.response = {"result": billing_block}
    resp_ev_b = MagicMock()
    resp_ev_b.author = "user"
    resp_ev_b.role = "user"
    resp_ev_b.content = types.Content(role="user", parts=[])
    resp_ev_b.get_function_calls.return_value = []
    resp_ev_b.get_function_responses.return_value = [fr_with_id]

    ctx_asym_b = MagicMock(spec=CallbackContext)
    ctx_asym_b.agent_name = "root_agent"
    ctx_asym_b.user_id = "test-user@example.com"
    ctx_asym_b.state = {"allowed_projects": ["proj-1"]}
    ctx_asym_b.session = MagicMock(id="sess-asym-b", events=[user_a, fc_ev_b, resp_ev_b])
    await before_agent_clean_history(ctx_asym_b)
    assert len(ctx_asym_b.session.events) == 2
    assert ctx_asym_b.session.events[1] is fc_ev_b


@pytest.mark.asyncio
async def test_before_model_bypass_deterministic_inbound_fastpath():
    """Verify known 1-click UI prompts bypass the inbound root_agent LLM call directly."""
    from unittest.mock import MagicMock

    from finops_agent.callbacks import _match_deterministic_inbound_route, before_model_bypass
    from google.adk.agents.callback_context import CallbackContext
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types

    cases = [
        (
            "Why did our costs spike on 2026-12-20? Run spend forensics across SKU/hourly deltas and matching telemetry.",
            "root_cause_analyst",
        ),
        (
            "Identify and analyze the recent cost anomalies and explain what caused them.",
            "root_cause_analyst",
        ),
        (
            "Break down our Gemini, AI, and Cloud Run spend over the last 7 days by token category, revision, and labels.",
            "root_cause_analyst",
        ),
        (
            "Break down our Gemini and AI spend over the last 7 days by token category, model tier, and labels.",
            "root_cause_analyst",
        ),
        (
            "Break down our Cloud Run and Serverless spend over the last 7 days by revision, deployments, and idle capacity.",
            "root_cause_analyst",
        ),
        (
            "Run a 3-month cost forecast and explain any projected anomalies.",
            "billing_explorer",
        ),
        (
            "Query our BigQuery billing export to show top spend drivers and service utilization over the last 30 days.",
            "billing_explorer",
        ),
        ("Show my top 3 cost drivers", "billing_explorer"),
        ("What budget alerts have triggered recently?", "billing_explorer"),
        (
            "Run a Cloud Asset Inventory scan across all projects to detect zombie resources, unattached persistent disks, and unused storage.",
            "infrastructure_auditor",
        ),
        (
            "Recommend concrete cost optimisations, rightsizing, and spend controls for our top cost drivers.",
            "cloud_advisor",
        ),
        (
            "Assess the alignment of our top cost-driving services against Google Cloud architectural best practices and cost optimization guidelines.",
            "knowledge_assistant",
        ),
    ]

    for query, expected_agent in cases:
        assert _match_deterministic_inbound_route(query) == expected_agent

        ev = MagicMock()
        ev.author = "user"
        ev.role = "user"
        ev.content = types.Content(role="user", parts=[types.Part(text=query)])
        ev.get_function_calls.return_value = []
        ev.get_function_responses.return_value = []

        ctx = MagicMock(spec=CallbackContext)
        ctx.agent_name = "root_agent"
        ctx.user_id = "test-user@example.com"
        ctx.state = {"allowed_projects": ["proj-1"]}
        ctx.session = MagicMock(id="sess-fastpath", events=[ev])

        resp = await before_model_bypass(ctx)
        assert isinstance(resp, LlmResponse)
        fc = resp.content.parts[0].function_call
        assert fc is not None
        assert (fc.id or "").startswith("fastpath_")
        assert fc.name == expected_agent
        assert fc.args == {"request": query}

    # Free-form, multi-domain markers, and multi-route collisions fall through to root_agent LLM routing
    assert _match_deterministic_inbound_route("Can you explain how billing exports work?") is None
    assert (
        _match_deterministic_inbound_route(
            "Run a full audit including why did our costs spike and zombie resources."
        )
        is None
    )
    assert (
        _match_deterministic_inbound_route(
            "Show my top 3 cost drivers and run a Cloud Asset Inventory scan across all projects to detect zombie resources."
        )
        is None
    )
    assert _match_deterministic_inbound_route("Audit my budget alert setup and API keys") is None
    assert (
        _match_deterministic_inbound_route("What budget alerts have triggered recently?")
        == "billing_explorer"
    )

    # Empty/whitespace consolidated subagent results must NOT fall through and re-dispatch
    empty_consolidated_ev = MagicMock()
    empty_consolidated_ev.author = "user"
    empty_consolidated_ev.role = "user"
    empty_consolidated_ev.content = types.Content(
        role="user",
        parts=[
            types.Part(
                text=(
                    "Why did our costs spike? "
                    "[Context: Subagent 'root_cause_analyst' returned result:\n   ]"
                )
            )
        ],
    )
    empty_consolidated_ev.get_function_calls.return_value = []
    empty_consolidated_ev.get_function_responses.return_value = []
    ctx_empty_return = MagicMock(spec=CallbackContext)
    ctx_empty_return.agent_name = "root_agent"
    ctx_empty_return.user_id = "test-user@example.com"
    ctx_empty_return.state = {"allowed_projects": ["proj-1"]}
    ctx_empty_return.session = MagicMock(id="sess-empty-return", events=[empty_consolidated_ev])
    assert await before_model_bypass(ctx_empty_return) is None

    # Return-trip subagent results still take precedence over inbound fast-path
    consolidated_ev = MagicMock()
    consolidated_ev.author = "user"
    consolidated_ev.role = "user"
    consolidated_ev.content = types.Content(
        role="user",
        parts=[
            types.Part(
                text=(
                    "Why did our costs spike? "
                    "[Context: Subagent 'root_cause_analyst' returned result:\nDone.]"
                )
            )
        ],
    )
    consolidated_ev.get_function_calls.return_value = []
    consolidated_ev.get_function_responses.return_value = []
    ctx_return = MagicMock(spec=CallbackContext)
    ctx_return.agent_name = "root_agent"
    ctx_return.user_id = "test-user@example.com"
    ctx_return.state = {"allowed_projects": ["proj-1"]}
    ctx_return.session = MagicMock(id="sess-return", events=[consolidated_ev])
    resp_return = await before_model_bypass(ctx_return)
    assert isinstance(resp_return, LlmResponse)
    assert resp_return.content.parts[0].function_call is None
    assert "Done." in resp_return.content.parts[0].text


@pytest.mark.asyncio
async def test_inbound_fastpath_executes_task_and_single_turn_subagents_via_adk_runner():
    """Verify fast-path FunctionCall dispatches real mode='task' and mode='single_turn' subagents in ADK Runner."""
    from collections.abc import AsyncGenerator

    from finops_agent.callbacks import before_agent_clean_history, before_model_bypass
    from google.adk.agents import Agent
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_request import LlmRequest
    from google.adk.models.llm_response import LlmResponse
    from google.adk.runners import InMemoryRunner
    from google.genai import types

    class _FailIfCalledLlm(BaseLlm):
        model: str = "fail-if-called"

        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse, None]:
            raise AssertionError("root_agent LLM must not be called on deterministic fast-path")
            yield  # pragma: no cover

    def _canned_subagent_cb(reply_text: str):
        async def _cb(callback_context, llm_request):
            return LlmResponse(
                content=types.Content(role="model", parts=[types.Part(text=reply_text)])
            )

        return _cb

    rca_reply = "RCA_TASK_RESULT: Spike caused by Gemini Helium volume."
    ka_reply = "KA_SINGLE_TURN_RESULT: Apply context caching per GCP docs."

    rca = Agent(
        name="root_cause_analyst",
        model=_FailIfCalledLlm(),
        description="Analyses cost spikes.",
        instruction="Analyse spikes.",
        mode="task",
        before_model_callback=_canned_subagent_cb(rca_reply),
    )
    ka = Agent(
        name="knowledge_assistant",
        model=_FailIfCalledLlm(),
        description="Answers best-practice questions.",
        instruction="Answer best practices.",
        mode="single_turn",
        before_model_callback=_canned_subagent_cb(ka_reply),
    )
    coordinator = Agent(
        name="root_agent",
        model=_FailIfCalledLlm(),
        instruction="Delegate.",
        sub_agents=[rca, ka],
        before_agent_callback=[before_agent_clean_history],
        before_model_callback=before_model_bypass,
    )

    runner = InMemoryRunner(agent=coordinator, app_name="test_fastpath_app")
    for prompt, expected in (
        (
            "Why did our costs spike on 2026-12-20? Run spend forensics across SKU/hourly deltas.",
            rca_reply,
        ),
        (
            "Assess the alignment of our top cost-driving services against Google Cloud architectural best practices.",
            ka_reply,
        ),
    ):
        session = await runner.session_service.create_session(
            app_name="test_fastpath_app",
            user_id="test-user@example.com",
            state={"allowed_projects": ["proj-1"]},
        )
        texts: list[str] = []
        async for ev in runner.run_async(
            user_id="test-user@example.com",
            session_id=session.id,
            new_message=types.Content(role="user", parts=[types.Part(text=prompt)]),
        ):
            if ev.content and ev.content.parts:
                for p in ev.content.parts:
                    if p.text:
                        texts.append(p.text)
        assert any(expected in t for t in texts), f"Expected {expected!r} in {texts!r}"


@pytest.mark.asyncio
async def test_before_model_bypass_fastpath_skips_trailing_state_events_and_uses_user_content():
    """Verify Scenario C works with Agent Runtime trailing state-delta events and empty events."""
    from unittest.mock import MagicMock

    from finops_agent.callbacks import before_model_bypass
    from google.adk.agents.callback_context import CallbackContext
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types

    spike_prompt = (
        "Why did our costs spike on 2026-12-20? Run spend forensics across SKU/hourly deltas."
    )

    def _make_state_ev():
        ev = MagicMock()
        ev.author = "root_agent"
        ev.role = "model"
        ev.content = None
        ev.get_function_calls.return_value = []
        ev.get_function_responses.return_value = []
        return ev

    # 1. Trailing content-less state-delta event after user event -> still fast-paths
    user_ev = MagicMock()
    user_ev.author = "user"
    user_ev.role = "user"
    user_ev.content = types.Content(role="user", parts=[types.Part(text=spike_prompt)])
    user_ev.get_function_calls.return_value = []
    user_ev.get_function_responses.return_value = []

    ctx_state = MagicMock(spec=CallbackContext)
    ctx_state.agent_name = "root_agent"
    ctx_state.user_id = "test-user@example.com"
    ctx_state.state = {"allowed_projects": ["proj-1"]}
    ctx_state.user_content = None
    ctx_state.session = MagicMock(id="sess-state", events=[user_ev, _make_state_ev()])

    resp_state = await before_model_bypass(ctx_state)
    assert isinstance(resp_state, LlmResponse)
    assert resp_state.content.parts[0].function_call.name == "root_cause_analyst"
    assert resp_state.content.parts[0].function_call.args == {"request": spike_prompt}

    # 2. Empty events list with ctx.user_content populated -> still fast-paths
    ctx_empty = MagicMock(spec=CallbackContext)
    ctx_empty.agent_name = "root_agent"
    ctx_empty.user_id = "test-user@example.com"
    ctx_empty.state = {"allowed_projects": ["proj-1"]}
    ctx_empty.user_content = types.Content(role="user", parts=[types.Part(text=spike_prompt)])
    ctx_empty.session = MagicMock(id="sess-empty", events=[])

    resp_empty = await before_model_bypass(ctx_empty)
    assert isinstance(resp_empty, LlmResponse)
    assert resp_empty.content.parts[0].function_call.name == "root_cause_analyst"

    # 3. Trailing state-delta event after a model event -> must NOT fast-path
    model_ev = MagicMock()
    model_ev.author = "root_agent"
    model_ev.role = "model"
    model_ev.content = types.Content(role="model", parts=[types.Part(text="Already answered.")])
    model_ev.get_function_calls.return_value = []
    model_ev.get_function_responses.return_value = []

    ctx_after_model = MagicMock(spec=CallbackContext)
    ctx_after_model.agent_name = "root_agent"
    ctx_after_model.user_id = "test-user@example.com"
    ctx_after_model.state = {"allowed_projects": ["proj-1"]}
    ctx_after_model.user_content = types.Content(role="user", parts=[types.Part(text=spike_prompt)])
    ctx_after_model.session = MagicMock(
        id="sess-after-model", events=[user_ev, model_ev, _make_state_ev()]
    )
    assert await before_model_bypass(ctx_after_model) is None

    # 4. Trailing state-delta event after empty consolidated subagent event -> must NOT re-dispatch
    empty_cons_ev = MagicMock()
    empty_cons_ev.author = "user"
    empty_cons_ev.role = "user"
    empty_cons_ev.content = types.Content(
        role="user",
        parts=[
            types.Part(
                text=f"{spike_prompt} [Context: Subagent 'root_cause_analyst' returned result:\n   ]"
            )
        ],
    )
    empty_cons_ev.get_function_calls.return_value = []
    empty_cons_ev.get_function_responses.return_value = []

    ctx_after_cons = MagicMock(spec=CallbackContext)
    ctx_after_cons.agent_name = "root_agent"
    ctx_after_cons.user_id = "test-user@example.com"
    ctx_after_cons.state = {"allowed_projects": ["proj-1"]}
    ctx_after_cons.user_content = types.Content(role="user", parts=[types.Part(text=spike_prompt)])
    ctx_after_cons.session = MagicMock(
        id="sess-after-cons", events=[empty_cons_ev, _make_state_ev()]
    )
    assert await before_model_bypass(ctx_after_cons) is None


@pytest.mark.asyncio
async def test_before_model_bypass_scenarios_a_and_b_skip_trailing_state_events():
    """Verify Scenario A and Scenario B return-trip bypasses still fire past trailing state-delta events."""
    from unittest.mock import MagicMock

    from finops_agent.callbacks import before_model_bypass
    from google.adk.agents.callback_context import CallbackContext
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types

    def _make_state_ev():
        ev = MagicMock()
        ev.author = "root_agent"
        ev.role = "model"
        ev.content = None
        ev.get_function_calls.return_value = []
        ev.get_function_responses.return_value = []
        return ev

    # Scenario A: consolidated subagent result followed by content-less state-delta event
    cons_ev = MagicMock()
    cons_ev.author = "user"
    cons_ev.role = "user"
    cons_ev.content = types.Content(
        role="user",
        parts=[
            types.Part(
                text="[Context: Subagent 'root_cause_analyst' returned result:\nSpike report A]"
            )
        ],
    )
    cons_ev.get_function_calls.return_value = []
    cons_ev.get_function_responses.return_value = []

    ctx_a = MagicMock(spec=CallbackContext)
    ctx_a.agent_name = "root_agent"
    ctx_a.user_id = "test-user@example.com"
    ctx_a.state = {"allowed_projects": ["proj-1"]}
    ctx_a.session = MagicMock(id="sess-a", events=[cons_ev, _make_state_ev()])

    resp_a = await before_model_bypass(ctx_a)
    assert isinstance(resp_a, LlmResponse)
    assert resp_a.content is not None
    assert "Spike report A" in resp_a.content.parts[0].text

    # Scenario B: function_response from subagent followed by content-less state-delta event
    fr_part = types.Part(
        function_response=types.FunctionResponse(
            name="root_cause_analyst", response={"result": "Spike report B"}
        )
    )
    fr_ev = MagicMock()
    fr_ev.author = "user"
    fr_ev.role = "user"
    fr_ev.content = types.Content(role="user", parts=[fr_part])
    fr_ev.get_function_calls.return_value = []
    fr_ev.get_function_responses.return_value = [fr_part.function_response]

    ctx_b = MagicMock(spec=CallbackContext)
    ctx_b.agent_name = "root_agent"
    ctx_b.user_id = "test-user@example.com"
    ctx_b.state = {"allowed_projects": ["proj-1"]}
    ctx_b.session = MagicMock(id="sess-b", events=[fr_ev, _make_state_ev()])

    resp_b = await before_model_bypass(ctx_b)
    assert isinstance(resp_b, LlmResponse)
    assert resp_b.content is not None
    assert "Spike report B" in resp_b.content.parts[0].text
