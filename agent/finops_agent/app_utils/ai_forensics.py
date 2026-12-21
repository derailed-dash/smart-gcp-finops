"""Gemini & Agentic AI spend forensics, token economics, and caller attribution.

What:
    Breaks down Gemini API and Agent Platform billing SKUs into token categories
    (Input, Output, Thinking/Reasoning, Cached, Cache Storage, Grounding/Search, Media),
    calculates hidden cost multipliers (cache hit ratio, output/thinking ratio, >200k
    long-context cliff exposure, model-tier drift), measures unlabelled "dark AI spend",
    and correlates Cloud Monitoring API-key/status metrics with Cloud Audit Log caller
    principals to flag 429/5xx retry storms.

Why:
    AI spend spikes are usually driven by multiplier effects (broken context caching,
    runaway thinking/output ratios, >200k context cliffs, retry storms, or model tier
    drift) rather than raw request counts alone.

How:
    Pure Python analysers reused by both the standalone ``get_ai_spend_forensics`` tool
    and ``forensics_tools.get_spike_forensics`` (acyclic: imports only ``billing_common``,
    ``telemetry_probes``, and ``tools``).
"""

import copy
import logging
import re
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from google.adk.tools import ToolContext

from finops_agent.app_utils.billing_common import (
    NON_USAGE_COST_TYPE_FILTER,
    get_cost_sql_expr,
    normalise_cost_basis,
    parse_billing_labels,
    resolve_spike_dates,
)
from finops_agent.app_utils.cache_utils import (
    compute_project_scope_hash,
    is_settled_billing_date,
)
from finops_agent.app_utils.telemetry_probes import (
    _fold_monitoring_errors,
    _format_iso_utc,
    build_data_access_disclosure,
    query_service_audit_logs_window,
    query_service_monitoring_window,
)
from finops_agent.app_utils.tools import (
    _get_recent_top_spend_projects,
    _resolve_allowed_projects,
    execute_cached_bigquery_sql,
)

logger = logging.getLogger(__name__)

_AI_SERVICE_IDS = ["generativelanguage.googleapis.com", "aiplatform.googleapis.com"]
_LONG_CONTEXT_PATTERN = re.compile(r">\s*200\s*k|\b200k\+|\blong[- ]context\b", re.IGNORECASE)
_MEDIA_TIER_PATTERN = re.compile(
    r"\b(?:veo|imagen)\b|video generation|image generation", re.IGNORECASE
)
_FRONTIER_TIER_PATTERN = re.compile(r"\b(?:neon|pro|ultra|carbon|opus|frontier)\b", re.IGNORECASE)
_FAST_TIER_PATTERN = re.compile(r"\b(?:helium|flash|lite|hydrogen)\b", re.IGNORECASE)
_CACHE_STORAGE_PATTERN = re.compile(r"cache storage|context caching.*storage", re.IGNORECASE)
_MEDIA_CATEGORY_PATTERN = re.compile(
    r"\b(?:veo|imagen|tts)\b|video generation|image generation|audio generation|speech",
    re.IGNORECASE,
)


def parse_ai_sku(sku_description: str) -> dict[str, str]:
    """Classifies a Gemini / Agent Platform SKU into category, context_tier, and model_tier."""
    text = (sku_description or "").lower()

    # Check grounding, cache storage/read, and token modifiers BEFORE generic media keywords
    # so e.g. "Audio Input Tokens" stays "input" and "Cached Input Tokens" stays "cached".
    if any(k in text for k in ("grounding", "google search")):
        category = "grounding"
    elif _CACHE_STORAGE_PATTERN.search(text) or "cache write" in text:
        category = "cache_storage"
    elif any(k in text for k in ("cached", "cache read", "context caching")):
        category = "cached"
    elif any(k in text for k in ("thinking", "reasoning")):
        category = "thinking"
    elif "output" in text or "completion" in text:
        category = "output"
    elif "input" in text or "prompt" in text:
        category = "input"
    elif _MEDIA_CATEGORY_PATTERN.search(text):
        category = "media"
    else:
        category = "other"

    context_tier = "long_context_gt_200k" if _LONG_CONTEXT_PATTERN.search(text) else "standard"

    if _MEDIA_TIER_PATTERN.search(text):
        model_tier = "media_gen"
    elif _FRONTIER_TIER_PATTERN.search(text):
        model_tier = "frontier_pro"
    elif _FAST_TIER_PATTERN.search(text):
        model_tier = "fast_flash"
    else:
        model_tier = "other"

    return {
        "category": category,
        "context_tier": context_tier,
        "model_tier": model_tier,
    }


def analyse_ai_sku_economics(sku_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Computes token category shares, AI cost multipliers, and dark AI spend label hygiene."""
    categories: dict[str, dict[str, float]] = {}
    tier_curr: dict[str, float] = {}
    tier_prev: dict[str, float] = {}
    label_breakdown: dict[str, float] = {}
    system_label_breakdown: dict[str, float] = {}

    total_cost = 0.0
    prev_total_cost = 0.0
    input_cost = 0.0
    output_cost = 0.0
    thinking_cost = 0.0
    input_usage = 0.0
    cached_usage = 0.0
    long_context_cost = 0.0
    unlabelled_cost = 0.0

    for row in sku_rows:
        sku = str(row.get("sku_description") or row.get("sku") or "")
        cost = float(row.get("cost", row.get("spike_day_cost", 0.0)) or 0.0)
        prev_cost = float(row.get("prev_cost", row.get("prev_day_cost", 0.0)) or 0.0)
        usage = float(row.get("usage_amount", row.get("spike_day_usage", 0.0)) or 0.0)

        parsed = parse_ai_sku(sku)
        cat = parsed["category"]
        tier = parsed["model_tier"]

        bucket = categories.setdefault(cat, {"cost": 0.0, "usage": 0.0, "share_pct": 0.0})
        bucket["cost"] += cost
        bucket["usage"] += usage

        total_cost += cost
        prev_total_cost += prev_cost
        tier_curr[tier] = tier_curr.get(tier, 0.0) + cost
        tier_prev[tier] = tier_prev.get(tier, 0.0) + prev_cost

        if cat == "input":
            input_cost += cost
            input_usage += usage
        elif cat == "cached":
            cached_usage += usage
        elif cat == "output":
            output_cost += cost
        elif cat == "thinking":
            thinking_cost += cost

        if parsed["context_tier"] == "long_context_gt_200k":
            long_context_cost += cost

        raw_labels = row.get("labels")
        labels = (
            raw_labels
            if isinstance(raw_labels, dict)
            else parse_billing_labels(row.get("labels_json"))
        )
        if not labels:
            unlabelled_cost += cost
        else:
            for k, v in labels.items():
                pair = f"{k}={v}"
                label_breakdown[pair] = label_breakdown.get(pair, 0.0) + cost

        raw_sys = row.get("system_labels")
        sys_labels = (
            raw_sys
            if isinstance(raw_sys, dict)
            else parse_billing_labels(row.get("system_labels_json"))
        )
        for k, v in sys_labels.items():
            pair = f"{k}={v}"
            system_label_breakdown[pair] = system_label_breakdown.get(pair, 0.0) + cost

    for bucket in categories.values():
        bucket["cost"] = round(bucket["cost"], 4)
        bucket["share_pct"] = round((bucket["cost"] / total_cost) * 100.0, 2) if total_cost else 0.0

    prompt_tokens_total = input_usage + cached_usage
    cache_hit_ratio = (cached_usage / prompt_tokens_total) if prompt_tokens_total > 0 else 0.0
    out_think_cost = output_cost + thinking_cost
    output_to_input_ratio = (
        (out_think_cost / input_cost) if input_cost > 0 else (None if out_think_cost > 0 else 0.0)
    )
    thinking_share_pct = (thinking_cost / total_cost) * 100.0 if total_cost > 0 else 0.0
    long_context_share_pct = (long_context_cost / total_cost) * 100.0 if total_cost > 0 else 0.0

    curr_pro_pct = (tier_curr.get("frontier_pro", 0.0) / total_cost) * 100.0 if total_cost else 0.0
    prev_pro_pct = (
        (tier_prev.get("frontier_pro", 0.0) / prev_total_cost) * 100.0 if prev_total_cost else 0.0
    )
    pro_delta_pp = curr_pro_pct - prev_pro_pct
    tier_drift_flagged = bool(
        prev_total_cost >= 0.05 and total_cost >= 0.05 and pro_delta_pp >= 10.0
    )

    unlabelled_pct = (unlabelled_cost / total_cost) * 100.0 if total_cost > 0 else 0.0

    return {
        "total_cost": round(total_cost, 4),
        "prev_total_cost": round(prev_total_cost, 4),
        "category_breakdown": categories,
        "model_tier_breakdown": {k: round(v, 4) for k, v in sorted(tier_curr.items())},
        "multipliers": {
            "effective_cache_hit_ratio": round(cache_hit_ratio, 4),
            "output_to_input_cost_ratio": (
                round(output_to_input_ratio, 3) if output_to_input_ratio is not None else None
            ),
            "thinking_cost_share_pct": round(thinking_share_pct, 2),
            "runaway_output_or_thinking": bool(
                (output_to_input_ratio is not None and output_to_input_ratio >= 4.0)
                or thinking_share_pct >= 30.0
            ),
            "long_context_exposure": {
                "cost": round(long_context_cost, 4),
                "share_pct": round(long_context_share_pct, 2),
                "flagged": long_context_share_pct >= 10.0,
            },
            "model_tier_drift": {
                "frontier_pro_share_pct": round(curr_pro_pct, 2),
                "prev_frontier_pro_share_pct": round(prev_pro_pct, 2),
                "frontier_pro_share_delta_pp": round(pro_delta_pp, 2),
                "flagged": tier_drift_flagged,
            },
        },
        "dark_ai_spend": {
            "unlabelled_cost": round(unlabelled_cost, 4),
            "unlabelled_pct": round(unlabelled_pct, 2),
        },
        "label_breakdown": {
            k: round(v, 4)
            for k, v in sorted(label_breakdown.items(), key=lambda x: x[1], reverse=True)
        },
        "system_label_breakdown": {
            k: round(v, 4)
            for k, v in sorted(system_label_breakdown.items(), key=lambda x: x[1], reverse=True)
        },
    }


def analyse_ai_caller_attribution(
    monitoring_metrics: list[dict[str, Any]],
    audit_findings: list[dict[str, Any]],
) -> dict[str, Any]:
    """Correlates Monitoring credential/status metrics with Audit Log callers and flags retry storms."""
    cred_agg: dict[str, dict[str, Any]] = {}
    total_requests = 0
    retryable_error_requests = 0
    client_4xx_count = 0
    count_429 = 0
    count_5xx = 0

    for metric in monitoring_metrics:
        cnt = int(metric.get("request_count", 0) or 0)
        if cnt <= 0:
            continue
        cred = str(metric.get("credential_id") or "unattributed")
        resp_class = str(metric.get("response_code_class") or "")
        resp_code = str(metric.get("response_code") or "")
        is_429 = resp_code == "429"
        is_5xx = resp_class.startswith("5") or resp_code.startswith("5")
        is_retryable_err = is_429 or is_5xx
        is_non_retryable_4xx = (not is_429) and (
            resp_class.startswith("4") or resp_code.startswith("4")
        )

        total_requests += cnt
        if is_retryable_err:
            retryable_error_requests += cnt
        if is_non_retryable_4xx:
            client_4xx_count += cnt
        if is_429:
            count_429 += cnt
        if is_5xx:
            count_5xx += cnt

        entry = cred_agg.setdefault(
            cred,
            {
                "credential_id": cred,
                "request_count": 0,
                "error_count": 0,
                "client_4xx_count": 0,
                "rate_limit_429_count": 0,
                "server_5xx_count": 0,
            },
        )
        entry["request_count"] += cnt
        if is_retryable_err:
            entry["error_count"] += cnt
        if is_non_retryable_4xx:
            entry["client_4xx_count"] += cnt
        if is_429:
            entry["rate_limit_429_count"] += cnt
        if is_5xx:
            entry["server_5xx_count"] += cnt

    principal_agg: dict[str, dict[str, Any]] = {}
    for finding in audit_findings:
        principal = finding.get("principal")
        if not principal:
            continue
        p_entry = principal_agg.setdefault(
            str(principal),
            {"principal": str(principal), "call_count": 0, "error_count": 0},
        )
        p_entry["call_count"] += int(finding.get("call_count", 0) or 0)
        p_entry["error_count"] += int(finding.get("error_count", 0) or 0)

    error_rate_pct = (
        (retryable_error_requests / total_requests) * 100.0 if total_requests > 0 else 0.0
    )
    retry_storm_detected = bool(
        (count_429 >= 10 or count_5xx >= 10) or (total_requests >= 20 and error_rate_pct >= 15.0)
    )

    return {
        "total_requests": total_requests,
        "credential_attribution": sorted(
            cred_agg.values(), key=lambda x: x["request_count"], reverse=True
        ),
        "principal_attribution": sorted(
            principal_agg.values(), key=lambda x: x["call_count"], reverse=True
        ),
        "retry_storm": {
            "detected": retry_storm_detected,
            "error_rate_pct": round(error_rate_pct, 2),
            "error_requests": retryable_error_requests,
            "client_4xx_count": client_4xx_count,
            "rate_limit_429_count": count_429,
            "server_5xx_count": count_5xx,
        },
    }


_AI_FORENSICS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_AI_FORENSICS_CACHE_LOCK = threading.Lock()
MAX_AI_FORENSICS_CACHE = 64
AI_FORENSICS_TTL_HISTORICAL = 3600  # 60 minutes for settled past dates
AI_FORENSICS_TTL_LIVE = 120  # 2 minutes for rolling windows / current UTC day


def clear_ai_forensics_cache() -> None:
    """Clears the cross-session AI spend forensics cache. Useful for testing."""
    with _AI_FORENSICS_CACHE_LOCK:
        _AI_FORENSICS_CACHE.clear()


def get_ai_spend_forensics(
    days: int = 7,
    date_str: str | None = None,
    project_id: str | None = None,
    cost_basis: str = "gross",
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Analyses Gemini API and Agent Platform spend multipliers, dark AI spend, and callers."""
    from unittest.mock import MagicMock

    from finops_agent.client import standard_table_id

    allowed_projects = _resolve_allowed_projects(tool_context)
    basis = normalise_cost_basis(cost_basis)
    cost_expr = get_cost_sql_expr(basis)
    lookback = min(max(int(days or 7), 1), 90)

    clean_project: str | None = None
    if project_id:
        candidate = project_id.strip()
        if not re.fullmatch(r"[a-z0-9\-]+", candidate):
            return {
                "error": f"Invalid project_id '{project_id}'. Must contain only lowercase letters, digits, and hyphens.",
            }
        clean_project = candidate

    # Fail closed if allowed_projects is empty or explicit project_id is unauthorised
    if allowed_projects is not None and (
        len(allowed_projects) == 0 or (clean_project and clean_project not in allowed_projects)
    ):
        return {
            "cost_basis": basis,
            "days": lookback,
            "target_projects": [],
            "ai_sku_economics": analyse_ai_sku_economics([]),
            "caller_attribution": analyse_ai_caller_attribution([], []),
            "data_access_logs_status": "no_permitted_projects",
            "data_access_disclosure": "No permitted target projects resolved for AI spend forensics.",
        }

    now_ts = time.time()
    state = getattr(tool_context, "state", None)
    date_formatted = ""
    prev_date_formatted = ""
    if date_str:
        recent_spikes = (
            state.get("recentSpikes")
            if state is not None and not isinstance(state, MagicMock)
            else None
        )
        date_formatted, prev_date_formatted = resolve_spike_dates(date_str, recent_spikes)
    is_historical = bool(date_formatted and is_settled_billing_date(date_formatted))
    cache_key = f"ai_spend_forensics_{lookback}d_{date_formatted or 'window'}_{clean_project or 'all'}_{basis}"
    global_cache_key = f"{compute_project_scope_hash(allowed_projects)}::{cache_key}"
    force_refresh = (
        bool(state.get("_force_refresh"))
        if (state is not None and not isinstance(state, MagicMock))
        else False
    )
    if not force_refresh and state is not None and not isinstance(state, MagicMock):
        cached = state.get(cache_key)
        if isinstance(cached, dict):
            if is_historical:
                payload = (
                    cached.get("payload") if isinstance(cached.get("payload"), dict) else cached
                )
                logger.info(f"[BLACKBOARD HIT] Reusing cached AI spend forensics '{cache_key}'.")
                return payload
            if (
                isinstance(cached.get("payload"), dict)
                and now_ts - float(cached.get("cached_at", 0.0)) < AI_FORENSICS_TTL_LIVE
            ):
                logger.info(f"[BLACKBOARD HIT] Reusing cached AI spend forensics '{cache_key}'.")
                return cached["payload"]

    if not force_refresh:
        with _AI_FORENSICS_CACHE_LOCK:
            expired_keys = [k for k, (exp, _) in _AI_FORENSICS_CACHE.items() if now_ts > exp]
            for ek in expired_keys:
                del _AI_FORENSICS_CACHE[ek]
            global_entry = _AI_FORENSICS_CACHE.pop(global_cache_key, None)
            if global_entry is not None:
                _AI_FORENSICS_CACHE[global_cache_key] = global_entry
        if global_entry is not None:
            _, cached_payload = global_entry
            result_copy = copy.deepcopy(cached_payload)
            if state is not None and not isinstance(state, MagicMock):
                state[cache_key] = (
                    result_copy if is_historical else {"cached_at": now_ts, "payload": result_copy}
                )
            logger.info(
                f"[GLOBAL CACHE HIT] Reusing cross-session AI spend forensics '{cache_key}'."
            )
            return result_copy

    now = datetime.now(UTC)
    telemetry_window_capped_days: int | None = None
    if date_str:
        time_filter = (
            f"export_time >= TIMESTAMP('{prev_date_formatted}')\n"
            f"  AND export_time < TIMESTAMP_ADD(TIMESTAMP('{date_formatted}'), INTERVAL 3 DAY)\n"
            f"  AND usage_start_time >= TIMESTAMP('{prev_date_formatted}')\n"
            f"  AND usage_start_time < TIMESTAMP_ADD(TIMESTAMP('{date_formatted}'), INTERVAL 1 DAY)"
        )
        curr_cond = f"DATE(usage_start_time) = '{date_formatted}'"
        prev_cond = f"DATE(usage_start_time) = '{prev_date_formatted}'"
        window_start_iso = f"{date_formatted}T00:00:00Z"
        window_end_iso = f"{date_formatted}T23:59:59Z"
    else:
        time_filter = (
            f"export_time >= TIMESTAMP(DATE_SUB(CURRENT_DATE(), INTERVAL {lookback * 2} DAY))\n"
            f"  AND usage_start_time >= TIMESTAMP(DATE_SUB(CURRENT_DATE(), INTERVAL {lookback * 2} DAY))"
        )
        # Use DATE(usage_start_time) in CASE expressions so partition filter pushdown stays unambiguous.
        # Keep both halves at equal calendar-day counts (current includes partial today).
        curr_cond = f"DATE(usage_start_time) > DATE_SUB(CURRENT_DATE(), INTERVAL {lookback} DAY)"
        prev_cond = (
            f"DATE(usage_start_time) > DATE_SUB(CURRENT_DATE(), INTERVAL {lookback * 2} DAY) "
            f"AND DATE(usage_start_time) <= DATE_SUB(CURRENT_DATE(), INTERVAL {lookback} DAY)"
        )
        capped_days = min(lookback, 7)
        if lookback > 7:
            telemetry_window_capped_days = capped_days
        window_start_iso = _format_iso_utc(now - timedelta(days=capped_days))
        window_end_iso = _format_iso_utc(now)

    project_filter = f"AND project.id = '{clean_project}'" if clean_project else ""
    ai_sql = f"""
SELECT
  project.id AS project_id,
  service.description AS service_description,
  sku.description AS sku_description,
  TO_JSON_STRING(labels) AS labels_json,
  TO_JSON_STRING(system_labels) AS system_labels_json,
  ANY_VALUE(currency) AS currency,
  SUM(CASE WHEN {curr_cond} THEN {cost_expr} ELSE 0 END) AS cost,
  SUM(CASE WHEN {prev_cond} THEN {cost_expr} ELSE 0 END) AS prev_cost,
  SUM(CASE WHEN {curr_cond} THEN usage.amount ELSE 0 END) AS usage_amount,
  SUM(CASE WHEN {prev_cond} THEN usage.amount ELSE 0 END) AS prev_usage_amount
FROM `{standard_table_id}`
WHERE {time_filter}
  AND {NON_USAGE_COST_TYPE_FILTER}
  AND (
    LOWER(service.description) LIKE '%gemini%'
    OR LOWER(service.description) LIKE '%vertex ai%'
    OR LOWER(service.description) LIKE '%ai platform%'
    OR LOWER(service.description) LIKE '%agent platform%'
    OR LOWER(service.description) LIKE '%generative language%'
  )
  {project_filter}
GROUP BY 1, 2, 3, 4, 5
HAVING cost > 0 OR prev_cost > 0
ORDER BY GREATEST(cost, prev_cost) DESC
LIMIT 100;
"""

    bq_ctx: Any = tool_context
    if not date_str:
        ttl_bucket = int(now_ts // 120)
        base_session_id = getattr(getattr(tool_context, "session", None), "id", "default")
        bq_ctx = SimpleNamespace(
            state=state,
            session=SimpleNamespace(id=f"{base_session_id}-t{ttl_bucket}"),
            user_id=getattr(tool_context, "user_id", None),
        )
    rows = execute_cached_bigquery_sql(sql=ai_sql, tool_context=bq_ctx)
    currency = "GBP"
    row_projects: list[str] = []
    for row in rows:
        if isinstance(row.get("currency"), str) and row["currency"]:
            currency = row["currency"]
        pid = row.get("project_id")
        if isinstance(pid, str) and pid and pid not in row_projects:
            row_projects.append(pid)

    allowed_set = set(allowed_projects) if allowed_projects is not None else None
    if clean_project:
        target_projects = (
            [clean_project] if (allowed_set is None or clean_project in allowed_set) else []
        )
    elif row_projects:
        target_projects = [p for p in row_projects if allowed_set is None or p in allowed_set][:5]
    else:
        target_projects = _get_recent_top_spend_projects(
            tool_context=tool_context,
            allowed_projects=allowed_projects,
            limit=5,
            lookback_days=7,
        )

    economics = analyse_ai_sku_economics(rows)
    mon_metrics = query_service_monitoring_window(
        service_ids=_AI_SERVICE_IDS,
        project_ids=target_projects,
        start_time=window_start_iso,
        end_time=window_end_iso,
    )
    mon_total = sum(int(m.get("request_count", 0)) for m in mon_metrics)
    audit_res = query_service_audit_logs_window(
        service_ids=_AI_SERVICE_IDS,
        project_ids=target_projects,
        start_time=window_start_iso,
        end_time=window_end_iso,
    )
    error_count, anomaly_details = _fold_monitoring_errors(
        mon_metrics,
        int(audit_res.get("error_count", 0)),
        list(audit_res.get("anomaly_details", [])),
    )
    status, disclosure = build_data_access_disclosure(
        raw_entries_seen=int(audit_res.get("raw_entries_seen", 0)),
        logging_failed=bool(audit_res.get("logging_failed", False)),
        monitoring_total_requests=mon_total,
    )
    caller_attr = analyse_ai_caller_attribution(mon_metrics, list(audit_res.get("findings", [])))

    result: dict[str, Any] = {
        "currency": currency,
        "cost_basis": basis,
        "days": lookback,
        "date": date_str,
        "target_projects": target_projects,
        "telemetry_window": {"start_time": window_start_iso, "end_time": window_end_iso},
        "ai_sku_economics": economics,
        "caller_attribution": caller_attr,
        "monitoring_api_metrics": mon_metrics,
        "audit_findings": list(audit_res.get("findings", [])),
        "error_count": error_count,
        "anomaly_details": anomaly_details,
        "data_access_logs_status": status,
        "data_access_disclosure": disclosure,
        "rows_truncated": len(rows) >= 100,
    }
    if not date_str:
        result["includes_partial_today"] = True
    if telemetry_window_capped_days is not None:
        result["telemetry_window_capped_days"] = telemetry_window_capped_days

    write_ts = time.time()
    if state is not None and not isinstance(state, MagicMock):
        state[cache_key] = result if is_historical else {"cached_at": write_ts, "payload": result}
        logger.info(f"[BLACKBOARD WRITE] Saved '{cache_key}' to session state.")

    ttl = AI_FORENSICS_TTL_HISTORICAL if is_historical else AI_FORENSICS_TTL_LIVE
    with _AI_FORENSICS_CACHE_LOCK:
        _AI_FORENSICS_CACHE.pop(global_cache_key, None)
        _AI_FORENSICS_CACHE[global_cache_key] = (write_ts + ttl, copy.deepcopy(result))
        while len(_AI_FORENSICS_CACHE) > MAX_AI_FORENSICS_CACHE:
            _AI_FORENSICS_CACHE.pop(next(iter(_AI_FORENSICS_CACHE)))

    return result
