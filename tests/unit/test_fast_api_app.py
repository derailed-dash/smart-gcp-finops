from unittest.mock import ANY, patch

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
    """Verify that chat stream routes to Agent Runtime when AGENT_RUNTIME_ID is set."""
    from unittest.mock import MagicMock

    # Mock Event model validation to return a dummy Event
    mock_event = MagicMock()
    mock_part = MagicMock()
    mock_part.text = "Hello from Remote Agent Runtime!"
    mock_event.content.parts = [mock_part]
    mock_event.is_final_response.return_value = False
    mock_model_validate.return_value = mock_event

    # Mock Vertex AI client and Agent Runtime
    mock_client_instance = MagicMock()
    mock_vertex_client.return_value = mock_client_instance
    mock_engine = MagicMock()
    mock_client_instance.agent_engines.get.return_value = mock_engine

    # Mock async stream query response
    async def mock_async_stream(**kwargs):
        yield {"content": "dummy"}

    async def mock_async_create_session(**kwargs):
        return {"id": "remote-session-123"}

    mock_engine.async_stream_query = mock_async_stream
    mock_engine.async_create_session = mock_async_create_session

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
        assert "Routing query to Gemini Enterprise Agent Runtime" in content
        assert "Hello from Remote Agent Runtime!" in content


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
            headers={"X-Goog-Authenticated-User-Email": "accounts.google.com:user-a@example.com"},
        )
        assert resp_a.status_code == 200
        assert "Recovered response" in resp_a.text

        resp_b = client.post(
            "/api/chat/stream",
            json={"message": "check spend"},
            headers={"X-Goog-Authenticated-User-Email": "accounts.google.com:user-b@example.com"},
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
