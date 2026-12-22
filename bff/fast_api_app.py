"""
Description: Backend BFF FastAPI application.
Why: Serves as the Backend-for-Frontend (BFF) proxy and static React asset host on Cloud Run.
How: Sets up FastAPI endpoints, handles IAP user authentication headers, resolves project access scoping, and proxies chat requests to the remote Agent Runtime or runs a local ADK fallback thread.
"""
# ruff: noqa: E402  # Setup logging suppressions early to catch import-time warnings from subsequent packages

import asyncio
import contextlib
import json
import logging
import os
import sys
import threading
import time
from collections.abc import AsyncIterator, Iterable
from typing import Any, ClassVar

# Ensure workspace root and agent/ directory are in sys.path so finops_agent resolves
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent")
)

from finops_agent.app_utils.logging_and_telemetry import setup_logging_suppressions

setup_logging_suppressions()

import google.auth
import google.cloud.logging
from a2a.server.tasks import InMemoryTaskStore
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from finops_agent.app_utils import services
from finops_agent.app_utils.a2a import attach_a2a_routes
from finops_agent.app_utils.cache_utils import (
    FORCE_REFRESH_TAG,
    compute_project_scope_hash,
    resolve_query_cache_ttl,
)
from finops_agent.app_utils.context import ALLOWED_PROJECTS_VAR
from finops_agent.app_utils.logging_and_telemetry import setup_telemetry
from finops_agent.app_utils.project_discovery import get_user_accessible_projects
from finops_agent.app_utils.typing import Feedback
from finops_agent.config import settings
from google.adk.cli.fast_api import get_fast_api_app
from google.adk.runners import Runner
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

load_dotenv()
setup_telemetry()
_, project_id = google.auth.default()

# Configure logging using standard Python library and cloud-logging backend
otel_to_cloud = (os.getenv("K_SERVICE") is not None) or (
    os.getenv("OTEL_TO_CLOUD", "false").lower() == "true"
)

log_level = os.getenv("LOG_LEVEL", settings.log_level).upper()

if otel_to_cloud:
    try:
        logging_client = google.cloud.logging.Client()
        logging_client.setup_logging()
    except Exception:
        # Fallback to local basic configuration if Cloud Logging client fails
        logging.basicConfig(
            level=log_level,
            format="%(asctime)s.%(msecs)03d - %(levelname)s - %(name)s - %(message)s",
            datefmt="%H:%M:%S",
            force=True,
        )
else:
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s.%(msecs)03d - %(levelname)s - %(name)s - %(message)s",
        datefmt="%H:%M:%S",
        force=True,
    )

logging.getLogger().setLevel(log_level)

setup_logging_suppressions()
logger = logging.getLogger(__name__)

background_tasks = set()

allow_origins = (
    os.getenv("ALLOW_ORIGINS", "").split(",")
    if os.getenv("ALLOW_ORIGINS")
    else [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ]
)

# Artifact bucket for ADK (created by Terraform, passed via env var)
logs_bucket_name = os.environ.get("LOGS_BUCKET_NAME")
AGENT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent")


class AppState:
    """Encapsulates persistent, lazy-initialised application state."""

    MAX_REMOTE_SESSIONS: ClassVar[int] = 1000
    remote_sessions: ClassVar[dict[str, str]] = {}
    _remote_session_lock: ClassVar[asyncio.Lock | None] = None
    remote_agent_engine: ClassVar[Any] = None
    remote_agent_engine_id: ClassVar[str | None] = None
    remote_agent_engine_location: ClassVar[str | None] = None
    _remote_engine_lock: ClassVar[asyncio.Lock | None] = None

    @classmethod
    def get_remote_session_lock(cls) -> asyncio.Lock:
        """Returns the lazy-initialised event-loop-safe Lock for remote session creation."""
        if cls._remote_session_lock is None:
            cls._remote_session_lock = asyncio.Lock()
        return cls._remote_session_lock

    @classmethod
    def get_remote_engine_lock(cls) -> asyncio.Lock:
        """Returns the lazy-initialised event-loop-safe Lock for remote engine initialisation."""
        if cls._remote_engine_lock is None:
            cls._remote_engine_lock = asyncio.Lock()
        return cls._remote_engine_lock

    @classmethod
    def reset_remote_agent_engine(cls) -> None:
        """Clears the cached remote Agent Runtime handle and its lock."""
        cls.remote_agent_engine = None
        cls.remote_agent_engine_id = None
        cls.remote_agent_engine_location = None
        cls._remote_engine_lock = None

    @classmethod
    async def get_remote_agent_engine(cls, agent_runtime_id: str, location: str) -> Any:
        """Returns a cached remote Agent Runtime handle, initialising it once on demand."""
        if (
            cls.remote_agent_engine is not None
            and cls.remote_agent_engine_id == agent_runtime_id
            and cls.remote_agent_engine_location == location
        ):
            return cls.remote_agent_engine
        async with cls.get_remote_engine_lock():
            if (
                cls.remote_agent_engine is not None
                and cls.remote_agent_engine_id == agent_runtime_id
                and cls.remote_agent_engine_location == location
            ):
                return cls.remote_agent_engine

            def _init_engine() -> Any:
                import vertexai

                client = vertexai.Client(location=location)
                return client.agent_engines.get(name=agent_runtime_id)

            engine = await asyncio.to_thread(_init_engine)
            cls.remote_agent_engine = engine
            cls.remote_agent_engine_id = agent_runtime_id
            cls.remote_agent_engine_location = location
            return engine

    @classmethod
    def set_remote_session(cls, user_email: str, session_id: str) -> None:
        """Stores a user's remote session ID in bounded LRU-like insertion order."""
        cls.remote_sessions.pop(user_email, None)
        cls.remote_sessions[user_email] = session_id
        while len(cls.remote_sessions) > cls.MAX_REMOTE_SESSIONS:
            oldest_user = next(iter(cls.remote_sessions))
            cls.remote_sessions.pop(oldest_user, None)


def _get_user_email(request: Request) -> str:
    """Extracts the authenticated user email from IAP headers.

    Falls back to ``settings.local_developer_email`` strictly in local dev mode
    (when neither ``K_SERVICE`` nor ``AGENT_RUNTIME_ID`` is set).
    """
    user_email = request.headers.get("X-Goog-Authenticated-User-Email", "")
    match user_email.split(":", 1):
        case ["accounts.google.com", email]:
            return email
        case ["mailto", email]:
            return email
        case [email] if email:
            return email
        case _:
            if os.getenv("K_SERVICE") or os.getenv("AGENT_RUNTIME_ID"):
                return ""
            from finops_agent.config import settings

            return settings.local_developer_email


def get_iap_user_key(request: Request) -> str:
    """Returns the IAP user email to key rate limits.

    Falls back to the client's remote IP address if the email is missing or empty.
    """
    user_email = request.headers.get("X-Goog-Authenticated-User-Email", "")
    email = ""
    match user_email.split(":", 1):
        case ["accounts.google.com", val]:
            email = val
        case ["mailto", val]:
            email = val
        case [val] if val:
            email = val

    if email:
        return email
    x_forwarded_for = request.headers.get("x-forwarded-for")
    if x_forwarded_for:
        return x_forwarded_for.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "127.0.0.1"


# Note: Local in-memory token-bucket storage backend assumes we are running a maximum
# of 1 Cloud Run instance (denial of wallet protection). If scaled horizontally
# to multiple instances in production, we must transition to a shared Redis / Memorystore backend.
limiter = Limiter(key_func=get_iap_user_key)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manages the startup and shutdown lifecycle of the FastAPI application.

    Initialises the ADK Runner or remote client dependencies, and maps them
    to the application state for global access.
    """
    agent_runtime_id = os.environ.get("AGENT_RUNTIME_ID")
    if not agent_runtime_id:
        # In local development mode (no remote AGENT_RUNTIME_ID set), we run the agent
        # locally within this FastAPI process. This requires importing and loading
        # the agent package, constructing the local Runner, and registering local A2A routes.
        logger.info("Starting BFF in LOCAL fallback mode. Initialising local agent...")
        from finops_agent.agent import app as adk_app
        from finops_agent.agent import root_agent

        runner = Runner(
            app=adk_app,
            session_service=services.get_session_service(),
            artifact_service=services.get_artifact_service(),
            auto_create_session=True,
        )
        app.state.runner = runner
        app.state.agent_app_name = adk_app.name
        await attach_a2a_routes(
            app,
            agent=root_agent,
            runner=runner,
            task_store=InMemoryTaskStore(),
            rpc_path=f"/a2a/{adk_app.name}",
        )
    else:
        # In production (Cloud Run), we bypass loading the local agent because the
        # cognitive loop runs inside the remote Agent Runtime. Bypassing local agent
        # instantiation saves memory, avoids importing heavy runtime/tool packages,
        # and eliminates redundant local A2A endpoints since A2A is managed by the remote runtime.
        logger.info(
            "Starting BFF in REMOTE mode. Routing queries to Agent Runtime: %s", agent_runtime_id
        )
        app.state.runner = None
        app.state.agent_app_name = "finops_agent"

    yield


app: FastAPI = get_fast_api_app(
    agents_dir=AGENT_DIR,
    web=False,
    artifact_service_uri=services.ARTIFACT_SERVICE_URI,
    allow_origins=allow_origins,
    session_service_uri=services.SESSION_SERVICE_URI,
    otel_to_cloud=otel_to_cloud,
    lifespan=lifespan,
)
app.title = "smart-gcp-finops-bff"
app.description = "BFF API for interacting with the FinOps Agent"
app.state.limiter = limiter
app.add_middleware(SlowAPIMiddleware)
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


@app.get("/api/status")
def get_status(request: Request) -> dict:
    """Returns the operational status and metadata of the agent and BFF API."""
    agent_runtime_id = os.environ.get("AGENT_RUNTIME_ID") or None
    agent_name = getattr(request.app.state, "agent_app_name", "finops_agent")
    payload = {
        "status": "ok",
        "agent_name": agent_name,
        "mode": "remote" if agent_runtime_id else "local",
    }
    if agent_runtime_id:
        payload["agent_runtime_id"] = agent_runtime_id
    return payload


@app.get("/api/dashboard")
@limiter.limit(settings.dashboard_rate_limit)
def get_dashboard(
    request: Request,
    clientDay: int | None = None,
    clientMonthDays: int | None = None,
    days: int = Query(default=30, ge=1, le=365),
    costBasis: str = Query(default="gross", pattern="^(gross|net)$"),
) -> dict:
    """Returns real-time executive dashboard metrics from BigQuery billing exports."""
    from finops_agent.app_utils.dashboard_data import get_actual_dashboard_metrics

    user_email = _get_user_email(request)
    if not user_email:
        raise HTTPException(status_code=401, detail="Authentication required.")

    try:
        allowed_projects = get_user_accessible_projects(user_email)
        return get_actual_dashboard_metrics(
            allowed_projects=allowed_projects,
            client_day=clientDay,
            client_month_days=clientMonthDays,
            days=days,
            cost_basis=costBasis,
        )
    except Exception as e:
        logger.error(f"Error compiling dashboard metrics: {e}")
        return {
            "costBasis": costBasis,
            "mtdSpend": 0.0,
            "mtdGrossSpend": 0.0,
            "mtdNetSpend": 0.0,
            "creditsTotal": 0.0,
            "mtdChange": 0.0,
            "forecast": 0.0,
            "forecastLabel": "Projected end-of-month",
            "anomaliesCount": 0,
            "zombieWaste": 0.0,
            "aiSpend": 0.0,
            "aiSharePct": 0.0,
            "serverlessSpend": 0.0,
            "serverlessSharePct": 0.0,
            "aiServerlessSpend": 0.0,
            "aiServerlessSharePct": 0.0,
            "biggestMover": None,
            "recentSpikes": [],
            "zombies": [],
        }


TOOL_FRIENDLY_NAMES: dict[str, str] = {
    "root_cause_analyst": "Root Cause Analyst",
    "billing_explorer": "Billing Explorer",
    "infrastructure_auditor": "Infrastructure Auditor",
    "cloud_advisor": "Cloud Advisor",
    "knowledge_assistant": "Knowledge Assistant",
    "get_today_top_services_and_usage": "Discovering Today's Active Services",
    "investigate_today_service_logs": "Auditing Today's Service Logs",
    "get_budget_status_and_alerts": "Evaluating Cloud Billing Budgets & Alerts",
    "get_precomputed_spend_analysis": "Analysing Spend and Cost Trends",
    "get_spike_forensics": "Running SKU & Hourly Spend Forensics",
    "get_ai_spend_forensics": "Analysing Gemini & AI Token Forensics",
    "get_cloud_run_forensics": "Investigating Cloud Run Revisions & Deploys",
    "get_top_bigquery_cost_jobs": "Scanning Top BigQuery Cost Jobs",
    "investigate_service_telemetry_window": "Correlating Historical Telemetry & Logs",
    "get_precomputed_root_cause": "Analysing Cost Spike Root Cause",
    "list_zombie_resources": "Scanning for Unused Zombie Assets",
    "get_cloud_recommendations": "Fetching Live Cloud Recommender Insights",
    "audit_cost_guardrails": "Auditing Cost Guardrails & Spend Caps",
    "get_cai_metadata_for_resources": "Retrieving Real-Time Asset Metadata",
    "get_cai_history_for_resource": "Auditing Configuration History",
    "execute_cached_bigquery_sql": "Querying GCP Cost Database",
    "finish_task": "Finalising Analysis",
    "get_session_value": "Retrieving Session Context",
    "set_session_value": "Saving Session Context",
}


def _get_friendly_tool_name(name: str) -> str:
    if not name:
        return "Tool"
    if name in TOOL_FRIENDLY_NAMES:
        return TOOL_FRIENDLY_NAMES[name]
    clean = name.replace("_mcp_server", "").replace("mcp_", "").replace("_", " ").strip()
    return clean.title()


_BFF_CHAT_CACHE: dict[str, tuple[float, float, str]] = {}
_BFF_CHAT_CACHE_LOCK = threading.Lock()
MAX_BFF_CHAT_CACHE_ENTRIES = 128
BFF_CHAT_CACHE_TTL_LIVE = 300  # 5 minutes for live/today/forecast/recommender queries
BFF_CHAT_CACHE_TTL_HISTORICAL = 3600  # 60 minutes for settled past-date investigations


def clear_bff_chat_cache() -> None:
    """Clears all cached BFF chat responses. Useful for testing."""
    with _BFF_CHAT_CACHE_LOCK:
        _BFF_CHAT_CACHE.clear()


def _build_bff_chat_cache_key(
    user_email: str, allowed_projects: Iterable[str], message: str
) -> str:
    """Builds a fail-closed, tenant- and scope-isolated cache key for chat responses."""
    scope_hash = compute_project_scope_hash(allowed_projects)
    norm_msg = " ".join((message or "").strip().lower().split())
    return f"{user_email.strip().lower()}::{scope_hash}::{norm_msg}"


def _resolve_chat_cache_ttl(message: str) -> int:
    """Returns 60m TTL for completed historical-date queries and 5m TTL for live/rolling queries."""
    return resolve_query_cache_ttl(
        message,
        live_ttl=BFF_CHAT_CACHE_TTL_LIVE,
        historical_ttl=BFF_CHAT_CACHE_TTL_HISTORICAL,
    )


def _extract_concatenated_json_events(err: Exception) -> tuple[list[dict[str, Any]], int]:
    """Recovers JSON event dicts when Agent Runtime concatenates SSE chunks.

    Returns ``(recovered_events, unparsed_tail_len)`` where ``unparsed_tail_len`` is the
    number of trailing characters left unparsed after a mid-stream decode error.
    """
    err_text = str(err)
    marker = "Failed to parse response as JSON. Raw response:"
    idx = err_text.find(marker)
    if idx == -1:
        return [], 0
    raw = err_text[idx + len(marker) :].lstrip()
    decoder = json.JSONDecoder()
    recovered: list[dict[str, Any]] = []
    pos = 0
    raw_len = len(raw)
    unparsed_tail_len = 0
    while pos < raw_len:
        while pos < raw_len and raw[pos].isspace():
            pos += 1
        if pos >= raw_len:
            break
        try:
            obj, next_pos = decoder.raw_decode(raw, pos)
        except json.JSONDecodeError:
            unparsed_tail_len = raw_len - pos
            break
        if isinstance(obj, dict):
            recovered.append(obj)
        pos = next_pos
    return recovered, unparsed_tail_len


# Custom SSE streaming chat endpoint with heartbeat
@app.post("/api/chat/stream")
@limiter.limit(settings.chat_rate_limit)
async def chat_stream(request: Request):
    """Streams the ADK agent chat responses to the frontend using Server-Sent Events (SSE).

    This handler supports two runtime streaming scenarios:
    1. Local SSE Streaming: Yields real-time partial text chunks from the local ADK runner.
    2. Remote SSE Streaming: Queries the remote Agent Runtime with ``streaming_mode: "sse"``
       and yields partial text chunks as they arrive while deduplicating trailing final chunks
       per LLM turn.

    Includes a 15-second heartbeat to prevent intermediate proxy or Cloud Run timeouts, plus
    a fail-closed tenant-scoped response cache (bypassed via ``force_refresh: true``).
    """
    body = await request.json()
    message = body.get("message", "")
    force_refresh = bool(body.get("force_refresh", False))

    # Resolve identity and allowed project scope BEFORE any cache lookup (fail-closed)
    user_email = _get_user_email(request)
    if not user_email:
        raise HTTPException(status_code=401, detail="Authentication required.")
    allowed_projects = get_user_accessible_projects(user_email)
    ALLOWED_PROJECTS_VAR.set(allowed_projects)
    cache_key = (
        _build_bff_chat_cache_key(user_email, allowed_projects, message)
        if allowed_projects and message and message.strip()
        else ""
    )

    agent_runtime_id = os.environ.get("AGENT_RUNTIME_ID")
    runner = request.app.state.runner

    async def event_generator():
        # Set the context variable in the generator context
        ALLOWED_PROJECTS_VAR.set(allowed_projects)

        if cache_key and not force_refresh:
            now_ts = time.time()
            hit_entry = None
            with _BFF_CHAT_CACHE_LOCK:
                expired_keys = [k for k, (_, exp, _) in _BFF_CHAT_CACHE.items() if now_ts > exp]
                for ek in expired_keys:
                    del _BFF_CHAT_CACHE[ek]
                if cache_key in _BFF_CHAT_CACHE:
                    hit_entry = _BFF_CHAT_CACHE.pop(cache_key)
                    _BFF_CHAT_CACHE[cache_key] = hit_entry
            if hit_entry is not None:
                created_at, _, cached_text = hit_entry
                age_seconds = max(0, int(now_ts - created_at))
                logger.info(
                    "BFF chat cache HIT (age=%ds, scope=%s)",
                    age_seconds,
                    cache_key.split("::", 2)[1] if "::" in cache_key else "",
                )
                yield (
                    "data: "
                    + json.dumps(
                        {
                            "reasoning": f"⚡ Served from cache ({age_seconds}s ago, 0 LLM tokens)\n",
                            "cached": True,
                            "cacheAgeSeconds": age_seconds,
                        }
                    )
                    + "\n\n"
                )
                yield (
                    "data: "
                    + json.dumps(
                        {
                            "text": cached_text,
                            "cached": True,
                            "cacheAgeSeconds": age_seconds,
                        }
                    )
                    + "\n\n"
                )
                return

        # Yield initial status/reasoning chunk
        initial_reasoning = (
            "Routing query...\n"
            if agent_runtime_id
            else "Step 1: Initialising dynamic billing table discovery...\nStep 2: Connected successfully. Spawning agent workflow...\n"
        )
        yield ("data: " + json.dumps({"reasoning": initial_reasoning}) + "\n\n")

        from google.adk.agents.run_config import RunConfig, StreamingMode
        from google.genai import types

        # Inject dynamic user security instruction into the prompt
        proj_list_str = (
            ", ".join(f"'{p}'" for p in allowed_projects) if allowed_projects else "'__NONE__'"
        )
        security_guard_prompt = (
            f"\n\n[SECURITY CONSTRAINT: You are acting on behalf of the user '{user_email}'. "
            f"This user only has access to the following projects: [{proj_list_str}]. "
            f"You MUST NOT query, summarize, or expose any billing details or resource properties "
            f"associated with any projects NOT in this list. When writing SQL queries, you MUST "
            f"restrict your filters to this project list (e.g. project.id IN ({proj_list_str})).]"
        )
        refresh_directive = f"\n\n{FORCE_REFRESH_TAG}" if force_refresh else ""
        augmented_message = message + refresh_directive + security_guard_prompt
        message_content = types.Content(role="user", parts=[types.Part(text=augmented_message)])

        event_queue = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def run_agent_in_thread():
            try:
                # Propagate context-local allowed projects list to the worker thread
                ALLOWED_PROJECTS_VAR.set(allowed_projects)
                for event in runner.run(
                    new_message=message_content,
                    user_id=user_email,
                    session_id=user_email,
                    run_config=RunConfig(streaming_mode=StreamingMode.SSE),
                ):
                    loop.call_soon_threadsafe(event_queue.put_nowait, event)
            except Exception as e:
                logger.exception("Error in background runner thread:")
                loop.call_soon_threadsafe(event_queue.put_nowait, e)
            finally:
                loop.call_soon_threadsafe(event_queue.put_nowait, None)

        stream_recovered = False

        async def run_remote_agent():
            try:
                from google.adk.errors.session_not_found_error import (
                    SessionNotFoundError,
                )
                from google.adk.events.event import Event

                location = os.environ.get("GOOGLE_CLOUD_REGION", "europe-west1")
                agent_engine = await AppState.get_remote_agent_engine(
                    agent_runtime_id=agent_runtime_id,
                    location=location,
                )

                async with AppState.get_remote_session_lock():
                    remote_session_id = AppState.remote_sessions.get(user_email)
                    if remote_session_id is None:
                        logger.debug("Creating new remote session for user %s", user_email)
                        session_obj = await agent_engine.async_create_session(user_id=user_email)
                        remote_session_id = (
                            session_obj.get("id")
                            if isinstance(session_obj, dict)
                            else getattr(session_obj, "id", None)
                        )
                        if not remote_session_id:
                            remote_session_id = str(session_obj)
                        AppState.set_remote_session(user_email, remote_session_id)
                        logger.debug("Created remote session ID: %s", remote_session_id)

                logger.debug(
                    "Starting remote query execution with session ID: %s",
                    remote_session_id,
                )
                try:
                    async for event_dict in agent_engine.async_stream_query(
                        message=augmented_message,
                        user_id=user_email,
                        session_id=remote_session_id,
                        run_config={"streaming_mode": "sse"},
                    ):
                        logger.debug("Received remote event payload: %s", event_dict)
                        event = Event.model_validate(event_dict)
                        await event_queue.put(event)
                except SessionNotFoundError:
                    logger.warning(
                        "Remote session not found/expired. Resetting session and retrying."
                    )
                    async with AppState.get_remote_session_lock():
                        AppState.remote_sessions.pop(user_email, None)
                    async for event_dict in agent_engine.async_stream_query(
                        message=augmented_message,
                        user_id=user_email,
                        run_config={"streaming_mode": "sse"},
                    ):
                        logger.debug("Received remote event payload (retry): %s", event_dict)
                        event = Event.model_validate(event_dict)
                        await event_queue.put(event)
            except Exception as e:
                nonlocal stream_recovered
                recovered_events, unparsed_tail_len = _extract_concatenated_json_events(e)
                if recovered_events:
                    from google.adk.events.event import Event

                    try:
                        validated_events = [
                            Event.model_validate(event_dict) for event_dict in recovered_events
                        ]
                    except Exception as val_err:
                        logger.error(
                            "Recovered JSON event validation failed (%s); forwarding original error.",
                            val_err,
                            exc_info=True,
                        )
                        logger.error(
                            "Exception in run_remote_agent background thread: %s", e, exc_info=True
                        )
                        await event_queue.put(e)
                    else:
                        stream_recovered = True
                        if unparsed_tail_len > 0:
                            logger.warning(
                                "Recovered %d concatenated JSON event(s) from Agent Runtime stream "
                                "(%d trailing byte(s) unparsed; skipping cache write).",
                                len(validated_events),
                                unparsed_tail_len,
                            )
                        else:
                            logger.warning(
                                "Recovered %d concatenated JSON event(s) from Agent Runtime stream "
                                "(skipping cache write).",
                                len(validated_events),
                            )
                        for event in validated_events:
                            await event_queue.put(event)
                else:
                    logger.error(
                        "Exception in run_remote_agent background thread: %s", e, exc_info=True
                    )
                    await event_queue.put(e)
            finally:
                logger.debug("Remote agent runner task completed.")
                await event_queue.put(None)

        if agent_runtime_id:
            task = asyncio.create_task(run_remote_agent())
            background_tasks.add(task)
            task.add_done_callback(background_tasks.discard)
        else:
            import threading

            threading.Thread(target=run_agent_in_thread, daemon=True).start()

        seen_function_calls = set()
        seen_function_responses = set()
        has_yielded_partial_for_turn = False
        seconds_passed = 0
        accumulated_text_parts: list[str] = []
        had_error = False
        client_disconnected = False
        while True:
            # Proactively check if client has disconnected (closes tab or refreshes)
            if await request.is_disconnected():
                logger.info("Client disconnected from chat stream.")
                client_disconnected = True
                break

            try:
                # Non-blocking wait for next event from the queue
                event = await asyncio.wait_for(event_queue.get(), timeout=1.0)
            except TimeoutError:
                seconds_passed += 1
                if seconds_passed >= 15:
                    yield ": heartbeat\n\n"
                    seconds_passed = 0
                continue

            if event is None:
                break

            if isinstance(event, Exception):
                had_error = True
                logger.error(f"Error in background runner: {event}")
                import traceback

                yield (
                    "data: "
                    + json.dumps({"reasoning": f"❌ Error: {event!s}\n{traceback.format_exc()}\n"})
                    + "\n\n"
                )
                yield (
                    "data: "
                    + json.dumps(
                        {
                            "text": (
                                "❌ Sorry, the FinSavant agent encountered an error while processing "
                                "your request. Expand **View agent workflow logs** above for "
                                "technical details."
                            )
                        }
                    )
                    + "\n\n"
                )
                break

            seconds_passed = 0

            # Stream real-time text chunks (skip internal subagent delegation reasoning)
            is_partial = getattr(event, "partial", False)
            if hasattr(event, "content") and event.content:
                has_subagent_call = False
                if hasattr(event, "get_function_calls") and event.get_function_calls():
                    subagents = {
                        "billing_explorer",
                        "infrastructure_auditor",
                        "cloud_advisor",
                        "knowledge_assistant",
                        "root_cause_analyst",
                    }
                    has_subagent_call = any(c.name in subagents for c in event.get_function_calls())

                if not has_subagent_call:
                    parts = event.content.parts if hasattr(event.content, "parts") else []
                    text_chunk = "".join(
                        part.text
                        for part in parts
                        if hasattr(part, "text")
                        and part.text
                        and getattr(part, "thought", False) is not True
                    )
                    if text_chunk:
                        if is_partial:
                            has_yielded_partial_for_turn = True
                            accumulated_text_parts.append(text_chunk)
                            yield "data: " + json.dumps({"text": text_chunk}) + "\n\n"
                        elif not has_yielded_partial_for_turn:
                            accumulated_text_parts.append(text_chunk)
                            yield "data: " + json.dumps({"text": text_chunk}) + "\n\n"
                if not is_partial and getattr(event.content, "parts", None):
                    has_yielded_partial_for_turn = False

            # Stream intermediate reasoning/tool status updates
            if hasattr(event, "status") and event.status:
                yield "data: " + json.dumps({"reasoning": f"{event.status}\n"}) + "\n\n"

            # Stream granular function calls and responses in flight (non-partial only to avoid
            # duplicate tool logs and premature turn resets during progressive SSE streaming).
            if not is_partial and hasattr(event, "get_function_calls"):
                try:
                    function_calls = event.get_function_calls()
                    if function_calls:
                        has_yielded_partial_for_turn = False
                    for fc in function_calls:
                        if fc and fc.name:
                            # Build a unique key for deduplication
                            args_str = ""
                            if hasattr(fc, "args") and fc.args:
                                try:
                                    args_str = json.dumps(fc.args, sort_keys=True)
                                except Exception:
                                    args_str = str(fc.args)
                            fc_id = getattr(fc, "id", "")
                            call_key = f"{fc.name}:{args_str}:{fc_id}"
                            if call_key not in seen_function_calls:
                                seen_function_calls.add(call_key)
                                fname = _get_friendly_tool_name(fc.name)
                                yield (
                                    "data: "
                                    + json.dumps(
                                        {"reasoning": f"⚙️ Tool Call: Invoking {fname}...\n"}
                                    )
                                    + "\n\n"
                                )
                except Exception:
                    pass

            if not is_partial and hasattr(event, "get_function_responses"):
                try:
                    function_responses = event.get_function_responses()
                    if function_responses:
                        has_yielded_partial_for_turn = False
                    for fr in function_responses:
                        if fr and fr.name:
                            # Build a unique key for deduplication
                            resp_str = ""
                            if hasattr(fr, "response") and fr.response:
                                try:
                                    resp_str = json.dumps(fr.response, sort_keys=True)
                                except Exception:
                                    resp_str = str(fr.response)
                            fr_id = getattr(fr, "id", "")
                            resp_key = f"{fr.name}:{resp_str}:{fr_id}"
                            if resp_key not in seen_function_responses:
                                seen_function_responses.add(resp_key)
                                fname = _get_friendly_tool_name(fr.name)
                                yield (
                                    "data: "
                                    + json.dumps(
                                        {
                                            "reasoning": f"✅ Tool Complete: {fname} response received\n"
                                        }
                                    )
                                    + "\n\n"
                                )
                except Exception:
                    pass

        if cache_key and not client_disconnected and not had_error and not stream_recovered:
            final_text = "".join(accumulated_text_parts)
            if (
                final_text.strip()
                and not final_text.lstrip().startswith("❌")
                and "finsavant agent encountered an error" not in final_text.lower()
            ):
                ttl = _resolve_chat_cache_ttl(message)
                now_ts = time.time()
                with _BFF_CHAT_CACHE_LOCK:
                    _BFF_CHAT_CACHE.pop(cache_key, None)
                    _BFF_CHAT_CACHE[cache_key] = (now_ts, now_ts + ttl, final_text)
                    while len(_BFF_CHAT_CACHE) > MAX_BFF_CHAT_CACHE_ENTRIES:
                        _BFF_CHAT_CACHE.pop(next(iter(_BFF_CHAT_CACHE)))
                logger.info(
                    "BFF chat cache WRITE (ttl=%ds, scope=%s)",
                    ttl,
                    cache_key.split("::", 2)[1] if "::" in cache_key else "",
                )

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.post("/feedback")
@limiter.limit(settings.feedback_rate_limit)
def collect_feedback(request: Request, feedback: Feedback) -> dict[str, str]:
    """Collects and logs user feedback for agent responses.

    This endpoint is triggered when a user interacts with the feedback controls
    (thumbs up/down, optional text comments) in the React chat UI. The feedback
    data includes the session ID, query context, and satisfaction score.

    Logs are structured to enable downstream telemetry ingestion, quality
    audits, and training set curation for model evaluation and tuning.
    """
    logger.info(
        "Feedback received: %s",
        feedback.model_dump(),
        extra={"json_fields": feedback.model_dump()},
    )
    return {"status": "success"}


# Serve the static pre-compiled React frontend SPA assets in production
FRONTEND_DIST = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "frontend", "dist"))


def _serve_spa_path(fallback_path: str, dist_dir: str = FRONTEND_DIST) -> FileResponse:
    """Serves static SPA assets or ``index.html`` with ``no-cache`` headers and path containment."""
    if (
        fallback_path.startswith("api")
        or fallback_path.startswith("events")
        or fallback_path.startswith("feedback")
        or fallback_path.startswith("docs")
        or fallback_path.startswith("openapi.json")
    ):
        raise HTTPException(status_code=404, detail="Endpoint not found")

    index_file = os.path.join(dist_dir, "index.html")
    no_cache_headers = {"Cache-Control": "no-cache, no-store, must-revalidate"}
    real_dist = os.path.realpath(dist_dir)
    real_index = os.path.realpath(index_file)
    file_path = os.path.join(dist_dir, fallback_path)
    real_file = os.path.realpath(file_path)

    if real_file == real_index and os.path.isfile(real_index):
        return FileResponse(index_file, headers=no_cache_headers)
    if real_file.startswith(real_dist + os.sep) and os.path.isfile(real_file):
        return FileResponse(real_file)
    if os.path.exists(index_file):
        return FileResponse(index_file, headers=no_cache_headers)
    raise HTTPException(status_code=404, detail="Index file not found")


if os.path.exists(FRONTEND_DIST):
    # Mount the /assets static assets subfolder
    app.mount(
        "/assets",
        StaticFiles(directory=os.path.join(FRONTEND_DIST, "assets")),
        name="assets",
    )

    # Catch-all route to serve the SPA index.html for any frontend navigation paths
    @app.get("/{fallback_path:path}")
    async def spa_fallback(fallback_path: str):
        return _serve_spa_path(fallback_path)
