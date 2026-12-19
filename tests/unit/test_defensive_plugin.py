from unittest.mock import MagicMock

import pytest
from finops_agent.agent import DefensiveToolErrorPlugin, before_model_bypass
from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_response import LlmResponse
from google.adk.sessions.state import State
from google.adk.tools import BaseTool, ToolContext


@pytest.mark.asyncio
async def test_defensive_tool_error_plugin():
    """Verify that DefensiveToolErrorPlugin intercepts tool exceptions and saves them to state."""
    plugin = DefensiveToolErrorPlugin()
    tool = MagicMock(spec=BaseTool)
    tool.name = "test_tool"

    # Setup ToolContext mock with state dictionary
    tool_context = MagicMock(spec=ToolContext)
    tool_context.state = {}

    error = ValueError("Database connection failed")

    # Call the plugin's error callback
    result = await plugin.on_tool_error_callback(
        tool=tool,
        tool_args={"arg1": "val1"},
        tool_context=tool_context,
        error=error,
    )

    # Assertions
    assert result == {"error": "Database connection failed"}
    assert "last_tool_error" in tool_context.state
    assert tool_context.state["last_tool_error"] == {
        "tool": "test_tool",
        "error": "Database connection failed",
    }


@pytest.mark.asyncio
async def test_before_model_bypass_cached_response():
    """Verify that before_model_bypass immediately returns cached response if present."""
    callback_context = MagicMock(spec=CallbackContext)
    callback_context.state = {"cached_agent_response": "Hello cached world!"}
    callback_context.user_id = "test-user@example.com"

    response = await before_model_bypass(callback_context)

    assert isinstance(response, LlmResponse)
    assert response.content.parts[0].text == "Hello cached world!"


@pytest.mark.asyncio
async def test_before_model_bypass_unauthenticated():
    """Verify that before_model_bypass halts with access denied if user_id is missing."""
    callback_context = MagicMock(spec=CallbackContext)
    callback_context.state = {}
    callback_context.user_id = None

    response = await before_model_bypass(callback_context)

    assert isinstance(response, LlmResponse)
    assert "Access Denied" in response.content.parts[0].text
    assert "Unauthenticated request" in response.content.parts[0].text


@pytest.mark.asyncio
async def test_before_model_bypass_unauthorized_zero_projects():
    """Verify that before_model_bypass halts with access denied if user has 0 allowed projects."""
    callback_context = MagicMock(spec=CallbackContext)
    callback_context.state = {"allowed_projects": []}
    callback_context.user_id = "test-user@example.com"

    response = await before_model_bypass(callback_context)

    assert isinstance(response, LlmResponse)
    assert "Access Denied" in response.content.parts[0].text
    assert "does not have access to any GCP projects" in response.content.parts[0].text


@pytest.mark.asyncio
async def test_before_model_bypass_tool_error():
    """Verify that before_model_bypass halts with error message if last_tool_error is in state."""
    callback_context = MagicMock(spec=CallbackContext)
    callback_context.agent_name = "root_agent"
    callback_context.state = State(
        {
            "allowed_projects": ["proj-1"],
            "last_tool_error": {
                "tool": "execute_cached_bigquery_sql",
                "error": "400 Unrecognized name: _PARTITIONTIME",
            },
        },
        {},
    )
    callback_context.user_id = "test-user@example.com"

    response = await before_model_bypass(callback_context)

    assert isinstance(response, LlmResponse)
    assert "Cost Analysis Execution Error" in response.content.parts[0].text
    assert "execute_cached_bigquery_sql" in response.content.parts[0].text
    assert "400 Unrecognized name: _PARTITIONTIME" in response.content.parts[0].text

    # Verify it cleared the error from ADK State (None) to prevent infinite halts on next interactions
    assert callback_context.state.get("last_tool_error") is None


@pytest.mark.asyncio
async def test_before_model_bypass_no_interrupt():
    """Verify that before_model_bypass returns None (no bypass) if all conditions are healthy."""
    callback_context = MagicMock(spec=CallbackContext)
    callback_context.state = {"allowed_projects": ["proj-1"]}
    callback_context.user_id = "test-user@example.com"

    response = await before_model_bypass(callback_context)

    assert response is None


@pytest.mark.asyncio
async def test_before_model_bypass_auth_precedes_cache():
    """Verify auth and project-scoping checks run before returning cached responses."""
    # Missing user_id with cached response present
    unauth_ctx = MagicMock(spec=CallbackContext)
    unauth_ctx.state = {"cached_agent_response": "Secret cached data"}
    unauth_ctx.user_id = None

    unauth_resp = await before_model_bypass(unauth_ctx)
    assert isinstance(unauth_resp, LlmResponse)
    assert "Access Denied" in unauth_resp.content.parts[0].text
    assert "Secret cached data" not in unauth_resp.content.parts[0].text

    # Zero allowed projects with cached response present
    zero_proj_ctx = MagicMock(spec=CallbackContext)
    zero_proj_ctx.state = {
        "allowed_projects": [],
        "cached_agent_response": "Secret cached data",
    }
    zero_proj_ctx.user_id = "no-projects@example.com"

    zero_proj_resp = await before_model_bypass(zero_proj_ctx)
    assert isinstance(zero_proj_resp, LlmResponse)
    assert "Access Denied" in zero_proj_resp.content.parts[0].text
    assert "Secret cached data" not in zero_proj_resp.content.parts[0].text


@pytest.mark.asyncio
async def test_before_tool_check_limit_degrades_gracefully():
    """Verify before_tool_check_limit returns an error dict and triggers graceful halt instead of raising."""
    from finops_agent.callbacks import before_tool_check_limit
    from finops_agent.config import settings

    tool = MagicMock(spec=BaseTool)
    tool.name = "execute_cached_bigquery_sql"
    tool_context = MagicMock(spec=ToolContext)
    tool_context.state = {"_turn_tool_call_count": settings.max_tool_calls_per_turn - 1}

    # Final allowed call returns None
    assert before_tool_check_limit(tool, {"sql": "SELECT 1"}, tool_context) is None

    # Next call exceeds limit and degrades gracefully without raising RuntimeError
    limit_result = before_tool_check_limit(tool, {"sql": "SELECT 2"}, tool_context)
    assert isinstance(limit_result, dict)
    assert "error" in limit_result
    assert "last_tool_error" in tool_context.state
    assert tool_context.state["last_tool_error"]["tool"] == "execute_cached_bigquery_sql"

    callback_context = MagicMock(spec=CallbackContext)
    callback_context.state = {
        "allowed_projects": ["proj-1"],
        "last_tool_error": tool_context.state["last_tool_error"],
    }
    callback_context.user_id = "test-user@example.com"

    bypass_resp = await before_model_bypass(callback_context)
    assert isinstance(bypass_resp, LlmResponse)
    assert "Cost Analysis Execution Error" in bypass_resp.content.parts[0].text


@pytest.mark.asyncio
async def test_defensive_tool_error_plugin_detect_anomalies_returns_dict():
    """Verify detect_anomalies error fallback returns a dict matching the callback signature."""
    plugin = DefensiveToolErrorPlugin()
    tool = MagicMock(spec=BaseTool)
    tool.name = "detect_anomalies"
    tool_context = MagicMock(spec=ToolContext)
    tool_context.state = {}

    result = await plugin.on_tool_error_callback(
        tool=tool,
        tool_args={},
        tool_context=tool_context,
        error=ValueError("Forecast model unavailable"),
    )

    assert isinstance(result, dict)
    assert result == {"anomalies": []}
    assert "last_tool_error" not in tool_context.state


@pytest.mark.asyncio
async def test_defensive_tool_error_plugin_before_tool_enforces_limit_globally():
    """Verify DefensiveToolErrorPlugin.before_tool_callback enforces max_tool_calls_per_turn across all agents."""
    from finops_agent.config import settings

    plugin = DefensiveToolErrorPlugin()
    tool = MagicMock(spec=BaseTool)
    tool.name = "execute_cached_bigquery_sql"
    tool_context = MagicMock(spec=ToolContext)
    tool_context.state = {"_turn_tool_call_count": settings.max_tool_calls_per_turn}

    result = await plugin.before_tool_callback(
        tool=tool,
        tool_args={"sql": "SELECT 1"},
        tool_context=tool_context,
    )

    assert isinstance(result, dict)
    assert "error" in result
    assert tool_context.state["last_tool_error"]["tool"] == "execute_cached_bigquery_sql"


@pytest.mark.asyncio
async def test_defensive_tool_error_plugin_before_model_halts_subagent_on_tool_error():
    """Verify DefensiveToolErrorPlugin.before_model_callback halts subagents cleanly when last_tool_error is set."""
    plugin = DefensiveToolErrorPlugin()
    ctx = MagicMock(spec=CallbackContext)
    ctx.agent_name = "billing_explorer"
    ctx.state = State(
        {
            "last_tool_error": {
                "tool": "execute_cached_bigquery_sql",
                "error": "Defensive stop: tool call count exceeded limit of 25 in a single turn.",
            }
        },
        {},
    )

    resp = await plugin.before_model_callback(callback_context=ctx, llm_request=MagicMock())
    assert isinstance(resp, LlmResponse)
    assert "Cost Analysis Execution Error" in resp.content.parts[0].text
    assert ctx.state.get("last_tool_error") is None


def test_before_tool_check_limit_exempts_finish_task():
    """Verify finish_task is exempted from max_tool_calls_per_turn so subagents can terminate cleanly."""
    from finops_agent.callbacks import before_tool_check_limit
    from finops_agent.config import settings

    tool = MagicMock(spec=BaseTool)
    tool.name = "finish_task"
    tool_context = MagicMock(spec=ToolContext)
    tool_context.state = {"_turn_tool_call_count": settings.max_tool_calls_per_turn + 5}

    assert before_tool_check_limit(tool, {"result": "done"}, tool_context) is None
    assert "last_tool_error" not in tool_context.state


@pytest.mark.asyncio
async def test_before_agent_reset_tool_call_counter_preserves_count_mid_turn():
    """Verify tool call counter resets on new user turns but is preserved across mid-turn tool responses."""
    from finops_agent.callbacks import before_agent_reset_tool_call_counter
    from google.genai import types

    # Mid-turn subagent handback event (role="user" with function_response)
    fr_ev = MagicMock()
    fr_ev.role = "user"
    fr_ev.content = types.Content(role="user", parts=[])
    fr_ev.get_function_responses.return_value = [MagicMock(name="billing_explorer")]

    ctx_mid = MagicMock(spec=CallbackContext)
    ctx_mid.state = {"_turn_tool_call_count": 7}
    ctx_mid.session = MagicMock(events=[fr_ev])

    await before_agent_reset_tool_call_counter(ctx_mid)
    assert ctx_mid.state["_turn_tool_call_count"] == 7

    # Fresh user prompt event (no function_response)
    user_ev = MagicMock()
    user_ev.role = "user"
    user_ev.content = types.Content(role="user", parts=[types.Part(text="New question")])
    user_ev.get_function_responses.return_value = []

    ctx_new = MagicMock(spec=CallbackContext)
    ctx_new.state = {"_turn_tool_call_count": 7}
    ctx_new.session = MagicMock(events=[user_ev])

    await before_agent_reset_tool_call_counter(ctx_new)
    assert ctx_new.state["_turn_tool_call_count"] == 0


@pytest.mark.asyncio
async def test_root_agent_callback_order_preserves_counter_during_history_cleanup():
    """Verify reset_tool_call_counter runs before clean_history so mid-turn counts survive CASE 3 consolidation."""
    from finops_agent.agent import root_agent
    from finops_agent.callbacks import (
        before_agent_clean_history,
        before_agent_reset_tool_call_counter,
    )
    from google.genai import types

    callbacks = root_agent.before_agent_callback
    assert isinstance(callbacks, list)
    assert callbacks.index(before_agent_reset_tool_call_counter) < callbacks.index(
        before_agent_clean_history
    )

    user_ev = MagicMock()
    user_ev.author = "user"
    user_ev.role = "user"
    user_ev.content = types.Content(role="user", parts=[types.Part(text="Show monthly spend")])
    user_ev.get_function_responses.return_value = []
    user_ev.get_function_calls.return_value = []

    subagent_fr = MagicMock()
    subagent_fr.name = "billing_explorer"
    subagent_fr.response = {"result": "Total spend: £100"}
    resp_ev = MagicMock()
    resp_ev.author = "billing_explorer"
    resp_ev.role = "user"
    resp_ev.content = types.Content(role="user", parts=[])
    resp_ev.get_function_responses.return_value = [subagent_fr]
    resp_ev.get_function_calls.return_value = []

    ctx = MagicMock(spec=CallbackContext)
    ctx.state = State({"_turn_tool_call_count": 7}, {})
    ctx.session = MagicMock(id="sess-order", events=[user_ev, resp_ev])

    for cb in callbacks[:2]:
        await cb(ctx)

    assert ctx.state["_turn_tool_call_count"] == 7
    assert len(ctx.session.events) == 1
    assert "Total spend: £100" in ctx.session.events[0].content.parts[-1].text
