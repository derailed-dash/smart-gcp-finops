from unittest.mock import ANY, patch

import pytest
from fastapi.testclient import TestClient

from bff.fast_api_app import app

client = TestClient(app)


@patch("finops_agent.app_utils.dashboard_data.get_actual_dashboard_metrics")
def test_get_dashboard_endpoint(mock_get_metrics):
    """Verify that /api/dashboard endpoint works and correctly passes query params."""
    mock_metrics = {
        "currency": "GBP",
        "mtdSpend": 60.52,
        "mtdChange": 12.4,
        "forecast": 64.69,
        "forecastLabel": "Projected end-of-month",
        "anomaliesCount": 2,
        "zombieWaste": 0.0,
        "recentSpikes": [],
        "zombies": [],
        "explorer": [],
    }
    mock_get_metrics.return_value = mock_metrics

    # Test request without query parameters
    iap_headers = {"X-Goog-Authenticated-User-Email": "accounts.google.com:user@example.com"}
    response = client.get("/api/dashboard", headers=iap_headers)
    assert response.status_code == 200
    assert response.json() == mock_metrics
    mock_get_metrics.assert_called_once_with(
        allowed_projects=ANY, client_day=None, client_month_days=None, days=30, cost_basis="gross"
    )

    mock_get_metrics.reset_mock()

    # Test request with clientDay, clientMonthDays, days, and costBasis query parameters
    response_custom = client.get(
        "/api/dashboard?clientDay=29&clientMonthDays=31&days=14&costBasis=net",
        headers=iap_headers,
    )
    assert response_custom.status_code == 200
    assert response_custom.json() == mock_metrics
    mock_get_metrics.assert_called_once_with(
        allowed_projects=ANY, client_day=29, client_month_days=31, days=14, cost_basis="net"
    )

    # Invalid costBasis must be rejected with 422
    response_invalid = client.get("/api/dashboard?costBasis=invalid", headers=iap_headers)
    assert response_invalid.status_code == 422


@patch("finops_agent.app_utils.dashboard_data.get_actual_dashboard_metrics")
def test_get_dashboard_endpoint_exception(mock_get_metrics):
    """Verify that /api/dashboard returns fallback response on exceptions."""
    mock_get_metrics.side_effect = Exception("BigQuery connection failed")

    response = client.get(
        "/api/dashboard",
        headers={"X-Goog-Authenticated-User-Email": "accounts.google.com:user@example.com"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["forecast"] == 0.0
    assert data["forecastLabel"] == "Projected end-of-month"
    assert data["mtdSpend"] == 0.0


def test_chat_stream_local():
    """Verify that chat stream routes to local runner when AGENT_RUNTIME_ID is unset."""
    from unittest.mock import MagicMock

    from bff.fast_api_app import app

    mock_runner = MagicMock()
    mock_runner.run.return_value = []

    # Store old runner
    old_runner = getattr(app.state, "runner", None)
    app.state.runner = mock_runner

    try:
        with patch.dict("os.environ", {}, clear=True):
            response = client.post("/api/chat/stream", json={"message": "hello"})
            assert response.status_code == 200
            content = response.text
            assert "dynamic billing table discovery" in content
    finally:
        if old_runner is not None:
            app.state.runner = old_runner


@patch("vertexai.Client")
@patch("google.adk.events.event.Event.model_validate")
def test_chat_stream_remote(mock_model_validate, mock_vertex_client):
    """Verify that chat stream routes to Agent Runtime with SSE streaming when AGENT_RUNTIME_ID is set."""
    from unittest.mock import MagicMock

    from bff.fast_api_app import AppState

    AppState.reset_remote_agent_engine()
    AppState.remote_sessions.clear()

    # Mock Event model validation to return a dummy Event
    mock_event = MagicMock()
    mock_part = MagicMock()
    mock_part.text = "Hello from Remote Agent Runtime!"
    mock_part.thought = False
    mock_event.content.parts = [mock_part]
    mock_event.partial = False
    mock_event.get_function_calls.return_value = []
    mock_event.get_function_responses.return_value = []
    mock_event.is_final_response.return_value = False
    mock_model_validate.return_value = mock_event

    # Mock Vertex AI client and Agent Runtime
    mock_client_instance = MagicMock()
    mock_vertex_client.return_value = mock_client_instance
    mock_engine = MagicMock()
    mock_client_instance.agent_engines.get.return_value = mock_engine

    captured_run_configs: list[dict] = []

    # Mock async stream query response
    async def mock_async_stream(**kwargs):
        captured_run_configs.append(kwargs.get("run_config"))
        yield {"content": "dummy"}

    async def mock_async_create_session(**kwargs):
        return {"id": "remote-session-123"}

    mock_engine.async_stream_query = mock_async_stream
    mock_engine.async_create_session = mock_async_create_session

    try:
        with patch.dict(
            "os.environ",
            {"AGENT_RUNTIME_ID": "projects/123/locations/europe-west1/reasoningEngines/456"},
            clear=True,
        ):
            response = client.post(
                "/api/chat/stream",
                json={"message": "hello"},
                headers={"X-Goog-Authenticated-User-Email": "accounts.google.com:user@example.com"},
            )
            assert response.status_code == 200
            content = response.text
            assert "Routing query..." in content
            assert "Hello from Remote Agent Runtime!" in content
            assert captured_run_configs == [{"streaming_mode": "sse"}]
    finally:
        AppState.reset_remote_agent_engine()
        AppState.remote_sessions.clear()


def test_chat_stream_remote_rejects_unauthenticated():
    """Verify remote mode rejects /api/chat/stream requests without IAP auth header."""
    with patch.dict(
        "os.environ",
        {"AGENT_RUNTIME_ID": "projects/123/locations/europe-west1/reasoningEngines/456"},
        clear=True,
    ):
        response = client.post("/api/chat/stream", json={"message": "hello"})
        assert response.status_code == 401


def test_dashboard_remote_rejects_unauthenticated():
    """Verify remote mode rejects /api/dashboard requests without IAP auth header."""
    from bff.fast_api_app import limiter

    limiter.reset()
    with patch.dict(
        "os.environ",
        {"AGENT_RUNTIME_ID": "projects/123/locations/europe-west1/reasoningEngines/456"},
        clear=True,
    ):
        response = client.get("/api/dashboard")
        assert response.status_code == 401


@patch("vertexai.Client")
@patch("google.adk.events.event.Event.model_validate")
def test_chat_stream_remote_retry_preserves_security_constraint_and_isolates_sessions(
    mock_model_validate, mock_vertex_client
):
    """Verify SessionNotFoundError retries keep SECURITY CONSTRAINT and isolate remote sessions per user."""
    from unittest.mock import MagicMock

    from google.adk.errors.session_not_found_error import SessionNotFoundError

    from bff.fast_api_app import AppState, limiter

    limiter.reset()
    AppState.remote_sessions.clear()
    AppState.reset_remote_agent_engine()

    mock_event = MagicMock()
    mock_part = MagicMock()
    mock_part.text = "Recovered response"
    mock_event.content.parts = [mock_part]
    mock_event.is_final_response.return_value = False
    mock_event.get_function_calls.return_value = []
    mock_event.get_function_responses.return_value = []
    mock_model_validate.return_value = mock_event

    mock_client_instance = MagicMock()
    mock_vertex_client.return_value = mock_client_instance
    mock_engine = MagicMock()
    mock_client_instance.agent_engines.get.return_value = mock_engine

    session_counter = {"n": 0}
    recorded_messages: list[tuple[str, str]] = []
    first_attempt = {"done": False}

    async def mock_async_create_session(**kwargs):
        session_counter["n"] += 1
        return {"id": f"sess-{kwargs['user_id']}-{session_counter['n']}"}

    async def mock_async_stream(**kwargs):
        recorded_messages.append((kwargs["user_id"], kwargs["message"]))
        if kwargs["user_id"] == "user-a@example.com" and not first_attempt["done"]:
            first_attempt["done"] = True
            raise SessionNotFoundError("session expired")
        yield {"content": "ok"}

    mock_engine.async_create_session = mock_async_create_session
    mock_engine.async_stream_query = mock_async_stream

    try:
        with (
            patch.dict(
                "os.environ",
                {"AGENT_RUNTIME_ID": "projects/123/locations/europe-west1/reasoningEngines/456"},
                clear=True,
            ),
            patch(
                "bff.fast_api_app.get_user_accessible_projects",
                side_effect=lambda email: {f"proj-{email.split('@')[0]}"},
            ),
        ):
            resp_a = client.post(
                "/api/chat/stream",
                json={"message": "check spend"},
                headers={
                    "X-Goog-Authenticated-User-Email": "accounts.google.com:user-a@example.com"
                },
            )
            assert resp_a.status_code == 200
            assert "Recovered response" in resp_a.text

            resp_b = client.post(
                "/api/chat/stream",
                json={"message": "check spend"},
                headers={
                    "X-Goog-Authenticated-User-Email": "accounts.google.com:user-b@example.com"
                },
            )
            assert resp_b.status_code == 200
            assert "Recovered response" in resp_b.text

        # Every call (including the SessionNotFoundError retry) must carry SECURITY CONSTRAINT
        assert len(recorded_messages) == 3
        for _, msg in recorded_messages:
            assert "SECURITY CONSTRAINT:" in msg

        # Distinct users must not share remote sessions
        assert "user-a@example.com" not in AppState.remote_sessions
        assert "user-b@example.com" in AppState.remote_sessions
        assert AppState.remote_sessions["user-b@example.com"].startswith("sess-user-b@example.com-")
    finally:
        AppState.reset_remote_agent_engine()
        AppState.remote_sessions.clear()


def test_get_status_endpoint():
    """Verify that /api/status endpoint returns correct status payload depending on env vars."""
    # Test local mode
    with patch.dict("os.environ", {}, clear=True):
        response = client.get("/api/status")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "ok"
        assert data["agent_name"] == "finops_agent"
        assert data["mode"] == "local"
        assert "agent_runtime_id" not in data
        assert "project_id" not in data

    # Test remote mode
    with patch.dict(
        "os.environ",
        {"AGENT_RUNTIME_ID": "projects/123/locations/us-central1/reasoningEngines/456"},
        clear=True,
    ):
        response = client.get("/api/status")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "ok"
        assert data["agent_name"] == "finops_agent"
        assert data["mode"] == "remote"
        assert data["agent_runtime_id"] == "projects/123/locations/us-central1/reasoningEngines/456"
        assert "project_id" not in data


@patch("finops_agent.app_utils.dashboard_data.get_actual_dashboard_metrics")
def test_rate_limiting_dashboard(mock_get_metrics):
    """Verify that calling the dashboard endpoint exceeds the rate limit after 10 requests."""
    from bff.fast_api_app import limiter

    limiter.reset()
    mock_get_metrics.return_value = {}

    try:
        iap_headers = {"X-Goog-Authenticated-User-Email": "accounts.google.com:user@example.com"}
        # Call it 10 times (limit is 10/minute)
        for _ in range(10):
            response = client.get("/api/dashboard", headers=iap_headers)
            assert response.status_code == 200

        # The 11th call should fail with a 429
        response_blocked = client.get("/api/dashboard", headers=iap_headers)
        assert response_blocked.status_code == 429
        assert "rate limit exceeded" in response_blocked.json()["error"].lower()
    finally:
        # Clean up by resetting limiter
        limiter.reset()


def test_app_state_remote_sessions_bounded_eviction():
    """Verify AppState.set_remote_session evicts the oldest user once MAX_REMOTE_SESSIONS is exceeded."""
    from bff.fast_api_app import AppState

    original_cap = AppState.MAX_REMOTE_SESSIONS
    AppState.remote_sessions.clear()
    try:
        AppState.MAX_REMOTE_SESSIONS = 2
        AppState.set_remote_session("u1@example.com", "s1")
        AppState.set_remote_session("u2@example.com", "s2")
        # Refresh u1 recency so u2 becomes oldest
        AppState.set_remote_session("u1@example.com", "s1-new")
        AppState.set_remote_session("u3@example.com", "s3")

        assert "u2@example.com" not in AppState.remote_sessions
        assert AppState.remote_sessions == {"u1@example.com": "s1-new", "u3@example.com": "s3"}
    finally:
        AppState.MAX_REMOTE_SESSIONS = original_cap
        AppState.remote_sessions.clear()


def test_chat_stream_filters_thought_parts():
    """Verify internal reasoning parts (thought=True) are excluded from /api/chat/stream SSE output."""
    from unittest.mock import MagicMock

    from google.genai import types

    mock_event = MagicMock()
    mock_event.content = types.Content(
        role="model",
        parts=[
            types.Part(text="internal reasoning", thought=True),
            types.Part(text="Visible FinOps answer"),
        ],
    )
    mock_event.partial = False
    mock_event.turn_complete = True
    mock_event.is_final_response.return_value = True

    mock_runner = MagicMock()
    mock_runner.run.return_value = [mock_event]

    old_runner = getattr(app.state, "runner", None)
    app.state.runner = mock_runner
    try:
        with patch.dict("os.environ", {}, clear=True):
            response = client.post("/api/chat/stream", json={"message": "hello"})
            assert response.status_code == 200
            assert "Visible FinOps answer" in response.text
            assert "internal reasoning" not in response.text
    finally:
        if old_runner is not None:
            app.state.runner = old_runner


def test_chat_stream_emits_user_facing_text_on_runner_exception():
    """Verify runner exceptions emit a user-facing text chunk alongside reasoning logs."""
    from unittest.mock import MagicMock

    from finops_agent.config import Settings

    assert Settings.model_fields["gemini_location"].default == "global"

    mock_runner = MagicMock()
    mock_runner.run.side_effect = RuntimeError("404 NOT_FOUND: The ReasoningEngine does not exist.")

    old_runner = getattr(app.state, "runner", None)
    app.state.runner = mock_runner
    try:
        with patch.dict("os.environ", {}, clear=True):
            response = client.post("/api/chat/stream", json={"message": "hello"})
            assert response.status_code == 200
            assert "404 NOT_FOUND" in response.text
            assert "encountered an error while processing your request" in response.text
    finally:
        if old_runner is not None:
            app.state.runner = old_runner


def test_app_state_caches_remote_agent_engine():
    """Verify AppState.get_remote_agent_engine caches the engine handle under concurrent calls."""
    import asyncio
    import threading
    from unittest.mock import MagicMock

    from bff.fast_api_app import AppState

    AppState.reset_remote_agent_engine()

    mock_client_instance = MagicMock()
    mock_engine = MagicMock()
    init_calls = 0
    init_lock = threading.Lock()

    def _slow_get(name):
        nonlocal init_calls
        with init_lock:
            init_calls += 1
        return mock_engine

    mock_client_instance.agent_engines.get.side_effect = _slow_get

    async def _run_concurrent():
        return await asyncio.gather(
            AppState.get_remote_agent_engine(
                "projects/123/locations/europe-west1/reasoningEngines/456",
                "europe-west1",
            ),
            AppState.get_remote_agent_engine(
                "projects/123/locations/europe-west1/reasoningEngines/456",
                "europe-west1",
            ),
        )

    try:
        with patch("vertexai.Client", return_value=mock_client_instance) as mock_client:
            engine1, engine2 = asyncio.run(_run_concurrent())

        assert engine1 is mock_engine
        assert engine2 is mock_engine
        assert init_calls == 1
        mock_client.assert_called_once_with(location="europe-west1")
        mock_client_instance.agent_engines.get.assert_called_once_with(
            name="projects/123/locations/europe-west1/reasoningEngines/456"
        )
    finally:
        AppState.reset_remote_agent_engine()


@patch("vertexai.Client")
@patch("google.adk.events.event.Event.model_validate")
def test_chat_stream_remote_sse_deduplicates_per_turn_without_dropping_next_turn(
    mock_model_validate, mock_vertex_client
):
    """Verify SSE streaming deduplicates the trailing final chunk per turn without swallowing turn 2."""
    import json
    from unittest.mock import MagicMock

    from bff.fast_api_app import AppState, limiter

    limiter.reset()
    AppState.remote_sessions.clear()
    AppState.reset_remote_agent_engine()

    def _make_text_event(text: str, partial: bool, thought: bool = False) -> MagicMock:
        ev = MagicMock()
        part = MagicMock()
        part.text = text
        part.thought = thought
        ev.content.parts = [part]
        ev.partial = partial
        ev.status = None
        ev.get_function_calls.return_value = []
        ev.get_function_responses.return_value = []
        return ev

    # Partial progressive function-call/response chunks and metadata-only state-delta events
    # (content=None, partial=False) must not reset turn flag or emit duplicate tool logs.
    ev_state_delta = MagicMock()
    ev_state_delta.content = None
    ev_state_delta.partial = False
    ev_state_delta.status = None
    ev_state_delta.get_function_calls.return_value = []
    ev_state_delta.get_function_responses.return_value = []

    ev_partial_tool_call = MagicMock()
    ev_partial_tool_call.content = None
    ev_partial_tool_call.partial = True
    ev_partial_tool_call.status = None
    fc_partial = MagicMock()
    fc_partial.name = "get_spike_forensics"
    fc_partial.args = {"date": "2026-11"}
    fc_partial.id = "fc-1"
    ev_partial_tool_call.get_function_calls.return_value = [fc_partial]
    ev_partial_tool_call.get_function_responses.return_value = []

    ev_partial_tool_resp = MagicMock()
    ev_partial_tool_resp.content = None
    ev_partial_tool_resp.partial = True
    ev_partial_tool_resp.status = None
    fr_partial = MagicMock()
    fr_partial.name = "get_spike_forensics"
    fr_partial.response = {"partial": True}
    fr_partial.id = "fr-1"
    ev_partial_tool_resp.get_function_calls.return_value = []
    ev_partial_tool_resp.get_function_responses.return_value = [fr_partial]

    ev_tool_call = MagicMock()
    ev_tool_call.content = None
    ev_tool_call.partial = False
    ev_tool_call.status = None
    fc = MagicMock()
    fc.name = "get_spike_forensics"
    fc.args = {"date": "2026-11-21"}
    fc.id = "fc-1"
    ev_tool_call.get_function_calls.return_value = [fc]
    ev_tool_call.get_function_responses.return_value = []

    ev_tool_resp = MagicMock()
    ev_tool_resp.content = None
    ev_tool_resp.partial = False
    ev_tool_resp.status = None
    fr = MagicMock()
    fr.name = "get_spike_forensics"
    fr.response = {"date": "2026-11-21"}
    fr.id = "fr-1"
    ev_tool_resp.get_function_calls.return_value = []
    ev_tool_resp.get_function_responses.return_value = [fr]

    events_by_payload = {
        "p1": _make_text_event("Turn 1 ", partial=True),
        "p2": _make_text_event("delta.", partial=True),
        "sd": ev_state_delta,
        "ptc": ev_partial_tool_call,
        "ptr": ev_partial_tool_resp,
        "f1": _make_text_event("Turn 1 delta.", partial=False),
        "tc": ev_tool_call,
        "tr": ev_tool_resp,
        "p3": _make_text_event("Turn 2 ", partial=True),
        "ft": _make_text_event("internal thought", partial=False, thought=True),
        "f3": _make_text_event("Turn 3 final.", partial=False),
    }
    mock_model_validate.side_effect = lambda payload: events_by_payload[payload["id"]]

    mock_client_instance = MagicMock()
    mock_vertex_client.return_value = mock_client_instance
    mock_engine = MagicMock()
    mock_client_instance.agent_engines.get.return_value = mock_engine

    async def mock_async_create_session(**kwargs):
        return {"id": "sess-sse-1"}

    async def mock_async_stream(**kwargs):
        assert kwargs.get("run_config") == {"streaming_mode": "sse"}
        for eid in ("p1", "p2", "sd", "ptc", "ptr", "f1", "tc", "tr", "p3", "ft", "f3"):
            yield {"id": eid}

    mock_engine.async_create_session = mock_async_create_session
    mock_engine.async_stream_query = mock_async_stream

    try:
        with patch.dict(
            "os.environ",
            {"AGENT_RUNTIME_ID": "projects/123/locations/europe-west1/reasoningEngines/456"},
            clear=True,
        ):
            response = client.post(
                "/api/chat/stream",
                json={"message": "analyse spike"},
                headers={"X-Goog-Authenticated-User-Email": "accounts.google.com:user@example.com"},
            )
            assert response.status_code == 200
            text_chunks = []
            tool_call_logs = []
            tool_resp_logs = []
            for line in response.text.splitlines():
                if line.startswith("data: "):
                    payload = json.loads(line[len("data: ") :])
                    if "text" in payload:
                        text_chunks.append(payload["text"])
                    if "reasoning" in payload and "Tool Call: Invoking" in payload["reasoning"]:
                        tool_call_logs.append(payload["reasoning"])
                    if "reasoning" in payload and "Tool Complete:" in payload["reasoning"]:
                        tool_resp_logs.append(payload["reasoning"])
            assert text_chunks == ["Turn 1 ", "delta.", "Turn 2 ", "Turn 3 final."]
            assert len(tool_call_logs) == 1
            assert len(tool_resp_logs) == 1
    finally:
        AppState.reset_remote_agent_engine()
        AppState.remote_sessions.clear()


def test_spa_index_html_disables_browser_caching(tmp_path):
    """Verify SPA fallback serves /, /index.html, and deep routes with no-cache headers."""
    from bff.fast_api_app import _serve_spa_path

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "index.html").write_text("<html><body>FinSavant</body></html>", encoding="utf-8")
    (dist_dir / "favicon.svg").write_text("<svg></svg>", encoding="utf-8")

    for path in ("", "index.html", "some-spa-route"):
        resp = _serve_spa_path(path, dist_dir=str(dist_dir))
        cache_control = resp.headers.get("cache-control", "")
        assert "no-cache" in cache_control
        assert "no-store" in cache_control
        assert "must-revalidate" in cache_control

    icon_resp = _serve_spa_path("favicon.svg", dist_dir=str(dist_dir))
    assert icon_resp.path == str(dist_dir / "favicon.svg")
    assert "no-store" not in icon_resp.headers.get("cache-control", "")


@pytest.fixture(autouse=True)
def _reset_bff_chat_cache():
    from bff.fast_api_app import clear_bff_chat_cache

    clear_bff_chat_cache()
    yield
    clear_bff_chat_cache()


def test_bff_chat_cache_hit_refresh_tenant_isolation_and_ttl():
    """Verify tenant-scoped BFF chat caching, force_refresh bypass, error exclusion, and smart TTLs."""
    from unittest.mock import MagicMock

    from google.genai import types

    from bff.fast_api_app import (
        BFF_CHAT_CACHE_TTL_HISTORICAL,
        BFF_CHAT_CACHE_TTL_LIVE,
        _resolve_chat_cache_ttl,
    )

    assert (
        _resolve_chat_cache_ttl("Why did our costs spike on 2020-01-15?")
        == BFF_CHAT_CACHE_TTL_HISTORICAL
    )
    assert (
        _resolve_chat_cache_ttl("Investigate today's spend for 2020-01-15")
        == BFF_CHAT_CACHE_TTL_LIVE
    )
    assert _resolve_chat_cache_ttl("Recommend cost optimisations") == BFF_CHAT_CACHE_TTL_LIVE

    def _make_runner(text: str):
        ev = MagicMock()
        ev.content = types.Content(role="model", parts=[types.Part(text=text)])
        ev.partial = False
        ev.turn_complete = True
        ev.is_final_response.return_value = True
        r = MagicMock()
        r.run.return_value = [ev]
        return r

    old_runner = getattr(app.state, "runner", None)
    old_limiter_enabled = app.state.limiter.enabled
    app.state.limiter.enabled = False
    mock_runner = _make_runner("Spike report for 2020-01-15")
    app.state.runner = mock_runner
    try:
        with (
            patch.dict("os.environ", {}, clear=True),
            patch("bff.fast_api_app.get_user_accessible_projects", return_value=["proj-a"]),
        ):
            r1 = client.post(
                "/api/chat/stream",
                json={"message": "Why did our costs spike on 2020-01-15?"},
            )
            assert r1.status_code == 200
            assert "Spike report for 2020-01-15" in r1.text
            assert '"cached": true' not in r1.text
            assert mock_runner.run.call_count == 1

            # Second identical request hits BFF cache without calling runner
            r2 = client.post(
                "/api/chat/stream",
                json={"message": "  why did our costs spike on 2020-01-15?  "},
            )
            assert r2.status_code == 200
            assert "Spike report for 2020-01-15" in r2.text
            assert '"cached": true' in r2.text
            assert mock_runner.run.call_count == 1

        # force_refresh bypasses BFF cache, propagates [FORCE_REFRESH], and calls runner again
        with (
            patch.dict("os.environ", {}, clear=True),
            patch("bff.fast_api_app.get_user_accessible_projects", return_value=["proj-a"]),
        ):
            r3 = client.post(
                "/api/chat/stream",
                json={"message": "Why did our costs spike on 2020-01-15?", "force_refresh": True},
            )
            assert r3.status_code == 200
            assert '"cached": true' not in r3.text
            assert mock_runner.run.call_count == 2
            last_content = mock_runner.run.call_args.kwargs["new_message"]
            assert "[FORCE_REFRESH]" in last_content.parts[0].text

        # Zero-project users skip BFF cache read and write (fail-closed defence-in-depth)
        with (
            patch.dict("os.environ", {}, clear=True),
            patch("bff.fast_api_app.get_user_accessible_projects", return_value=set()),
        ):
            r_empty_1 = client.post(
                "/api/chat/stream",
                json={"message": "Why did our costs spike on 2020-01-15?"},
            )
            r_empty_2 = client.post(
                "/api/chat/stream",
                json={"message": "Why did our costs spike on 2020-01-15?"},
            )
            assert r_empty_1.status_code == 200
            assert r_empty_2.status_code == 200
            assert '"cached": true' not in r_empty_2.text
            assert mock_runner.run.call_count == 4

        # Different allowed_projects scope misses cache (no cross-tenant leakage)
        with (
            patch.dict("os.environ", {}, clear=True),
            patch("bff.fast_api_app.get_user_accessible_projects", return_value=["proj-b"]),
        ):
            r4 = client.post(
                "/api/chat/stream",
                json={"message": "Why did our costs spike on 2020-01-15?"},
            )
            assert r4.status_code == 200
            assert '"cached": true' not in r4.text
            assert mock_runner.run.call_count == 5

        # Error responses are never cached
        err_runner = MagicMock()
        err_runner.run.side_effect = RuntimeError("boom")
        app.state.runner = err_runner
        with (
            patch.dict("os.environ", {}, clear=True),
            patch("bff.fast_api_app.get_user_accessible_projects", return_value=["proj-err"]),
        ):
            r_err1 = client.post("/api/chat/stream", json={"message": "fail test"})
            r_err2 = client.post("/api/chat/stream", json={"message": "fail test"})
            assert r_err1.status_code == 200
            assert r_err2.status_code == 200
            assert err_runner.run.call_count == 2

        # Valid RCA mentioning "encountered an error" IS cached (only BFF fallback is skipped)
        rca_runner = _make_runner("Your Cloud Run service encountered an error rate spike of 20%.")
        app.state.runner = rca_runner
        with (
            patch.dict("os.environ", {}, clear=True),
            patch("bff.fast_api_app.get_user_accessible_projects", return_value=["proj-rca"]),
        ):
            r_rca1 = client.post("/api/chat/stream", json={"message": "rca error spike"})
            r_rca2 = client.post("/api/chat/stream", json={"message": "rca error spike"})
            assert r_rca1.status_code == 200
            assert r_rca2.status_code == 200
            assert '"cached": true' in r_rca2.text
            assert rca_runner.run.call_count == 1
    finally:
        app.state.limiter.enabled = old_limiter_enabled
        if old_runner is not None:
            app.state.runner = old_runner


def test_extract_concatenated_json_events():
    """Verify concatenated Agent Runtime SSE JSON objects and truncated tails are reported cleanly."""
    from bff.fast_api_app import _extract_concatenated_json_events

    raw_err = RuntimeError(
        "Failed to parse response as JSON. Raw response: "
        '{"content": {"parts": [{"text": "part1"}]}, "partial": true}'
        '{"content": {"parts": [{"text": "part2"}]}, "partial": true}'
    )
    recovered, tail_len = _extract_concatenated_json_events(raw_err)
    assert len(recovered) == 2
    assert tail_len == 0
    assert recovered[0]["content"]["parts"][0]["text"] == "part1"
    assert recovered[1]["content"]["parts"][0]["text"] == "part2"

    trunc_err = RuntimeError(
        "Failed to parse response as JSON. Raw response: "
        '{"content": {"parts": [{"text": "part1"}]}, "partial": true}'
        '{"content": {"parts": [{"text": "trun'
    )
    trunc_recovered, trunc_tail_len = _extract_concatenated_json_events(trunc_err)
    assert len(trunc_recovered) == 1
    assert trunc_tail_len > 0

    assert _extract_concatenated_json_events(RuntimeError("unrelated failure")) == ([], 0)
