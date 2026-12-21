"""
Description: Unit tests for the GenAI Semantic Caching engine.
Why: Ensures high reliability, semantic accuracy, tenant isolation, and thread-safe caching operations.
How: Uses `pytest` and mocks the Google GenAI client to verify hit/miss, isolation, error handling, and saving workflows.
"""

import time
from unittest.mock import MagicMock, patch

import pytest
from finops_agent.callbacks import (
    _AGENT_QUERY_CACHE,
    after_agent_save_cache,
    before_agent_cache_lookup,
)
from google.adk.agents.callback_context import CallbackContext
from google.adk.events.event import Event
from google.adk.sessions.state import State
from google.genai.types import Content, Part


@pytest.fixture(autouse=True)
def clean_cache():
    """Ensure the agent query cache is clean before and after each test."""
    _AGENT_QUERY_CACHE.clear()
    yield
    _AGENT_QUERY_CACHE.clear()


def _make_ctx(
    user_query: str,
    user_id: str | None = "user-a@example.com",
    allowed_projects: list[str] | None = None,
    model_response: str | None = None,
) -> MagicMock:
    events = []
    mock_user_event = MagicMock(spec=Event)
    mock_user_event.role = "user"
    mock_user_event.content = Content(role="user", parts=[Part(text=user_query)])
    mock_user_event.get_function_responses.return_value = []
    events.append(mock_user_event)

    if model_response is not None:
        mock_model_event = MagicMock(spec=Event)
        mock_model_event.role = "model"
        mock_model_event.content = Content(role="model", parts=[Part(text=model_response)])
        mock_model_event.get_function_responses.return_value = []
        events.append(mock_model_event)

    mock_session = MagicMock()
    mock_session.events = events

    ctx = MagicMock(spec=CallbackContext)
    ctx.session = mock_session
    ctx.user_id = user_id
    ctx.state = {"allowed_projects": ["proj-1"] if allowed_projects is None else allowed_projects}
    return ctx


@pytest.mark.asyncio
async def test_semantic_cache_hit():
    """Verify that a semantically equivalent query triggers a cache hit for the same user/scope."""
    save_ctx = _make_ctx(
        "what is the billing trend?",
        user_id="user-a@example.com",
        allowed_projects=["proj-1"],
        model_response="Cached response text",
    )
    await after_agent_save_cache(save_ctx)

    ctx = _make_ctx(
        "tell me the billing trend",
        user_id="user-a@example.com",
        allowed_projects=["proj-1"],
    )

    mock_response = MagicMock()
    mock_response.output_text = "what is the billing trend?"

    mock_client = MagicMock()
    mock_client.interactions.create.return_value = mock_response

    with patch("finops_agent.agent.genai_client", mock_client):
        await before_agent_cache_lookup(ctx)

        mock_client.interactions.create.assert_called_once()
        assert mock_client.interactions.create.call_args.kwargs["store"] is False
        assert ctx.state.get("cached_agent_response") == "Cached response text"


@pytest.mark.asyncio
async def test_semantic_cache_miss():
    """Verify that a cache miss does not populate bypassed state."""
    save_ctx = _make_ctx(
        "what is the billing trend?",
        user_id="user-a@example.com",
        allowed_projects=["proj-1"],
        model_response="Cached response text",
    )
    await after_agent_save_cache(save_ctx)

    ctx = _make_ctx(
        "show me zombie disks",
        user_id="user-a@example.com",
        allowed_projects=["proj-1"],
    )

    mock_response = MagicMock()
    mock_response.output_text = "NONE"

    mock_client = MagicMock()
    mock_client.interactions.create.return_value = mock_response

    with patch("finops_agent.agent.genai_client", mock_client):
        await before_agent_cache_lookup(ctx)

        assert "cached_agent_response" not in ctx.state


@pytest.mark.asyncio
async def test_after_agent_save_cache():
    """Verify that a successful turn saves its user query and model text under a scoped cache key."""
    ctx = _make_ctx(
        "test query",
        user_id="user-a@example.com",
        allowed_projects=["proj-1"],
        model_response="test response",
    )

    await after_agent_save_cache(ctx)

    matching_keys = [k for k in _AGENT_QUERY_CACHE if k.endswith("::test query")]
    assert len(matching_keys) == 1
    expiry, response_text = _AGENT_QUERY_CACHE[matching_keys[0]]
    assert response_text == "test response"
    assert expiry > time.time()


@pytest.mark.asyncio
async def test_fast_local_cache_hit():
    """Verify that an exact case-insensitive query bypasses the fast LLM call and hits cache directly."""
    save_ctx = _make_ctx(
        "What is the billing trend?",
        user_id="user-a@example.com",
        allowed_projects=["proj-1"],
        model_response="Cached response text",
    )
    await after_agent_save_cache(save_ctx)

    ctx = _make_ctx(
        "  what is the billing trend?  ",
        user_id="user-a@example.com",
        allowed_projects=["proj-1"],
    )

    mock_client = MagicMock()

    with patch("finops_agent.agent.genai_client", mock_client):
        await before_agent_cache_lookup(ctx)

        mock_client.interactions.create.assert_not_called()
        assert ctx.state.get("cached_agent_response") == "Cached response text"


@pytest.mark.asyncio
async def test_semantic_cache_isolated_across_users():
    """Verify cached responses are never shared across different users or project scopes."""
    save_ctx = _make_ctx(
        "what is our total spend?",
        user_id="user-a@example.com",
        allowed_projects=["proj-secret"],
        model_response="Secret spend for User A",
    )
    await after_agent_save_cache(save_ctx)

    # Different user
    ctx_other_user = _make_ctx(
        "what is our total spend?",
        user_id="user-b@example.com",
        allowed_projects=["proj-secret"],
    )
    # Same user, different project scope
    ctx_other_scope = _make_ctx(
        "what is our total spend?",
        user_id="user-a@example.com",
        allowed_projects=["proj-other"],
    )

    mock_client = MagicMock()
    with patch("finops_agent.agent.genai_client", mock_client):
        await before_agent_cache_lookup(ctx_other_user)
        await before_agent_cache_lookup(ctx_other_scope)

        mock_client.interactions.create.assert_not_called()
        assert "cached_agent_response" not in ctx_other_user.state
        assert "cached_agent_response" not in ctx_other_scope.state


@pytest.mark.asyncio
async def test_semantic_cache_skips_unauthenticated_and_zero_projects():
    """Verify cache lookup and save are skipped when user_id is missing or allowed_projects is empty."""
    unauth_ctx = _make_ctx("hello", user_id=None, allowed_projects=["proj-1"], model_response="hi")
    zero_proj_ctx = _make_ctx(
        "hello", user_id="user-a@example.com", allowed_projects=[], model_response="hi"
    )

    await after_agent_save_cache(unauth_ctx)
    await after_agent_save_cache(zero_proj_ctx)
    assert len(_AGENT_QUERY_CACHE) == 0

    mock_client = MagicMock()
    with patch("finops_agent.agent.genai_client", mock_client):
        await before_agent_cache_lookup(unauth_ctx)
        await before_agent_cache_lookup(zero_proj_ctx)
        mock_client.interactions.create.assert_not_called()


@pytest.mark.asyncio
async def test_semantic_cache_handles_llm_exception_gracefully():
    """Verify LLM exceptions during semantic cache lookup do not crash the runner."""
    save_ctx = _make_ctx(
        "what is the billing trend?",
        user_id="user-a@example.com",
        allowed_projects=["proj-1"],
        model_response="Cached response text",
    )
    await after_agent_save_cache(save_ctx)

    ctx = _make_ctx(
        "tell me about spend trends",
        user_id="user-a@example.com",
        allowed_projects=["proj-1"],
    )

    mock_client = MagicMock()
    mock_client.interactions.create.side_effect = RuntimeError("API unavailable")

    with patch("finops_agent.agent.genai_client", mock_client):
        await before_agent_cache_lookup(ctx)

    assert "cached_agent_response" not in ctx.state


@pytest.mark.asyncio
async def test_semantic_cache_purges_expired_entries():
    """Verify expired cache entries are purged and treated as a miss."""
    expired_key = "user-a@example.com|proj-1::old query"
    _AGENT_QUERY_CACHE[expired_key] = (time.time() - 10, "stale response")

    ctx = _make_ctx(
        "old query",
        user_id="user-a@example.com",
        allowed_projects=["proj-1"],
    )

    mock_client = MagicMock()
    with patch("finops_agent.agent.genai_client", mock_client):
        await before_agent_cache_lookup(ctx)

    assert expired_key not in _AGENT_QUERY_CACHE
    assert "cached_agent_response" not in ctx.state


@pytest.mark.asyncio
async def test_after_agent_save_cache_skips_error_responses():
    """Verify transient tool/access error responses are never stored in the query cache."""
    err_ctx = _make_ctx(
        "what is my spend?",
        user_id="user-a@example.com",
        allowed_projects=["proj-1"],
        model_response="❌ Cost Analysis Execution Error: tool timed out.",
    )
    await after_agent_save_cache(err_ctx)
    assert len(_AGENT_QUERY_CACHE) == 0


@pytest.mark.asyncio
async def test_semantic_cache_clears_stale_response_on_next_turn_miss():
    """Verify a cached response from Turn 1 is cleared when Turn 2 misses the cache."""
    save_ctx = _make_ctx(
        "what is the billing trend?",
        user_id="user-a@example.com",
        allowed_projects=["proj-1"],
        model_response="Turn 1 cached response",
    )
    await after_agent_save_cache(save_ctx)

    # Simulate Turn 1 hit populating real ADK State (which lacks .pop() / __delitem__)
    turn_ctx = _make_ctx(
        "what is the billing trend?",
        user_id="user-a@example.com",
        allowed_projects=["proj-1"],
    )
    turn_ctx.state = State({"allowed_projects": ["proj-1"]}, {})
    await before_agent_cache_lookup(turn_ctx)
    assert turn_ctx.state.get("cached_agent_response") == "Turn 1 cached response"

    # Simulate Turn 2 with a different query (miss) reusing the same session state
    turn2_event = MagicMock(spec=Event)
    turn2_event.role = "user"
    turn2_event.content = Content(role="user", parts=[Part(text="scan zombie disks")])
    turn2_event.get_function_responses.return_value = []
    turn_ctx.session.events.append(turn2_event)

    mock_response = MagicMock()
    mock_response.output_text = "NONE"
    mock_client = MagicMock()
    mock_client.interactions.create.return_value = mock_response

    with patch("finops_agent.agent.genai_client", mock_client):
        await before_agent_cache_lookup(turn_ctx)

    assert turn_ctx.state.get("cached_agent_response") is None


@pytest.mark.asyncio
async def test_semantic_cache_skips_none_allowed_projects():
    """Verify caching fails closed when allowed_projects is absent/None in state."""
    ctx = _make_ctx("hello", user_id="user-a@example.com", model_response="hi")
    ctx.state = State({"cached_agent_response": "stale"}, {})

    await after_agent_save_cache(ctx)
    assert len(_AGENT_QUERY_CACHE) == 0

    mock_client = MagicMock()
    with patch("finops_agent.agent.genai_client", mock_client):
        await before_agent_cache_lookup(ctx)
        mock_client.interactions.create.assert_not_called()
    assert ctx.state.get("cached_agent_response") is None


@pytest.mark.asyncio
async def test_after_agent_save_cache_filters_thought_parts():
    """Verify internal reasoning parts (thought=True) are never stored in the query cache."""
    ctx = _make_ctx(
        "explain my spend",
        user_id="user-a@example.com",
        allowed_projects=["proj-1"],
    )
    thought_event = MagicMock(spec=Event)
    thought_event.role = "model"
    thought_event.get_function_responses.return_value = []
    thought_event.content = Content(
        role="model",
        parts=[
            Part(text="internal thinking...", thought=True),
            Part(text="Your total spend is £100."),
        ],
    )
    ctx.session.events.append(thought_event)

    await after_agent_save_cache(ctx)

    matching_keys = [k for k in _AGENT_QUERY_CACHE if k.endswith("::explain my spend")]
    assert len(matching_keys) == 1
    _, saved_text = _AGENT_QUERY_CACHE[matching_keys[0]]
    assert saved_text == "Your total spend is £100."
    assert "internal thinking" not in saved_text


@pytest.mark.asyncio
async def test_callbacks_handle_real_adk_event_objects():
    """Verify bypass, cache lookup/save, and tool-counter reset work with real ADK Events."""
    from finops_agent.callbacks import (
        before_agent_reset_tool_call_counter,
        before_model_bypass,
    )

    # Real ADK Event has no top-level .role attribute; role lives on event.content.role
    real_user_ev = Event(
        author="user",
        content=Content(role="user", parts=[Part(text="why did costs spike?")]),
    )
    assert not hasattr(real_user_ev, "role")

    real_consolidated_ev = Event(
        author="user",
        content=Content(
            role="user",
            parts=[
                Part(text="why did costs spike?"),
                Part(
                    text="\n\n[Context: Subagent 'root_cause_analyst' returned result:\nSpike report body]"
                ),
            ],
        ),
    )
    real_model_ev = Event(
        author="root_agent",
        content=Content(role="model", parts=[Part(text="Final pass-through report")]),
    )

    # 1. before_model_bypass Scenario A fires on a real consolidated ADK Event
    bypass_ctx = MagicMock()
    bypass_ctx.user_id = "user-a@example.com"
    bypass_ctx.agent_name = "root_agent"
    bypass_ctx.state = {"allowed_projects": ["proj-1"], "_turn_tool_call_count": 3}
    bypass_ctx.session = MagicMock()
    bypass_ctx.session.events = [real_consolidated_ev]

    resp = await before_model_bypass(bypass_ctx)
    assert resp is not None
    assert resp.content.parts[0].text == "Spike report body"

    # 2. before_agent_reset_tool_call_counter does NOT reset on consolidated mid-turn re-entry,
    #    and DOES reset on a fresh user Event
    await before_agent_reset_tool_call_counter(bypass_ctx)
    assert bypass_ctx.state["_turn_tool_call_count"] == 3

    fresh_ctx = MagicMock()
    fresh_ctx.user_id = "user-a@example.com"
    fresh_ctx.agent_name = "root_agent"
    fresh_ctx.state = {"allowed_projects": ["proj-1"], "_turn_tool_call_count": 3}
    fresh_ctx.session = MagicMock()
    fresh_ctx.session.events = [real_user_ev]
    await before_agent_reset_tool_call_counter(fresh_ctx)
    assert fresh_ctx.state["_turn_tool_call_count"] == 0

    # 3. after_agent_save_cache extracts clean user query (without [Context: Subagent ...])
    save_ctx = MagicMock()
    save_ctx.user_id = "user-a@example.com"
    save_ctx.state = {"allowed_projects": ["proj-1"]}
    save_ctx.session = MagicMock()
    save_ctx.session.events = [real_consolidated_ev, real_model_ev]
    await after_agent_save_cache(save_ctx)
    assert any(k.endswith("::why did costs spike?") for k in _AGENT_QUERY_CACHE)

    # 4. before_agent_cache_lookup skips mid-turn re-entry and hits on a fresh real user Event
    mid_turn_ctx = MagicMock()
    mid_turn_ctx.user_id = "user-a@example.com"
    mid_turn_ctx.state = {"allowed_projects": ["proj-1"]}
    mid_turn_ctx.session = MagicMock()
    mid_turn_ctx.session.events = [real_consolidated_ev]
    await before_agent_cache_lookup(mid_turn_ctx)
    assert "cached_agent_response" not in mid_turn_ctx.state

    fresh_lookup_ctx = MagicMock()
    fresh_lookup_ctx.user_id = "user-a@example.com"
    fresh_lookup_ctx.state = {"allowed_projects": ["proj-1"]}
    fresh_lookup_ctx.session = MagicMock()
    fresh_lookup_ctx.session.events = [real_user_ev]
    await before_agent_cache_lookup(fresh_lookup_ctx)
    assert fresh_lookup_ctx.state["cached_agent_response"] == "Final pass-through report"


@pytest.mark.asyncio
async def test_before_agent_clean_history_case1_strips_orphaned_fr_and_dup_context():
    """Verify CASE 1 removes orphaned function_response events, thought-only model events,
    and duplicate consolidated subagent context blocks on Turn 2 using real ADK Events."""
    from finops_agent.callbacks import before_agent_clean_history
    from google.genai.types import FunctionCall, FunctionResponse

    turn1_user_consolidated = Event(
        author="user",
        content=Content(
            role="user",
            parts=[
                Part(text="why did costs spike?"),
                Part(
                    text="\n\n[Context: Subagent 'root_cause_analyst' returned result:\nSpike report body]"
                ),
            ],
        ),
    )
    turn1_model_fc = Event(
        author="root_agent",
        content=Content(
            role="model",
            parts=[Part(function_call=FunctionCall(name="root_cause_analyst", args={}))],
        ),
    )
    turn1_orphaned_fr = Event(
        author="user",
        content=Content(
            role="user",
            parts=[
                Part(
                    function_response=FunctionResponse(
                        name="root_cause_analyst", response={"error": "tool limit"}
                    )
                )
            ],
        ),
    )
    turn1_thought_only = Event(
        author="root_agent",
        content=Content(role="model", parts=[Part(text="internal reasoning", thought=True)]),
    )
    turn1_model_text = Event(
        author="root_agent",
        content=Content(role="model", parts=[Part(text="Spike report body")]),
    )
    turn2_user = Event(
        author="user",
        content=Content(role="user", parts=[Part(text="what about Cloud Run?")]),
    )

    # Also verify before_agent_cache_lookup skips when events[-1] is a model event
    model_tail_ctx = MagicMock()
    model_tail_ctx.user_id = "user-a@example.com"
    model_tail_ctx.state = {"allowed_projects": ["proj-1"]}
    model_tail_ctx.session = MagicMock()
    model_tail_ctx.session.events = [turn1_user_consolidated, turn1_model_text]
    _AGENT_QUERY_CACHE["user-a@example.com|proj-1::why did costs spike?"] = (
        time.time() + 60,
        "Cached spike report",
    )
    await before_agent_cache_lookup(model_tail_ctx)
    assert "cached_agent_response" not in model_tail_ctx.state

    ctx = MagicMock()
    ctx.session = MagicMock()
    ctx.session.id = "sess-1"
    ctx.session.events = [
        turn1_user_consolidated,
        turn1_model_fc,
        turn1_orphaned_fr,
        turn1_thought_only,
        turn1_model_text,
        turn2_user,
    ]
    await before_agent_clean_history(ctx)

    cleaned = ctx.session.events
    assert len(cleaned) == 3
    assert cleaned[0] is turn1_user_consolidated
    assert [p.text for p in cleaned[0].content.parts] == ["why did costs spike?"]
    assert cleaned[1] is turn1_model_text
    assert cleaned[2] is turn2_user

    # Consolidated-only user event (empty remaining_parts) must be dropped rather than kept stale
    ctx_only_consolidated = MagicMock()
    ctx_only_consolidated.session = MagicMock()
    ctx_only_consolidated.session.id = "sess-2"
    only_consolidated = Event(
        author="user",
        content=Content(
            role="user",
            parts=[
                Part(text="[Context: Subagent 'root_cause_analyst' returned result:\nOld report]")
            ],
        ),
    )
    ctx_only_consolidated.session.events = [only_consolidated, turn1_model_text, turn2_user]
    await before_agent_clean_history(ctx_only_consolidated)
    assert ctx_only_consolidated.session.events == [turn1_model_text, turn2_user]


@pytest.mark.asyncio
async def test_after_agent_save_cache_stops_at_current_user_turn():
    """Verify an aborted Turn 2 without a model event never caches Turn 1's answer under Turn 2's prompt."""
    aborted_ctx = MagicMock()
    aborted_ctx.user_id = "user-a@example.com"
    aborted_ctx.state = {"allowed_projects": ["proj-1"]}
    aborted_ctx.session = MagicMock()
    aborted_ctx.session.events = [
        Event(
            author="user",
            content=Content(role="user", parts=[Part(text="turn 1 prompt")]),
        ),
        Event(
            author="root_agent",
            content=Content(role="model", parts=[Part(text="turn 1 answer")]),
        ),
        Event(
            author="user",
            content=Content(role="user", parts=[Part(text="turn 2 aborted prompt")]),
        ),
    ]

    await after_agent_save_cache(aborted_ctx)
    assert len(_AGENT_QUERY_CACHE) == 0


@pytest.mark.asyncio
async def test_before_agent_cache_lookup_handles_state_events_and_skips_wasted_semantic_calls():
    """Verify cache lookup handles Agent Runtime trailing state events, user_content, and skips wasted LLM calls."""
    from finops_agent.callbacks import (
        AGENT_CACHE_TTL_HISTORICAL,
        _get_cache_scope,
        _resolve_agent_cache_ttl,
    )

    assert (
        _resolve_agent_cache_ttl("Why did our costs spike on 2020-01-15?")
        == AGENT_CACHE_TTL_HISTORICAL
    )
    assert _resolve_agent_cache_ttl("Show today's spend") == 300

    spike_20 = "Why did our costs spike on 2026-12-20? Run spend forensics."
    spike_19 = "Why did our costs spike on 2026-12-19? Run spend forensics."
    freeform_20 = "Tell me about my bill on 2026-12-20"
    freeform_19 = "Tell me about my bill on 2026-12-19"

    state_ev = MagicMock()
    state_ev.author = "root_agent"
    state_ev.role = "model"
    state_ev.content = None
    state_ev.get_function_calls.return_value = []
    state_ev.get_function_responses.return_value = []

    hit_ctx = MagicMock()
    hit_ctx.user_id = "user-a@example.com"
    hit_ctx.state = {"allowed_projects": ["proj-1"]}
    hit_ctx.user_content = None
    hit_ctx.session = MagicMock(
        events=[
            Event(author="user", content=Content(role="user", parts=[Part(text=spike_20)])),
            state_ev,
        ]
    )

    # Seed cache for user-a using the canonical scope key
    scope = _get_cache_scope(hit_ctx)
    assert scope is not None
    _AGENT_QUERY_CACHE[f"{scope}::{spike_20}"] = (9999999999.0, "Cached 20")
    _AGENT_QUERY_CACHE[f"{scope}::{freeform_20}"] = (9999999999.0, "Cached freeform 20")

    # 1. Exact cache HIT past trailing content-less state-delta event
    await before_agent_cache_lookup(hit_ctx)
    assert hit_ctx.state["cached_agent_response"] == "Cached 20"

    # 2. Exact cache HIT from ctx.user_content when session.events is empty
    uc_ctx = MagicMock()
    uc_ctx.user_id = "user-a@example.com"
    uc_ctx.state = {"allowed_projects": ["proj-1"]}
    uc_ctx.user_content = Content(role="user", parts=[Part(text=spike_20)])
    uc_ctx.session = MagicMock(events=[])
    await before_agent_cache_lookup(uc_ctx)
    assert uc_ctx.state["cached_agent_response"] == "Cached 20"

    # 3. Different deterministic 1-click prompt skips semantic LLM call
    with patch("finops_agent.agent.genai_client") as mock_client:
        miss_det_ctx = MagicMock()
        miss_det_ctx.user_id = "user-a@example.com"
        miss_det_ctx.state = {"allowed_projects": ["proj-1"]}
        miss_det_ctx.user_content = Content(role="user", parts=[Part(text=spike_19)])
        miss_det_ctx.session = MagicMock(events=[])
        await before_agent_cache_lookup(miss_det_ctx)
        assert miss_det_ctx.state.get("cached_agent_response") is None
        mock_client.interactions.create.assert_not_called()

    # 4. Free-form query with mismatched ISO date skips semantic LLM call
    with patch("finops_agent.agent.genai_client") as mock_client:
        miss_date_ctx = MagicMock()
        miss_date_ctx.user_id = "user-a@example.com"
        miss_date_ctx.state = {"allowed_projects": ["proj-1"]}
        miss_date_ctx.user_content = Content(role="user", parts=[Part(text=freeform_19)])
        miss_date_ctx.session = MagicMock(events=[])
        await before_agent_cache_lookup(miss_date_ctx)
        assert miss_date_ctx.state.get("cached_agent_response") is None
        mock_client.interactions.create.assert_not_called()


@pytest.mark.asyncio
async def test_force_refresh_directive_bypasses_and_overwrites_canonical_cache_key():
    """Verify [FORCE_REFRESH] bypasses Layer 2 lookup, sets _force_refresh, and updates clean key."""
    from finops_agent.callbacks import (
        _get_cache_scope,
        after_agent_save_cache,
        before_agent_cache_lookup,
    )

    base_query = "Why did our costs spike on 2020-01-15?"
    refresh_query = f"{base_query}\n\n[FORCE_REFRESH]"

    ctx = MagicMock()
    ctx.user_id = "user-a@example.com"
    ctx.state = {"allowed_projects": ["proj-1"]}
    ctx.user_content = Content(role="user", parts=[Part(text=refresh_query)])
    ctx.session = MagicMock(
        events=[
            Event(author="user", content=Content(role="user", parts=[Part(text=refresh_query)]))
        ]
    )

    scope = _get_cache_scope(ctx)
    assert scope is not None
    canonical_key = f"{scope}::{base_query}"
    _AGENT_QUERY_CACHE[canonical_key] = (9999999999.0, "Stale report")

    # 1. Force refresh bypasses cached entry and sets _force_refresh
    await before_agent_cache_lookup(ctx)
    assert ctx.state.get("cached_agent_response") is None
    assert ctx.state.get("_force_refresh") is True

    # 2. Saving after fresh execution writes to canonical key (without [FORCE_REFRESH]) and clears flag
    ctx.session.events.append(
        Event(author="root_agent", content=Content(role="model", parts=[Part(text="Fresh report")]))
    )
    await after_agent_save_cache(ctx)
    assert ctx.state.get("_force_refresh") is False
    assert _AGENT_QUERY_CACHE[canonical_key][1] == "Fresh report"
    assert all("[FORCE_REFRESH]" not in k for k in _AGENT_QUERY_CACHE)

    # 3. Next normal turn clears any lingering _force_refresh flag and hits the fresh cache
    normal_ctx = MagicMock()
    normal_ctx.user_id = "user-a@example.com"
    normal_ctx.state = {"allowed_projects": ["proj-1"], "_force_refresh": True}
    normal_ctx.user_content = Content(role="user", parts=[Part(text=base_query)])
    normal_ctx.session = MagicMock(events=[])
    await before_agent_cache_lookup(normal_ctx)
    assert normal_ctx.state.get("_force_refresh") is False
    assert normal_ctx.state.get("cached_agent_response") == "Fresh report"


@pytest.mark.asyncio
async def test_agent_query_cache_is_bounded_with_lru_eviction():
    """Verify _AGENT_QUERY_CACHE enforces MAX_AGENT_QUERY_CACHE."""
    from finops_agent.callbacks import (
        MAX_AGENT_QUERY_CACHE,
        _get_cache_scope,
        after_agent_save_cache,
    )

    sample_ctx = MagicMock()
    sample_ctx.user_id = "user-a@example.com"
    sample_ctx.state = {"allowed_projects": ["proj-1"]}
    scope = _get_cache_scope(sample_ctx)
    assert scope is not None

    for i in range(MAX_AGENT_QUERY_CACHE + 5):
        ctx = MagicMock()
        ctx.user_id = "user-a@example.com"
        ctx.state = {"allowed_projects": ["proj-1"]}
        prompt = f"unique query {i}"
        ctx.session = MagicMock(
            events=[
                Event(author="user", content=Content(role="user", parts=[Part(text=prompt)])),
                Event(
                    author="root_agent",
                    content=Content(role="model", parts=[Part(text=f"answer {i}")]),
                ),
            ]
        )
        await after_agent_save_cache(ctx)

    assert len(_AGENT_QUERY_CACHE) == MAX_AGENT_QUERY_CACHE
    assert f"{scope}::unique query 0" not in _AGENT_QUERY_CACHE
    assert f"{scope}::unique query {MAX_AGENT_QUERY_CACHE + 4}" in _AGENT_QUERY_CACHE


def test_cache_utils_settlement_cutoff_word_boundaries_and_dedupe():
    """Verify 2-day settlement cutoff, word-boundary keywords, security stripping, and dedupe."""
    from datetime import UTC, datetime, timedelta

    from finops_agent.app_utils.cache_utils import (
        compute_project_scope_hash,
        is_settled_billing_date,
        resolve_query_cache_ttl,
    )

    today = datetime.now(UTC).date()
    yesterday = today - timedelta(days=1)
    two_days_ago = today - timedelta(days=2)

    assert is_settled_billing_date(today) is False
    assert is_settled_billing_date(yesterday) is False
    assert is_settled_billing_date(two_days_ago) is True
    assert is_settled_billing_date("not-a-date") is False

    # Yesterday must remain on live TTL due to billing export lag
    assert (
        resolve_query_cache_ttl(
            f"Why did costs spike on {yesterday.isoformat()}?",
            live_ttl=300,
            historical_ttl=3600,
        )
        == 300
    )
    # Word boundaries avoid false positives ('concurrent', 'deliver') and ignore security suffix
    assert (
        resolve_query_cache_ttl(
            "Why did concurrent requests deliver a spike on 2020-01-15?\n\n"
            "[SECURITY CONSTRAINT: proj-live-2099-01-01 current today]",
            live_ttl=300,
            historical_ttl=3600,
        )
        == 3600
    )
    # Duplicate project IDs hash identically
    assert compute_project_scope_hash(["proj-a", "proj-a"]) == compute_project_scope_hash(
        ["proj-a"]
    )

    # Mid-string [FORCE_REFRESH] strips preceding newline pair so canonical key matches exactly
    from finops_agent.app_utils.cache_utils import strip_force_refresh_directive

    guard = "\n\n[SECURITY CONSTRAINT: proj-a]"
    cleaned, refreshed = strip_force_refresh_directive(f"Spike report\n\n[FORCE_REFRESH]{guard}")
    assert refreshed is True
    assert cleaned == f"Spike report{guard}"
