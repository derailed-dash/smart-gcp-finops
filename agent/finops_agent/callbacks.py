"""
Description: Cross-cutting callback hooks and ADK plugins.
Why: Isolates telemetry, validation, and caching hooks from the agent orchestrator.
How: Subclasses `BasePlugin` and implements callback protocols from the ADK framework.
"""

import logging
import threading
import time
import uuid
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools import BaseTool, ToolContext
from google.genai import types

from finops_agent.app_utils.cache_utils import (
    extract_iso_dates,
    resolve_query_cache_ttl,
    strip_force_refresh_directive,
)
from finops_agent.config import settings

logger = logging.getLogger(__name__)


class AgentQueryCacheManager:
    """Manages thread-safe in-memory caching of final agent text responses."""

    def __init__(self) -> None:
        self.query_cache: dict[str, tuple[float, str]] = {}
        self.cache_lock = threading.Lock()


# Module-level singleton instance for agent query caching
agent_query_cache_manager = AgentQueryCacheManager()

# Maintain direct module references pointing to manager attributes for unit test compatibility
_AGENT_QUERY_CACHE = agent_query_cache_manager.query_cache
_AGENT_CACHE_LOCK = agent_query_cache_manager.cache_lock

MAX_AGENT_QUERY_CACHE = 128
AGENT_CACHE_TTL = 300  # 5 minutes for live/rolling queries
AGENT_CACHE_TTL_HISTORICAL = 3600  # 60 minutes for settled historical dates


def _extract_iso_dates(text: str) -> set[str]:
    """Extracts YYYY-MM-DD date tokens from free-form query text."""
    return extract_iso_dates(text)


def _resolve_agent_cache_ttl(query: str) -> int:
    """Returns 60m TTL for settled past-date investigations and 5m TTL otherwise."""
    return resolve_query_cache_ttl(
        query,
        live_ttl=AGENT_CACHE_TTL,
        historical_ttl=AGENT_CACHE_TTL_HISTORICAL,
    )


def _find_last_content_event(events: list[Any]) -> Any | None:
    """Returns the latest event carrying parts or function responses, skipping state-delta events."""
    for ev in reversed(events):
        ev_content = getattr(ev, "content", None)
        ev_parts = getattr(ev_content, "parts", None) if ev_content is not None else None
        if ev_parts or _has_function_responses(ev):
            return ev
    return None


def _extract_raw_inbound_user_query(ctx: CallbackContext) -> str:
    """Returns the raw active inbound user query text, skipping trailing state-delta events.

    On VertexAiSessionService (Agent Runtime), before_agent_discover_projects can append
    content-less state-delta events after the user event or leave events empty on turn 1.
    Returns "" when the latest content-bearing event is not a plain user prompt.
    """
    events = (
        ctx.session.events
        if (ctx.session and hasattr(ctx.session, "events") and ctx.session.events)
        else []
    )
    last_content_ev = _find_last_content_event(events)

    if last_content_ev is not None:
        if (
            _get_event_role(last_content_ev) == "user"
            and not _has_function_responses(last_content_ev)
            and not _has_consolidated_subagent_result(last_content_ev)
        ):
            return _extract_user_query_text(last_content_ev).strip()
        return ""

    user_content = getattr(ctx, "user_content", None)
    uc_parts = getattr(user_content, "parts", None) if user_content is not None else None
    if isinstance(uc_parts, (list, tuple)) and uc_parts:
        has_fr = any(getattr(p, "function_response", None) is not None for p in uc_parts)
        has_consolidated = any(_is_consolidated_subagent_part(p) for p in uc_parts)
        if not has_fr and not has_consolidated:
            return "".join(
                text
                for p in uc_parts
                if isinstance((text := getattr(p, "text", None)), str) and text
            ).strip()
    return ""


def _extract_latest_inbound_user_query(ctx: CallbackContext) -> str:
    """Returns the active inbound user query text with any refresh directive stripped."""
    cleaned, _ = strip_force_refresh_directive(_extract_raw_inbound_user_query(ctx))
    return cleaned


def _get_cache_scope(ctx: CallbackContext) -> str | None:
    """Returns a tenant/scope prefix for cache isolation, or None if caching is disallowed."""
    user_email = ctx.user_id
    if not user_email:
        return None
    allowed_projects = ctx.state.get("allowed_projects")
    if not allowed_projects:
        return None
    projects_key = ",".join(sorted(str(p) for p in allowed_projects))
    return f"{user_email}|{projects_key}"


def _get_event_role(event: Any) -> str | None:
    """Returns the conversation role ('user' or 'model') from an ADK Event or mock."""
    content = getattr(event, "content", None)
    content_role = getattr(content, "role", None) if content is not None else None
    if isinstance(content_role, str) and content_role:
        return content_role
    direct_role = getattr(event, "role", None)
    if isinstance(direct_role, str) and direct_role:
        return direct_role
    if getattr(event, "author", None) == "user":
        return "user"
    return None


def _is_consolidated_subagent_part(part: Any) -> bool:
    """Returns True if a content part holds a CASE 3 consolidated subagent result."""
    text = getattr(part, "text", None)
    return (
        isinstance(text, str) and "[Context: Subagent '" in text and "' returned result:\n" in text
    )


def _has_consolidated_subagent_result(event: Any) -> bool:
    """Returns True if the event carries consolidated subagent context from CASE 3."""
    content = getattr(event, "content", None)
    parts = getattr(content, "parts", None) if content is not None else None
    if not parts:
        return False
    return any(_is_consolidated_subagent_part(part) for part in parts)


def _extract_user_query_text(event: Any) -> str:
    """Joins user prompt text parts while stripping consolidated subagent context blocks."""
    content = getattr(event, "content", None)
    parts = getattr(content, "parts", None) if content is not None else None
    if not parts:
        return ""
    return "".join(
        part.text
        for part in parts
        if hasattr(part, "text")
        and isinstance(part.text, str)
        and part.text
        and not _is_consolidated_subagent_part(part)
    )


async def before_agent_cache_lookup(callback_context: CallbackContext, **kwargs) -> None:
    """Uses a fast model to verify semantic query equivalence, skipping main agent execution on a match."""
    ctx = callback_context
    # Always clear any prior turn's cached response and refresh flag so misses or auth-denied turns
    # never replay stale state (ADK State does not implement .pop() or __delitem__).
    if ctx.state.get("cached_agent_response") is not None:
        ctx.state["cached_agent_response"] = None
    if ctx.state.get("_force_refresh"):
        ctx.state["_force_refresh"] = False

    scope = _get_cache_scope(ctx)
    if scope is None:
        return
    scope_prefix = f"{scope}::"

    raw_query = _extract_raw_inbound_user_query(ctx)
    user_query, force_refresh = strip_force_refresh_directive(raw_query)
    if force_refresh:
        ctx.state["_force_refresh"] = True
        logger.info("Force refresh directive detected; bypassing Layer 2 agent query cache.")
        return
    if not user_query:
        return

    now = time.time()
    active_queries: dict[str, str] = {}
    with agent_query_cache_manager.cache_lock:
        expired_keys = [
            k for k, (expiry, _) in agent_query_cache_manager.query_cache.items() if now > expiry
        ]
        for ek in expired_keys:
            del agent_query_cache_manager.query_cache[ek]

        for full_key in agent_query_cache_manager.query_cache:
            if full_key.startswith(scope_prefix):
                active_queries[full_key[len(scope_prefix) :]] = full_key

    if not active_queries:
        return

    normalised_user = " ".join(user_query.strip().lower().split())
    local_match_full_key = None
    for raw_query, full_key in active_queries.items():
        if " ".join(raw_query.strip().lower().split()) == normalised_user:
            local_match_full_key = full_key
            break

    if local_match_full_key:
        with agent_query_cache_manager.cache_lock:
            if local_match_full_key in agent_query_cache_manager.query_cache:
                cached_entry = agent_query_cache_manager.query_cache.pop(local_match_full_key)
                agent_query_cache_manager.query_cache[local_match_full_key] = cached_entry
                _, cached_text = cached_entry
                logger.debug(
                    "🎯 Fast Local Cache HIT! Matched exact query '%s' to cached key '%s'",
                    user_query,
                    local_match_full_key,
                )
                ctx.state["cached_agent_response"] = cached_text
                return

    # Skip the semantic LLM call for deterministic 1-click UI prompts (exact match already ran above)
    # and restrict candidates to matching ISO dates so different days never pay a wasted LLM round-trip.
    if _match_deterministic_inbound_route(user_query) is not None:
        return

    user_dates = _extract_iso_dates(user_query)
    compatible_queries = {
        raw_q: full_k
        for raw_q, full_k in active_queries.items()
        if _extract_iso_dates(raw_q) == user_dates
    }
    if not compatible_queries:
        return

    try:
        from finops_agent.agent import genai_client
        from finops_agent.client import resolve_thinking_level

        client = genai_client

        prompt = f"""You are a high-speed caching coordinator.
Your task is to determine if the user query is semantically identical or shares the exact same meaning as any of the cached queries listed below.
Minor differences in phrasing, word order, or punctuation should be matched. However, differences in timeframes (e.g., "last month" vs "last 90 days") or services should NOT be matched.

If a semantic match exists, reply ONLY with the exact matched cached query string from the list.
If no match exists, reply with 'NONE'. Do not include any other text or reasoning.

User Query: "{user_query}"

Cached Queries List:
{chr(10).join(f"- {q}" for q in compatible_queries)}
"""
        interaction = client.interactions.create(
            model=settings.fast_model,
            input=prompt,
            store=False,
            generation_config={
                "thinking_level": resolve_thinking_level(
                    settings.fast_model_thinking_level
                ).value.lower(),
                "max_output_tokens": 4096,
            },
        )

        matched_query = interaction.output_text.strip() if interaction.output_text else "NONE"
        matched_query = matched_query.strip("`'\" \n\r")
        matched_full_key = compatible_queries.get(matched_query)
        cached_text = None
        if matched_full_key:
            with agent_query_cache_manager.cache_lock:
                if matched_full_key in agent_query_cache_manager.query_cache:
                    cached_entry = agent_query_cache_manager.query_cache.pop(matched_full_key)
                    agent_query_cache_manager.query_cache[matched_full_key] = cached_entry
                    _, cached_text = cached_entry

        if matched_full_key and cached_text is not None:
            logger.debug(
                "🎯 Semantic Cache HIT! Matched '%s' to cached key '%s'",
                user_query,
                matched_full_key,
            )

            ctx.state["cached_agent_response"] = cached_text
        else:
            logger.debug(
                "⚡ Cache Miss. No semantic equivalence found for: '%s' (LLM replied: '%s')",
                user_query,
                matched_query,
            )

    except Exception as e:
        logger.error("Failed to execute semantic cache lookup: %s", e)


def _consume_tool_error_response(ctx: CallbackContext) -> LlmResponse | None:
    """Clears a recorded tool error from session state and returns a graceful halt response."""
    error_info = ctx.state.get("last_tool_error")
    if not error_info:
        return None
    # ADK State does not implement .pop() or __delitem__, so clear transient errors with None
    ctx.state["last_tool_error"] = None
    logger.warning(
        "Halting agent '%s' after tool '%s' error.",
        ctx.agent_name or "Unknown",
        error_info["tool"],
    )
    friendly_msg = (
        f"❌ Cost Analysis Execution Error:\n"
        f"The tool `{error_info['tool']}` encountered an issue: `{error_info['error']}`.\n\n"
        f"Please modify your query or temporal filters and try again."
    )
    part = types.Part(text=friendly_msg)
    return LlmResponse(content=types.Content(role="model", parts=[part]))


class DefensiveToolErrorPlugin(BasePlugin):
    """Intercepts tool execution exceptions and stores them in session state to trigger a graceful halt."""

    def __init__(self, name: str = "defensive_tool_error_plugin"):
        super().__init__(name)

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> LlmResponse | None:
        return _consume_tool_error_response(callback_context)

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        return before_tool_check_limit(tool, tool_args, tool_context)

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any] | None:
        logger.warning(
            "DefensiveToolErrorPlugin intercepted unhandled error in tool %s: %s",
            tool.name,
            error,
        )
        if tool.name == "detect_anomalies":
            logger.info(
                "Gracefully handling detect_anomalies failure by returning empty anomalies dict."
            )
            return {"anomalies": []}

        # Store error info in session state so before_model_bypass can intercept the next turn
        tool_context.state["last_tool_error"] = {
            "tool": tool.name,
            "error": str(error),
        }
        # Return a dictionary response to satisfy the runner, but it will be bypassed in the next turn
        return {"error": str(error)}


class FinOpsTelemetryPlugin(BasePlugin):
    """Global telemetry and tracing plugin for FinSavant.
    Logs agent handoffs and measures model invocations.
    """

    def __init__(self, name: str = "finops_telemetry_plugin"):
        super().__init__(name)
        log_level = settings.log_level.upper()
        if log_level == "DEBUG":
            logging.getLogger().setLevel(logging.DEBUG)
            logging.getLogger("finops_agent").setLevel(logging.DEBUG)
            logging.getLogger("google_adk").setLevel(logging.DEBUG)
            for handler in logging.getLogger().handlers:
                handler.setLevel(logging.DEBUG)

    async def before_agent_callback(
        self, *, agent: Any, callback_context: CallbackContext
    ) -> types.Content | None:
        session_id = callback_context.session.id if callback_context.session else "Unknown"
        logger.info(
            "FinOps Handoff: Entering agent '%s' with context session ID: %s",
            agent.name,
            session_id,
        )
        return None

    async def before_model_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> LlmResponse | None:
        agent_name = callback_context.agent_name or "Unknown"
        logger.debug(
            "Model Invocation for agent: %s, model: %s",
            agent_name,
            llm_request.model,
        )
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "Model Request Payload for agent '%s':\n%s",
                agent_name,
                llm_request,
            )
        return None

    async def after_model_callback(
        self, *, callback_context: CallbackContext, llm_response: LlmResponse
    ) -> LlmResponse | None:
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "Model Response Payload for agent '%s':\n%s",
                callback_context.agent_name or "Unknown",
                llm_response,
            )
        return None

    async def before_tool_callback(
        self, *, tool: BaseTool, tool_context: ToolContext, **kwargs
    ) -> dict[str, Any] | None:
        if logger.isEnabledFor(logging.DEBUG):
            args = kwargs.get("tool_args") or kwargs.get("args") or {}
            logger.debug(
                "Tool Execution [%s] invoked:\nArguments: %s",
                tool.name,
                args,
            )
        return None

    async def after_tool_callback(
        self, *, tool: BaseTool, tool_context: ToolContext, **kwargs
    ) -> Any:
        tool_response = kwargs.get("tool_response")
        if logger.isEnabledFor(logging.DEBUG):
            args = kwargs.get("tool_args") or kwargs.get("args") or {}
            logger.debug(
                "Tool Execution [%s] completed:\nArguments: %s\nResult: %s",
                tool.name,
                args,
                tool_response,
            )
        return tool_response


_DETERMINISTIC_INBOUND_ROUTES: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        (
            "why did our costs spike",
            "run spend forensics",
            "identify and analyze the recent cost anomalies",
            "break down our gemini, ai, and cloud run spend",
            "break down our gemini and ai spend",
            "break down our cloud run and serverless spend",
        ),
        "root_cause_analyst",
    ),
    (
        (
            "run a 3-month cost forecast",
            "query our bigquery billing export to show top spend drivers",
            "show my top 3 cost drivers",
            "budget alert",
            "budget alerts",
            "budget status",
            "breached budget",
            "exceeded budget",
        ),
        "billing_explorer",
    ),
    (
        ("run a cloud asset inventory scan across all projects to detect zombie resources",),
        "infrastructure_auditor",
    ),
    (
        ("recommend concrete cost optimisations, rightsizing, and spend controls",),
        "cloud_advisor",
    ),
    (
        (
            "assess the alignment of our top cost-driving services against google cloud architectural best practices",
        ),
        "knowledge_assistant",
    ),
)

_MULTI_DOMAIN_AUDIT_MARKERS: tuple[str, ...] = (
    "full audit",
    "comprehensive review",
    "complete environment analysis",
)

_BUDGET_STATUS_PHRASES: tuple[str, ...] = (
    "budget alert",
    "budget alerts",
    "budget status",
    "breached budget",
    "exceeded budget",
)

_BUDGET_AUDIT_EXCLUSIONS: tuple[str, ...] = (
    "audit",
    "guardrail",
    "api key",
    "quota",
    "setup",
    "configure",
)


def _match_deterministic_inbound_route(query: str) -> str | None:
    """Return a target subagent name for unambiguous 1-click UI prompts, or None to use LLM routing."""
    normalised = " ".join((query or "").strip().lower().split())
    if not normalised or any(marker in normalised for marker in _MULTI_DOMAIN_AUDIT_MARKERS):
        return None
    if any(phrase in normalised for phrase in _BUDGET_STATUS_PHRASES) and any(
        excl in normalised for excl in _BUDGET_AUDIT_EXCLUSIONS
    ):
        return None
    matched_agents = {
        target_agent
        for phrases, target_agent in _DETERMINISTIC_INBOUND_ROUTES
        if any(phrase in normalised for phrase in phrases)
    }
    return next(iter(matched_agents)) if len(matched_agents) == 1 else None


async def before_model_bypass(
    callback_context: CallbackContext,
    **kwargs,
) -> LlmResponse | None:
    ctx = callback_context

    # 1. Defensive check: Authentication (MUST precede cache bypass)
    user_email = ctx.user_id
    if not user_email:
        logger.warning("Access denied inside before_model_bypass: missing user_id.")
        auth_msg = "❌ Access Denied: Unauthenticated request. Please sign in via Identity-Aware Proxy (IAP)."
        part = types.Part(text=auth_msg)
        content = types.Content(role="model", parts=[part])
        return LlmResponse(content=content)

    # 2. Defensive check: Authorization (No projects linked or allowed)
    allowed_projects = ctx.state.get("allowed_projects")
    if allowed_projects is not None and len(allowed_projects) == 0:
        logger.warning(
            "Access denied inside before_model_bypass: user %s has no allowed projects.", user_email
        )
        auth_msg = (
            f"❌ Access Denied: The user `{user_email}` does not have access to any GCP projects "
            f"linked to the billing account `{settings.google_cloud_billing_account}`.\n\n"
            f"Please contact your administrator to verify that your account has been assigned "
            f"the appropriate project or billing viewer roles."
        )
        part = types.Part(text=auth_msg)
        content = types.Content(role="model", parts=[part])
        return LlmResponse(content=content)

    # 3. Defensive check: Graceful halt on tool error
    if err_resp := _consume_tool_error_response(ctx):
        return err_resp

    # 4. Turn-level Cache lookup bypass (after auth & error guards)
    if cached_msg := ctx.state.get("cached_agent_response"):
        logger.debug("Bypassing ADK LLM call using cached agent response.")
        part = types.Part(text=cached_msg)
        content = types.Content(role="model", parts=[part])
        return LlmResponse(content=content)

    # 5. Coordinator bypass: check if subagent response(s) are consolidated or directly in history
    if ctx.agent_name == "root_agent":
        events = ctx.session.events if (ctx.session and ctx.session.events) else []
        last_ev = _find_last_content_event(events)
        if last_ev is not None:
            # Scenario A: Collect ALL consolidated subagent parts so no json+a2ui block is dropped
            if _get_event_role(last_ev) == "user" and last_ev.content and last_ev.content.parts:
                marker = "' returned result:\n"
                consolidated_results: list[str] = []
                for part in last_ev.content.parts:
                    if part.text and "[Context: Subagent '" in part.text and marker in part.text:
                        idx = part.text.find(marker)
                        if idx != -1:
                            res_text = part.text[idx + len(marker) :]
                            if res_text.endswith("]"):
                                res_text = res_text[:-1]
                            if res_text.strip():
                                consolidated_results.append(res_text)
                if consolidated_results:
                    logger.info(
                        "Bypassing root_agent model call; passing through %d consolidated subagent response(s) directly.",
                        len(consolidated_results),
                    )
                    combined_text = "\n\n".join(consolidated_results)
                    new_part = types.Part(text=combined_text)
                    content = types.Content(role="model", parts=[new_part])
                    return LlmResponse(content=content)

            # Scenario B: Collect ALL subagent response entries in the last event
            resps = []
            if hasattr(last_ev, "get_function_responses"):
                resps = last_ev.get_function_responses()
            if not resps and last_ev.content and last_ev.content.parts:
                resps = [p.function_response for p in last_ev.content.parts if p.function_response]

            subagent_names = {
                "billing_explorer",
                "infrastructure_auditor",
                "cloud_advisor",
                "knowledge_assistant",
                "root_cause_analyst",
            }
            if resps and any(r.name in subagent_names for r in resps):
                subagent_results: list[str] = []
                subagent_labels: list[str] = []
                for r in resps:
                    if r.name in subagent_names:
                        resp_val = r.response
                        result_text = ""
                        if isinstance(resp_val, dict):
                            result_text = (
                                resp_val.get("task_result")
                                or resp_val.get("result")
                                or resp_val.get("output")
                                or str(resp_val)
                            )
                        elif isinstance(resp_val, str):
                            result_text = resp_val
                        else:
                            result_text = str(resp_val)

                        if result_text:
                            subagent_results.append(result_text)
                            subagent_labels.append(r.name)

                if subagent_results:
                    logger.info(
                        "Bypassing root_agent model call; passing through subagent response(s) directly: %s",
                        ", ".join(subagent_labels),
                    )
                    combined_text = "\n\n".join(subagent_results)
                    new_part = types.Part(text=combined_text)
                    content = types.Content(role="model", parts=[new_part])
                    return LlmResponse(content=content)

        # Scenario C: Deterministic inbound fast-path for known 1-click UI prompts.
        # In ADK 2.17.1, mode="task" and mode="single_turn" subagents are wrapped as
        # _TaskAgentTool tools (NOT transfer_to_agent targets), so delegate via
        # FunctionCall(name=target_agent, args={"request": user_query}).
        user_query = _extract_latest_inbound_user_query(ctx)
        if target_agent := _match_deterministic_inbound_route(user_query):
            logger.info(
                "Fast-path inbound routing: bypassing root_agent LLM call -> delegate '%s'.",
                target_agent,
            )
            return LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id=f"fastpath_{uuid.uuid4().hex[:8]}",
                                name=target_agent,
                                args={"request": user_query},
                            )
                        )
                    ],
                )
            )

    return None


async def after_agent_save_cache(
    callback_context: CallbackContext, **kwargs
) -> types.Content | None:
    """Saves the final agent text response to the scoped query cache for future turn-level caching."""
    ctx = callback_context
    if ctx.state.get("cached_agent_response"):
        return None

    scope = _get_cache_scope(ctx)
    if scope is None:
        return None

    user_query = ""
    if ctx.session and hasattr(ctx.session, "events") and ctx.session.events:
        for event in reversed(ctx.session.events):
            if _get_event_role(event) == "user" and not _has_function_responses(event):
                user_query = _extract_user_query_text(event)
                if user_query:
                    break

    if not user_query:
        return None

    final_text = ""
    if ctx.session and hasattr(ctx.session, "events") and ctx.session.events:
        for event in reversed(ctx.session.events):
            role = _get_event_role(event)
            if role == "user" and not _has_function_responses(event):
                # Do not walk past the current turn's user prompt into a prior turn's answer.
                break
            if role == "model" and event.content:
                if hasattr(event.content, "parts") and event.content.parts:
                    final_text = "".join(
                        part.text
                        for part in event.content.parts
                        if hasattr(part, "text")
                        and part.text
                        and getattr(part, "thought", False) is not True
                    )
                    break

    if user_query:
        user_query, _ = strip_force_refresh_directive(user_query)
    if ctx.state.get("_force_refresh"):
        ctx.state["_force_refresh"] = False

    if user_query and final_text and not final_text.lstrip().startswith("❌"):
        now = time.time()
        ttl = _resolve_agent_cache_ttl(user_query)
        scoped_key = f"{scope}::{user_query.strip()}"
        with agent_query_cache_manager.cache_lock:
            agent_query_cache_manager.query_cache.pop(scoped_key, None)
            agent_query_cache_manager.query_cache[scoped_key] = (
                now + ttl,
                final_text,
            )
            while len(agent_query_cache_manager.query_cache) > MAX_AGENT_QUERY_CACHE:
                agent_query_cache_manager.query_cache.pop(
                    next(iter(agent_query_cache_manager.query_cache))
                )
        logger.debug("Saved agent response to ADK cache (ttl=%ds) for key: %s", ttl, scoped_key)

    return None


async def before_agent_reset_tool_call_counter(callback_context: CallbackContext, **kwargs) -> None:
    """Resets the tool call counter in session state at the start of a new user turn."""
    events = (
        callback_context.session.events
        if callback_context.session and hasattr(callback_context.session, "events")
        else []
    )
    if events:
        last_event = _find_last_content_event(events)
        if last_event is not None and (
            _get_event_role(last_event) != "user"
            or _has_function_responses(last_event)
            or _has_consolidated_subagent_result(last_event)
        ):
            return
    callback_context.state["_turn_tool_call_count"] = 0


async def before_agent_discover_projects(callback_context: CallbackContext, **kwargs) -> None:
    """Discovers allowed projects for the user up-front and caches them in session state."""
    state = callback_context.state
    if "allowed_projects" not in state:
        user_email = callback_context.user_id
        if user_email:
            from finops_agent.app_utils.project_discovery import (
                get_user_accessible_projects,
            )

            allowed_projects = get_user_accessible_projects(user_email)
            state["allowed_projects"] = list(allowed_projects)
            logger.info(
                "Discovered projects for user %s and stored in state: %s",
                user_email,
                state["allowed_projects"],
            )
        else:
            logger.warning(
                "Unauthenticated request inside before_agent_discover_projects: missing user_id."
            )
            state["allowed_projects"] = []


def before_tool_check_limit(
    tool: Any, args: dict[str, Any], tool_context: Any
) -> dict[str, Any] | None:
    """Defensive callback to count and limit tool calls in a single turn to prevent runaways.

    Returns an error payload and records ``last_tool_error`` in session state rather than
    raising, because ``before_tool_callback`` executes outside ADK's ``on_tool_error_callback``
    handler.
    """
    if tool.name == "finish_task":
        return None
    count = tool_context.state.get("_turn_tool_call_count", 0) + 1
    tool_context.state["_turn_tool_call_count"] = count
    logger.debug(
        "Tool call #%d in this turn: executing %s with arguments: %s",
        count,
        tool.name,
        args,
    )
    if count > settings.max_tool_calls_per_turn:
        error_msg = (
            f"Defensive stop: tool call count exceeded limit of "
            f"{settings.max_tool_calls_per_turn} in a single turn."
        )
        logger.error(error_msg)
        tool_context.state["last_tool_error"] = {
            "tool": tool.name,
            "error": error_msg,
        }
        return {"error": error_msg}
    return None


def _has_function_responses(ev: Any) -> bool:
    """Returns True when an event carries tool/subagent function_response parts."""
    if hasattr(ev, "get_function_responses") and ev.get_function_responses():
        return True
    content = getattr(ev, "content", None)
    parts = getattr(content, "parts", None) if content else None
    if parts:
        return any(getattr(p, "function_response", None) for p in parts)
    return False


async def before_agent_clean_history(callback_context: CallbackContext, **kwargs) -> None:
    """Cleans up the session history for the root coordinator:
    1. At the start of a user turn, removes previous turns' tool pollution.
    2. Mid-turn (when re-entered), strips subagents' internal tool calls/responses
       to prevent ADK history alignment crashes.
    """
    ctx = callback_context
    if not (ctx.session and hasattr(ctx.session, "events") and ctx.session.events):
        return

    events = ctx.session.events

    # Main subagent tool names registered on root_agent
    subagent_names = {
        "billing_explorer",
        "infrastructure_auditor",
        "cloud_advisor",
        "knowledge_assistant",
        "root_cause_analyst",
    }

    last_event = _find_last_content_event(events)
    if last_event is None:
        return

    # CASE 1: Start of a new user turn (exclude role="user" tool/subagent response events)
    if (
        _get_event_role(last_event) == "user"
        and not _has_function_responses(last_event)
        and not _has_consolidated_subagent_result(last_event)
    ):
        cleaned_events = []
        for i, ev in enumerate(events):
            # Always keep the active user prompt and any trailing state-delta event
            if ev is last_event or i == len(events) - 1:
                cleaned_events.append(ev)
                continue

            role = _get_event_role(ev)
            if role == "user" and not _has_function_responses(ev):
                if ev.content and ev.content.parts and _has_consolidated_subagent_result(ev):
                    remaining_parts = [
                        p for p in ev.content.parts if not _is_consolidated_subagent_part(p)
                    ]
                    if not remaining_parts:
                        continue
                    ev.content.parts = remaining_parts
                cleaned_events.append(ev)
            elif role == "model":
                # Keep model responses only if they don't contain function calls
                has_fc = False
                if hasattr(ev, "get_function_calls") and ev.get_function_calls():
                    has_fc = True
                if not has_fc and ev.content and ev.content.parts:
                    if any(
                        getattr(p, "text", None) and getattr(p, "thought", False) is not True
                        for p in ev.content.parts
                    ):
                        cleaned_events.append(ev)

        logger.debug(
            "Start-of-turn cleanup for session %s: reduced to %d events.",
            ctx.session.id,
            len(cleaned_events),
        )
        ctx.session.events = cleaned_events
        return

    # CASE 2: Mid-turn re-entry -> Strip subagent internal tools (e.g. SQL queries, blackboard writes)
    cleaned_events = []
    for ev in events:
        is_internal_tool = False

        # Check function calls via helper method
        if hasattr(ev, "get_function_calls"):
            calls = ev.get_function_calls()
            if calls and any(c.name not in subagent_names for c in calls):
                is_internal_tool = True

        # Check function responses via helper method
        if hasattr(ev, "get_function_responses"):
            resps = ev.get_function_responses()
            if resps and any(r.name not in subagent_names for r in resps):
                is_internal_tool = True

        # Fallback check on content parts directly
        if not is_internal_tool and ev.content and ev.content.parts:
            for part in ev.content.parts:
                if part.function_call and part.function_call.name not in subagent_names:
                    is_internal_tool = True
                    break
                if part.function_response and part.function_response.name not in subagent_names:
                    is_internal_tool = True
                    break

        if not is_internal_tool:
            cleaned_events.append(ev)

    logger.debug(
        "Mid-turn cleanup for session %s: stripped internal subagent tools, reduced from %d to %d events.",
        ctx.session.id,
        len(events),
        len(cleaned_events),
    )

    # CASE 3: Consolidate subagent results into the preceding user prompt event
    # to maintain strict alternating roles (user -> model -> user).
    final_cleaned = []
    current_user_ev = None
    consolidated_call_ids: set[str] = set()
    consolidated_unkeyed_names: set[str] = set()

    for ev in cleaned_events:
        # Keep track of the latest user prompt (not a tool response)
        if getattr(ev, "author", None) == "user":
            resps = ev.get_function_responses() if hasattr(ev, "get_function_responses") else []
            if not resps and ev.content and ev.content.parts:
                resps = [p.function_response for p in ev.content.parts if p.function_response]
            if not resps:
                current_user_ev = ev
                final_cleaned.append(ev)
                continue

        # Strip the empty coordinator model event (only if it has no calls and no text)
        if getattr(ev, "author", None) == "root_agent":
            calls = ev.get_function_calls() if hasattr(ev, "get_function_calls") else []
            if not calls and ev.content and ev.content.parts:
                calls = [p.function_call for p in ev.content.parts if p.function_call]
            has_text = False
            if ev.content and ev.content.parts:
                has_text = any(
                    p.text and p.text.strip() and getattr(p, "thought", False) is not True
                    for p in ev.content.parts
                )
            if not calls and not has_text:
                logger.debug("Stripped empty root_agent model event from history.")
                continue
            final_cleaned.append(ev)
            continue

        # Check if it contains one or more subagent responses
        resps = ev.get_function_responses() if hasattr(ev, "get_function_responses") else []
        if not resps and ev.content and ev.content.parts:
            resps = [p.function_response for p in ev.content.parts if p.function_response]

        matched_subagent_resps = [
            (
                getattr(resp, "id", None),
                getattr(resp, "name", None),
                getattr(resp, "response", {}),
            )
            for resp in resps
            if getattr(resp, "name", None) in subagent_names
        ]

        if matched_subagent_resps:
            if current_user_ev and current_user_ev.content:
                if not current_user_ev.content.parts:
                    current_user_ev.content.parts = []
                for call_id, subagent_name, resp_data in matched_subagent_resps:
                    if call_id:
                        consolidated_call_ids.add(call_id)
                    elif subagent_name:
                        consolidated_unkeyed_names.add(subagent_name)
                    if isinstance(resp_data, dict):
                        result_text = (
                            resp_data.get("task_result")
                            or resp_data.get("result")
                            or resp_data.get("output")
                            or str(resp_data)
                        )
                    else:
                        result_text = str(resp_data)

                    current_user_ev.content.parts.append(
                        types.Part(
                            text=f"\n\n[Context: Subagent '{subagent_name}' returned result:\n{result_text}]"
                        )
                    )
                    logger.debug(
                        "Consolidated subagent '%s' result directly into user prompt event.",
                        subagent_name,
                    )
            else:
                logger.warning(
                    "Could not find preceding user event to consolidate subagent response."
                )
            continue

        final_cleaned.append(ev)

    # Remove orphaned root_agent function_call events whose matching responses were
    # consolidated into current_user_ev, so events[-1] is the consolidated user event.
    if consolidated_call_ids or consolidated_unkeyed_names:
        pruned_cleaned = []
        for ev in final_cleaned:
            if getattr(ev, "author", None) == "root_agent":
                calls = ev.get_function_calls() if hasattr(ev, "get_function_calls") else []
                if not calls and ev.content and ev.content.parts:
                    calls = [p.function_call for p in ev.content.parts if p.function_call]
                has_text = bool(
                    ev.content
                    and ev.content.parts
                    and any(
                        p.text and p.text.strip() and getattr(p, "thought", False) is not True
                        for p in ev.content.parts
                    )
                )
                if calls and not has_text:
                    all_consolidated = all(
                        (
                            c.id in consolidated_call_ids
                            or (
                                not consolidated_call_ids
                                and getattr(c, "name", None) in consolidated_unkeyed_names
                            )
                            if getattr(c, "id", None)
                            else getattr(c, "name", None) in consolidated_unkeyed_names
                        )
                        for c in calls
                    )
                    if all_consolidated:
                        logger.debug(
                            "Stripped consolidated root_agent function_call event from history."
                        )
                        continue
            pruned_cleaned.append(ev)
        final_cleaned = pruned_cleaned

    ctx.session.events = final_cleaned
