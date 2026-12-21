"""SKU, hourly, label, and historical telemetry spend-forensics tools.

What:
    Provides deterministic root-cause forensic tools that analyse day-over-day SKU/unit/label
    spend deltas and hour-over-hour spikes, classify the primary spend domain, and dispatch
    the matching telemetry probe (Cloud Monitoring + Audit Logs for API/AI/serverless/BigQuery,
    or CAI configuration history for persistent infrastructure).

Why:
    Most modern GCP spend spikes stem from APIs, Gemini/Agent Platform inference, BigQuery scans,
    and serverless execution where ``resource.name`` is NULL. Grouping strictly by
    ``resource.name`` and defaulting to CAI history misses these spikes.

How:
    Combines BigQuery Billing Export queries (with ``+2 DAY`` ``export_time`` buffer and
    non-usage ``cost_type`` filtering) with generalised arbitrary-window Cloud Monitoring
    ``serviceruntime`` and Cloud Audit Log probes, strictly enforcing ``allowed_projects`` scoping.
"""

import copy
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

from google.adk.tools import ToolContext

from finops_agent.app_utils.ai_forensics import (
    analyse_ai_caller_attribution,
    analyse_ai_sku_economics,
)
from finops_agent.app_utils.billing_common import (
    NON_USAGE_COST_TYPE_FILTER,
    get_cost_sql_expr,
    normalise_cost_basis,
    parse_billing_labels,
    resolve_audit_log_service_id,
    resolve_spike_dates,
)
from finops_agent.app_utils.cache_utils import compute_project_scope_hash
from finops_agent.app_utils.serverless_forensics import (
    compute_unit_economics,
    get_top_bigquery_cost_jobs,
    investigate_cloud_run_forensics,
)
from finops_agent.app_utils.telemetry_probes import (
    _fold_monitoring_errors,
    _format_iso_utc,
    _parse_iso_utc,
    _sanitise_service_ids,
    build_data_access_disclosure,
    query_service_audit_logs_window,
    query_service_monitoring_window,
)
from finops_agent.app_utils.tools import (
    _get_recent_top_spend_projects,
    _resolve_allowed_projects,
    execute_cached_bigquery_sql,
    get_session_value,
)
from finops_agent.config import settings

logger = logging.getLogger(__name__)

_AUTO_DATE_SENTINELS = frozenset({"", "auto", "latest", "unknown", "none", "null"})

__all__ = [
    "_sanitise_service_ids",
    "build_data_access_disclosure",
    "classify_spend_domain",
    "get_spike_forensics",
    "investigate_service_telemetry_window",
    "query_service_audit_logs_window",
    "query_service_monitoring_window",
]


def classify_spend_domain(service_description: str, sku_description: str = "") -> str:
    """Classifies a GCP service/SKU pair into a forensic investigation lane.

    Returns one of: ``'gemini_ai'``, ``'serverless'``, ``'bigquery'``,
    ``'persistent_infra'``, or ``'external_apis'``.
    """
    combined = f"{service_description} {sku_description}".lower()

    if any(
        k in combined
        for k in (
            "gemini",
            "vertex ai",
            "ai platform",
            "agent platform",
            "generative language",
            "palm",
            "imagen",
            "veo",
            "input token",
            "output token",
            "cached token",
            "reasoning token",
            "thinking token",
        )
    ):
        return "gemini_ai"

    if any(
        k in combined
        for k in (
            "cloud run",
            "cloud functions",
            "pub/sub",
            "pubsub",
            "eventarc",
            "workflows",
            "cloud tasks",
            "app engine",
        )
    ):
        return "serverless"

    if "bigquery" in combined:
        return "bigquery"

    if any(
        k in combined
        for k in (
            "compute engine",
            "cloud sql",
            "cloud storage",
            "kubernetes engine",
            "gke",
            "spanner",
            "bigtable",
            "alloydb",
            "memorystore",
            "filestore",
            "persistent disk",
        )
    ):
        return "persistent_infra"

    return "external_apis"


def _run_telemetry_probe(
    service_ids: list[str],
    project_ids: list[str],
    start_time: str | datetime,
    end_time: str | datetime,
) -> dict[str, Any]:
    """Runs Monitoring + Audit Log correlation, 5xx folding, and Data Access disclosure."""
    mon_metrics = query_service_monitoring_window(
        service_ids=service_ids,
        project_ids=project_ids,
        start_time=start_time,
        end_time=end_time,
    )
    mon_total = sum(int(m.get("request_count", 0)) for m in mon_metrics)
    audit_res = query_service_audit_logs_window(
        service_ids=service_ids,
        project_ids=project_ids,
        start_time=start_time,
        end_time=end_time,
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
    return {
        "log_filter": audit_res.get("log_filter", ""),
        "monitoring_api_metrics": mon_metrics,
        "audit_findings": list(audit_res.get("findings", [])),
        "error_count": error_count,
        "anomaly_details": anomaly_details,
        "raw_entries_seen": int(audit_res.get("raw_entries_seen", 0)),
        "logging_failed": bool(audit_res.get("logging_failed", False)),
        "failed_projects": list(audit_res.get("failed_projects", [])),
        "data_access_logs_status": status,
        "data_access_disclosure": disclosure,
    }


def investigate_service_telemetry_window(
    target_services: list[str],
    start_time: str,
    end_time: str,
    target_projects: list[str] | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Queries Cloud Monitoring ``serviceruntime`` metrics and Cloud Audit Logs over an arbitrary
    historical UTC ``[start_time, end_time]`` window, strictly enforcing ``allowed_projects`` scoping.
    """
    allowed_projects = _resolve_allowed_projects(tool_context)
    unique_ids = list(dict.fromkeys(resolve_audit_log_service_id(s) for s in target_services if s))

    start_iso = _format_iso_utc(_parse_iso_utc(start_time))
    end_iso = _format_iso_utc(_parse_iso_utc(end_time))

    # Fail closed if allowed_projects is an empty list
    if allowed_projects is not None and len(allowed_projects) == 0:
        resolved_projects: list[str] = []
    elif target_projects:
        allowed_set = set(allowed_projects) if allowed_projects is not None else None
        resolved_projects = [
            p
            for p in dict.fromkeys(target_projects)
            if isinstance(p, str) and p and (allowed_set is None or p in allowed_set)
        ]
    elif allowed_projects is not None:
        resolved_projects = _get_recent_top_spend_projects(
            tool_context=tool_context,
            allowed_projects=allowed_projects,
            limit=5,
            lookback_days=7,
        )
    elif settings.google_cloud_billing_project:
        resolved_projects = [settings.google_cloud_billing_project]
    else:
        resolved_projects = []

    if not resolved_projects:
        return {
            "start_time": start_iso,
            "end_time": end_iso,
            "target_services": list(target_services),
            "target_projects": [],
            "audit_service_ids": unique_ids,
            "monitoring_api_metrics": [],
            "data_access_logs_status": "no_permitted_projects",
            "data_access_disclosure": "No permitted target projects resolved for telemetry investigation.",
            "has_operational_anomaly": False,
            "error_count": 0,
            "anomaly_details": [],
            "findings": [],
        }

    probe = _run_telemetry_probe(
        service_ids=unique_ids,
        project_ids=resolved_projects,
        start_time=start_iso,
        end_time=end_iso,
    )
    monitoring_api_metrics = probe["monitoring_api_metrics"]
    error_count = int(probe["error_count"])
    anomaly_details = list(probe["anomaly_details"])
    status = str(probe["data_access_logs_status"])
    disclosure = str(probe["data_access_disclosure"])
    findings = list(probe["audit_findings"])
    if not findings and not probe["logging_failed"]:
        findings.append(
            {
                "note": (
                    f"No audit log entries found across {resolved_projects} "
                    f"between {start_iso} and {end_iso}."
                ),
                "filter": probe["log_filter"],
            }
        )

    return {
        "start_time": start_iso,
        "end_time": end_iso,
        "target_services": list(target_services),
        "target_projects": resolved_projects,
        "audit_service_ids": unique_ids,
        "log_filter": probe["log_filter"],
        "monitoring_api_metrics": monitoring_api_metrics,
        "data_access_logs_status": status,
        "data_access_disclosure": disclosure,
        "has_operational_anomaly": error_count > 0,
        "error_count": error_count,
        "anomaly_details": anomaly_details,
        "findings": findings,
    }


def _compute_peak_hour_window(
    hourly_rows: list[dict[str, Any]],
    date_formatted: str,
) -> tuple[list[dict[str, Any]], dict[str, Any], str, str]:
    """Builds chronological hourly timeline, HoH deltas, peak hour, and telemetry query window."""
    if not hourly_rows:
        return (
            [],
            {},
            f"{date_formatted}T00:00:00Z",
            f"{date_formatted}T23:59:59Z",
        )

    parsed_rows: list[tuple[datetime, float]] = []
    for row in hourly_rows:
        raw_hour = row.get("usage_hour")
        if not raw_hour:
            continue
        try:
            dt = _parse_iso_utc(raw_hour)
            cost = float(row.get("hourly_cost", 0.0) or 0.0)
            parsed_rows.append((dt, cost))
        except (ValueError, TypeError):
            continue

    parsed_rows.sort(key=lambda pair: pair[0])
    timeline: list[dict[str, Any]] = []
    prev_cost: float | None = None
    for dt, cost in parsed_rows:
        hoh_delta = 0.0 if prev_cost is None else cost - prev_cost
        timeline.append(
            {
                "hour": _format_iso_utc(dt),
                "hourly_cost": round(cost, 4),
                "hour_over_hour_delta": round(hoh_delta, 4),
            }
        )
        prev_cost = cost

    target_day_entries = [item for item in timeline if item["hour"].startswith(date_formatted)]
    candidates = target_day_entries or timeline
    peak_entry = max(
        candidates,
        key=lambda item: (float(item["hour_over_hour_delta"]), float(item["hourly_cost"])),
    )
    peak_dt = _parse_iso_utc(peak_entry["hour"])
    window_start = _format_iso_utc(peak_dt - timedelta(hours=1))
    window_end = _format_iso_utc(peak_dt + timedelta(hours=2))

    return timeline, peak_entry, window_start, window_end


def _resolve_spike_dates(date_str: str, tool_context: ToolContext | None) -> tuple[str, str]:
    """Resolves target spike date and preceding baseline date using session spikes if needed."""
    return resolve_spike_dates(date_str, get_session_value("recentSpikes", tool_context))


def _dispatch_forensic_probe(
    domain: str,
    project_id: str,
    service_description: str,
    date_formatted: str,
    prev_date_formatted: str,
    window_start_iso: str,
    window_end_iso: str,
    cost_expr: str,
    tool_context: ToolContext | None,
) -> dict[str, Any]:
    """Dispatches the domain-appropriate forensic probe for a top spike mover."""
    if domain == "persistent_infra":
        from finops_agent.app_utils.cai_tools import get_cai_history_for_resource
        from finops_agent.client import resource_table_id

        svc_safe = re.sub(r"[^a-zA-Z0-9 _/\-\.]", "", service_description).strip().lower()
        res_sql = f"""
SELECT
  resource.name AS name,
  SUM(CASE WHEN DATE(usage_start_time) = '{date_formatted}' THEN {cost_expr} ELSE 0 END) AS spike_day_cost,
  SUM(CASE WHEN DATE(usage_start_time) = '{prev_date_formatted}' THEN {cost_expr} ELSE 0 END) AS prev_day_cost,
  SUM(CASE WHEN DATE(usage_start_time) = '{date_formatted}' THEN {cost_expr} ELSE 0 END)
    - SUM(CASE WHEN DATE(usage_start_time) = '{prev_date_formatted}' THEN {cost_expr} ELSE 0 END) AS cost_increase
FROM `{resource_table_id}`
WHERE export_time >= TIMESTAMP('{prev_date_formatted}')
  AND export_time < TIMESTAMP_ADD(TIMESTAMP('{date_formatted}'), INTERVAL 3 DAY)
  AND usage_start_time >= TIMESTAMP('{prev_date_formatted}')
  AND usage_start_time < TIMESTAMP_ADD(TIMESTAMP('{date_formatted}'), INTERVAL 1 DAY)
  AND {NON_USAGE_COST_TYPE_FILTER}
  AND project.id = '{project_id}'
  AND LOWER(service.description) LIKE '%{svc_safe}%'
GROUP BY 1
HAVING spike_day_cost > 0.1 AND cost_increase > {settings.rca_cost_increase_threshold}
ORDER BY cost_increase DESC
LIMIT 5;
"""
        resources: list[dict[str, Any]] = []
        try:
            res_rows = execute_cached_bigquery_sql(sql=res_sql, tool_context=tool_context)
            for row in res_rows:
                name = row.get("resource_name") or row.get("name")
                info: dict[str, Any] = {
                    "name": name,
                    "spike_day_cost": round(float(row.get("spike_day_cost", 0.0) or 0.0), 2),
                    "prev_day_cost": round(float(row.get("prev_day_cost", 0.0) or 0.0), 2),
                    "cost_increase": round(float(row.get("cost_increase", 0.0) or 0.0), 2),
                    "cai_history": [],
                }
                if name and isinstance(name, str) and name.strip() and "/" in name:
                    try:
                        info["cai_history"] = get_cai_history_for_resource(
                            resource_name=name,
                            start_time=f"{prev_date_formatted}T00:00:00Z",
                            end_time=f"{date_formatted}T23:59:59Z",
                        )
                    except Exception as e:
                        logger.error(f"Error fetching CAI history for {name}: {e}")
                resources.append(info)
        except Exception as e:
            logger.warning(f"Could not run persistent infra resource spike query: {e}")

        return {
            "probe_type": "cai_config_history",
            "domain": domain,
            "project_id": project_id,
            "service": service_description,
            "window_start": f"{prev_date_formatted}T00:00:00Z",
            "window_end": f"{date_formatted}T23:59:59Z",
            "resources": resources,
        }

    gcp_service_id = resolve_audit_log_service_id(service_description)
    probe = _run_telemetry_probe(
        service_ids=[gcp_service_id],
        project_ids=[project_id],
        start_time=window_start_iso,
        end_time=window_end_iso,
    )
    payload: dict[str, Any] = {
        "probe_type": f"{domain}_telemetry",
        "domain": domain,
        "project_id": project_id,
        "service": service_description,
        "gcp_service_id": gcp_service_id,
        "window_start": window_start_iso,
        "window_end": window_end_iso,
        "monitoring_api_metrics": probe["monitoring_api_metrics"],
        "audit_findings": probe["audit_findings"],
        "error_count": int(probe["error_count"]),
        "anomaly_details": probe["anomaly_details"],
        "data_access_logs_status": probe["data_access_logs_status"],
        "data_access_disclosure": probe["data_access_disclosure"],
    }
    if domain == "gemini_ai":
        payload["caller_attribution"] = analyse_ai_caller_attribution(
            probe["monitoring_api_metrics"], probe["audit_findings"]
        )
    elif domain == "serverless" and gcp_service_id == "run.googleapis.com":
        payload["cloud_run_forensics"] = investigate_cloud_run_forensics(
            project_ids=[project_id],
            start_time=window_start_iso,
            end_time=window_end_iso,
        )
    elif domain == "bigquery":
        hours_since = int(
            (datetime.now(UTC) - _parse_iso_utc(window_start_iso)).total_seconds() // 3600
        )
        if hours_since + 1 > 168:
            payload["top_bq_jobs"] = {
                "status": "outside_lookback_window",
                "jobs": [],
                "window_note": (
                    f"Spike window ({window_start_iso}) is older than the 168-hour (7-day) "
                    "INFORMATION_SCHEMA.JOBS_BY_PROJECT forensics lookback; skipping recent jobs."
                ),
            }
        else:
            bq_hours = min(max(hours_since + 1, 24), 168)
            payload["top_bq_jobs"] = get_top_bigquery_cost_jobs(
                hours=bq_hours,
                project_id=project_id,
                limit=10,
                tool_context=tool_context,
            )
    return payload


def _make_thread_tool_context(
    tool_context: ToolContext | None,
    allowed_projects: list[str] | set[str] | None,
) -> SimpleNamespace | None:
    """Builds an isolated per-thread tool_context snapshot to prevent concurrent ADK State races."""
    if tool_context is None:
        return None
    thread_state: dict[str, Any] = {}
    if allowed_projects is not None:
        thread_state["allowed_projects"] = list(allowed_projects)
    return SimpleNamespace(
        state=thread_state,
        session=getattr(tool_context, "session", None),
        user_id=None if allowed_projects is not None else getattr(tool_context, "user_id", None),
    )


def _detect_peak_spike_date(
    cost_expr: str,
    clean_project: str | None,
    clean_service: str | None,
    tool_context: ToolContext | None = None,
) -> str | None:
    """Finds the single highest-spend UTC date over the last 30 days."""
    from finops_agent.client import standard_table_id

    extra_filters: list[str] = []
    if clean_project:
        extra_filters.append(f"AND project.id = '{clean_project}'")
    if clean_service:
        extra_filters.append(f"AND LOWER(service.description) LIKE '%{clean_service.lower()}%'")
    extra_filter_sql = "\n  ".join(extra_filters)

    peak_sql = f"""
SELECT
  FORMAT_DATE('%Y-%m-%d', DATE(usage_start_time)) AS usage_date,
  SUM({cost_expr}) AS daily_cost
FROM `{standard_table_id}`
WHERE export_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 32 DAY)
  AND usage_start_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 30 DAY)
  AND {NON_USAGE_COST_TYPE_FILTER}
  {extra_filter_sql}
GROUP BY 1
HAVING daily_cost > 0
ORDER BY daily_cost DESC
LIMIT 1;
"""
    rows = execute_cached_bigquery_sql(sql=peak_sql, tool_context=tool_context)
    if not rows:
        return None
    raw_date = rows[0].get("usage_date")
    if not raw_date:
        return None
    date_str = str(raw_date).strip()
    return date_str if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str) else None


_SPIKE_FORENSICS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_SPIKE_FORENSICS_CACHE_LOCK = threading.Lock()
MAX_SPIKE_FORENSICS_CACHE = 64
SPIKE_FORENSICS_TTL_HISTORICAL = 3600  # 60 minutes for settled past dates
SPIKE_FORENSICS_TTL_LIVE = 120  # 2 minutes for current/future UTC dates


def clear_spike_forensics_cache() -> None:
    """Clears the cross-session spike forensics cache. Useful for testing."""
    with _SPIKE_FORENSICS_CACHE_LOCK:
        _SPIKE_FORENSICS_CACHE.clear()


def get_spike_forensics(
    date_str: str | None = None,
    project_id: str | None = None,
    service: str | None = None,
    cost_basis: str = "gross",
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Runs deterministic SKU, unit, label, and hourly spend forensics for a spike date.

    When ``date_str`` is omitted or blank, auto-detects the single highest-spend date over
    the last 30 days in a single lightweight BigQuery query (after enforcing
    ``allowed_projects`` scoping). Automatically classifies the top cost-moving domain
    (Gemini/AI, Serverless, BigQuery, External APIs, or Persistent Infra) and dispatches
    the matching historical telemetry probe over the peak-hour UTC window rather than
    defaulting blindly to CAI history.
    """
    from unittest.mock import MagicMock

    from finops_agent.client import standard_table_id

    basis = normalise_cost_basis(cost_basis)
    cost_expr = get_cost_sql_expr(basis)

    clean_project: str | None = None
    if project_id:
        candidate = project_id.strip()
        if not re.fullmatch(r"[a-z0-9\-]+", candidate):
            return {
                "error": f"Invalid project_id '{project_id}'. Must contain only lowercase letters, digits, and hyphens.",
                "date": date_str or "",
            }
        clean_project = candidate

    clean_service: str | None = None
    if service:
        clean_service = re.sub(r"[^a-zA-Z0-9 _/\-\.]", "", service).strip() or None

    resolved_input_date = date_str.strip() if isinstance(date_str, str) else ""
    is_auto_date = resolved_input_date.lower() in _AUTO_DATE_SENTINELS

    # Fail closed before peak-date auto-detection or session blackboard cache reads (B2)
    allowed_projects = _resolve_allowed_projects(tool_context)
    if allowed_projects is not None and (
        len(allowed_projects) == 0 or (clean_project and clean_project not in allowed_projects)
    ):
        if not is_auto_date:
            date_formatted, prev_date_formatted = _resolve_spike_dates(
                resolved_input_date, tool_context
            )
        else:
            date_formatted, prev_date_formatted = "", ""
        return {
            "date": date_formatted,
            "previous_date": prev_date_formatted,
            "currency": "GBP",
            "cost_basis": basis,
            "project_filter": clean_project,
            "service_filter": clean_service,
            "primary_domain": "none",
            "data_access_logs_status": "no_permitted_projects",
            "top_movers": [],
            "hourly_timeline": [],
            "telemetry_probes": [],
            "unit_economics": [],
        }

    if is_auto_date:
        detected_date = _detect_peak_spike_date(
            cost_expr=cost_expr,
            clean_project=clean_project,
            clean_service=clean_service,
            tool_context=tool_context,
        )
        if not detected_date:
            return {
                "date": "",
                "previous_date": "",
                "currency": "GBP",
                "cost_basis": basis,
                "project_filter": clean_project,
                "service_filter": clean_service,
                "primary_domain": "none",
                "note": "No billable spend found in the last 30 days to identify a peak spike date.",
                "top_movers": [],
                "hourly_timeline": [],
                "telemetry_probes": [],
                "unit_economics": [],
            }
        resolved_input_date = detected_date

    date_formatted, prev_date_formatted = _resolve_spike_dates(resolved_input_date, tool_context)

    state = getattr(tool_context, "state", None)
    cache_key = (
        f"spike_forensics_{date_formatted}_{clean_project or 'all'}_"
        f"{(clean_service or 'all').lower().replace(' ', '_')}_{basis}"
    )
    global_cache_key = f"{compute_project_scope_hash(allowed_projects)}::{cache_key}"
    today_utc = datetime.now(UTC).strftime("%Y-%m-%d")
    is_historical = date_formatted < today_utc
    now_ts = time.time()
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
                logger.info(f"[BLACKBOARD HIT] Reusing cached spike forensics '{cache_key}'.")
                return payload
            if (
                isinstance(cached.get("payload"), dict)
                and now_ts - float(cached.get("cached_at", 0.0)) < SPIKE_FORENSICS_TTL_LIVE
            ):
                logger.info(f"[BLACKBOARD HIT] Reusing cached spike forensics '{cache_key}'.")
                return cached["payload"]

    if not force_refresh:
        with _SPIKE_FORENSICS_CACHE_LOCK:
            expired_keys = [k for k, (exp, _) in _SPIKE_FORENSICS_CACHE.items() if now_ts > exp]
            for ek in expired_keys:
                del _SPIKE_FORENSICS_CACHE[ek]
            global_entry = _SPIKE_FORENSICS_CACHE.pop(global_cache_key, None)
            if global_entry is not None:
                _SPIKE_FORENSICS_CACHE[global_cache_key] = global_entry
        if global_entry is not None:
            _, cached_payload = global_entry
            result_copy = copy.deepcopy(cached_payload)
            if state is not None and not isinstance(state, MagicMock):
                state[cache_key] = (
                    result_copy if is_historical else {"cached_at": now_ts, "payload": result_copy}
                )
            logger.info(f"[GLOBAL CACHE HIT] Reusing cross-session spike forensics '{cache_key}'.")
            return result_copy

    extra_filters: list[str] = []
    if clean_project:
        extra_filters.append(f"AND project.id = '{clean_project}'")
    if clean_service:
        extra_filters.append(f"AND LOWER(service.description) LIKE '%{clean_service.lower()}%'")
    extra_filter_sql = "\n  ".join(extra_filters)

    # Query A: Day-over-day SKU, usage unit, and label deltas (standard table with +2d export_time buffer)
    sku_sql = f"""
SELECT
  project.id AS project_id,
  service.description AS service_description,
  sku.description AS sku_description,
  usage.unit AS usage_unit,
  TO_JSON_STRING(labels) AS labels_json,
  TO_JSON_STRING(system_labels) AS system_labels_json,
  ANY_VALUE(currency) AS currency,
  SUM(CASE WHEN DATE(usage_start_time) = '{date_formatted}' THEN {cost_expr} ELSE 0 END) AS spike_day_cost,
  SUM(CASE WHEN DATE(usage_start_time) = '{prev_date_formatted}' THEN {cost_expr} ELSE 0 END) AS prev_day_cost,
  SUM(CASE WHEN DATE(usage_start_time) = '{date_formatted}' THEN usage.amount ELSE 0 END) AS spike_day_usage,
  SUM(CASE WHEN DATE(usage_start_time) = '{prev_date_formatted}' THEN usage.amount ELSE 0 END) AS prev_day_usage
FROM `{standard_table_id}`
WHERE export_time >= TIMESTAMP('{prev_date_formatted}')
  AND export_time < TIMESTAMP_ADD(TIMESTAMP('{date_formatted}'), INTERVAL 3 DAY)
  AND usage_start_time >= TIMESTAMP('{prev_date_formatted}')
  AND usage_start_time < TIMESTAMP_ADD(TIMESTAMP('{date_formatted}'), INTERVAL 1 DAY)
  AND {NON_USAGE_COST_TYPE_FILTER}
  {extra_filter_sql}
GROUP BY 1, 2, 3, 4, 5, 6
HAVING spike_day_cost > 0 OR prev_day_cost > 0
ORDER BY (spike_day_cost - prev_day_cost) DESC
LIMIT 15;
"""

    # Query B: Hour-over-hour spend timeline (UTC)
    hourly_sql = f"""
SELECT
  TIMESTAMP_TRUNC(usage_start_time, HOUR) AS usage_hour,
  SUM({cost_expr}) AS hourly_cost
FROM `{standard_table_id}`
WHERE export_time >= TIMESTAMP('{prev_date_formatted}')
  AND export_time < TIMESTAMP_ADD(TIMESTAMP('{date_formatted}'), INTERVAL 3 DAY)
  AND usage_start_time >= TIMESTAMP('{prev_date_formatted}')
  AND usage_start_time < TIMESTAMP_ADD(TIMESTAMP('{date_formatted}'), INTERVAL 1 DAY)
  AND {NON_USAGE_COST_TYPE_FILTER}
  {extra_filter_sql}
GROUP BY 1
ORDER BY 1 ASC;
"""

    with ThreadPoolExecutor(max_workers=2) as executor:
        sku_future = executor.submit(
            copy_context().run,
            execute_cached_bigquery_sql,
            sql=sku_sql,
            tool_context=_make_thread_tool_context(tool_context, allowed_projects),
        )
        hourly_future = executor.submit(
            copy_context().run,
            execute_cached_bigquery_sql,
            sql=hourly_sql,
            tool_context=_make_thread_tool_context(tool_context, allowed_projects),
        )
        sku_rows = cast(list[dict[str, Any]], sku_future.result())
        hourly_rows = cast(list[dict[str, Any]], hourly_future.result())

    currency = "GBP"
    top_movers: list[dict[str, Any]] = []
    for row in sku_rows:
        if isinstance(row.get("currency"), str) and row["currency"]:
            currency = row["currency"]
        svc = str(row.get("service_description") or "Unknown Service")
        sku = str(row.get("sku_description") or "Unknown SKU")
        spike_cost = float(row.get("spike_day_cost", 0.0) or 0.0)
        prev_cost = float(row.get("prev_day_cost", 0.0) or 0.0)
        delta = spike_cost - prev_cost
        spike_usage = float(row.get("spike_day_usage", 0.0) or 0.0)
        prev_usage = float(row.get("prev_day_usage", 0.0) or 0.0)
        top_movers.append(
            {
                "project_id": str(row.get("project_id") or "unknown-project"),
                "service": svc,
                "sku": sku,
                "domain": classify_spend_domain(svc, sku),
                "usage_unit": str(row.get("usage_unit") or ""),
                "labels": parse_billing_labels(row.get("labels_json")),
                "system_labels": parse_billing_labels(row.get("system_labels_json")),
                "spike_day_cost": round(spike_cost, 4),
                "prev_day_cost": round(prev_cost, 4),
                "cost_delta": round(delta, 4),
                "spike_day_usage": spike_usage,
                "prev_day_usage": prev_usage,
                "usage_delta": spike_usage - prev_usage,
            }
        )

    hourly_timeline, peak_hour, window_start_iso, window_end_iso = _compute_peak_hour_window(
        hourly_rows, date_formatted
    )

    primary_domain = top_movers[0]["domain"] if top_movers else "unknown"

    # Dispatch matching forensic probes for up to top 2 unique (domain, project_id, service) movers
    probe_targets: list[dict[str, Any]] = []
    seen_targets: set[tuple[str, str, str]] = set()
    for mover in top_movers:
        if float(mover["cost_delta"]) <= 0:
            continue
        target_key = (mover["domain"], mover["project_id"], mover["service"])
        if target_key in seen_targets or mover["project_id"] == "unknown-project":
            continue
        seen_targets.add(target_key)
        probe_targets.append(mover)
        if len(probe_targets) >= 2:
            break

    telemetry_probes: list[dict[str, Any]] = []
    if len(probe_targets) == 1:
        mover = probe_targets[0]
        telemetry_probes.append(
            _dispatch_forensic_probe(
                domain=mover["domain"],
                project_id=mover["project_id"],
                service_description=mover["service"],
                date_formatted=date_formatted,
                prev_date_formatted=prev_date_formatted,
                window_start_iso=window_start_iso,
                window_end_iso=window_end_iso,
                cost_expr=cost_expr,
                tool_context=tool_context,
            )
        )
    elif len(probe_targets) > 1:
        with ThreadPoolExecutor(max_workers=len(probe_targets)) as executor:
            futures = [
                executor.submit(
                    copy_context().run,
                    _dispatch_forensic_probe,
                    domain=mover["domain"],
                    project_id=mover["project_id"],
                    service_description=mover["service"],
                    date_formatted=date_formatted,
                    prev_date_formatted=prev_date_formatted,
                    window_start_iso=window_start_iso,
                    window_end_iso=window_end_iso,
                    cost_expr=cost_expr,
                    tool_context=_make_thread_tool_context(tool_context, allowed_projects),
                )
                for mover in probe_targets
            ]
            telemetry_probes = [f.result() for f in futures]

    result: dict[str, Any] = {
        "date": date_formatted,
        "previous_date": prev_date_formatted,
        "currency": currency,
        "cost_basis": basis,
        "project_filter": clean_project,
        "service_filter": clean_service,
        "primary_domain": primary_domain,
        "peak_hour": peak_hour,
        "telemetry_window": {"start_time": window_start_iso, "end_time": window_end_iso},
        "top_movers": top_movers,
        "hourly_timeline": hourly_timeline,
        "telemetry_probes": telemetry_probes,
        "unit_economics": compute_unit_economics(top_movers),
    }
    if primary_domain == "gemini_ai":
        ai_movers = [m for m in top_movers if m["domain"] == "gemini_ai"]
        result["ai_sku_economics"] = analyse_ai_sku_economics(ai_movers)

    write_ts = time.time()
    if state is not None and not isinstance(state, MagicMock):
        state[cache_key] = result if is_historical else {"cached_at": write_ts, "payload": result}
        logger.info(f"[BLACKBOARD WRITE] Saved '{cache_key}' to session state.")

    ttl = SPIKE_FORENSICS_TTL_HISTORICAL if is_historical else SPIKE_FORENSICS_TTL_LIVE
    with _SPIKE_FORENSICS_CACHE_LOCK:
        _SPIKE_FORENSICS_CACHE.pop(global_cache_key, None)
        _SPIKE_FORENSICS_CACHE[global_cache_key] = (write_ts + ttl, copy.deepcopy(result))
        while len(_SPIKE_FORENSICS_CACHE) > MAX_SPIKE_FORENSICS_CACHE:
            _SPIKE_FORENSICS_CACHE.pop(next(iter(_SPIKE_FORENSICS_CACHE)))

    return result
