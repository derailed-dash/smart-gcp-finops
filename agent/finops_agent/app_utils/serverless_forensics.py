"""Serverless (Cloud Run) and BigQuery spend forensics plus unit-economics analysis.

What:
    Provides:
    - ``investigate_cloud_run_forensics`` / ``get_cloud_run_forensics``: correlates Cloud Run
      Monitoring metrics (``container/billable_instance_time``, ``request_count`` by
      ``revision_name`` and ``response_code_class``, CPU/memory utilisations), Cloud Audit Log
      revision deployments (``ReplaceService``/``CreateService``/``UpdateService`` + deployer
      ``principalEmail``), and Cloud Run Admin v2 config checks (flagging ``min-instances > 0``
      or always-allocated CPU in non-production projects/services).
    - ``get_top_bigquery_cost_jobs``: queries ``INFORMATION_SCHEMA.JOBS_BY_PROJECT`` across
      permitted active projects in parallel to pinpoint expensive queries by
      ``total_bytes_billed`` with ``user_email``, ``job_id``, ``referenced_tables``, ``labels``,
      and truncated SQL.
    - ``compute_unit_economics``: separates healthy volume growth from unit-cost efficiency
      regressions (per 1M tokens, per 1k requests, per TB scanned).

Why:
    Modern GCP serverless and data-warehouse spikes are driven by revision misconfigurations,
    cold/idle non-prod warm instances, or single expensive SQL scans where ``resource.name``
    is NULL in standard billing exports.

How:
    Strictly acyclic: imports only ``billing_common``, ``telemetry_probes``, and ``tools``.
    Reuses ``googleapiclient.discovery`` for Cloud Run Admin v2 with no new dependencies.
"""

import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import google.auth
from google.adk.tools import ToolContext

from finops_agent.app_utils.billing_common import (
    numeric_or_default,
    parse_billing_labels,
    resolve_spike_dates,
)
from finops_agent.app_utils.credentials import DISCOVERY_BUILD_LOCK
from finops_agent.app_utils.telemetry_probes import (
    _format_iso_utc,
    _parse_iso_utc,
)
from finops_agent.app_utils.tools import (
    _get_recent_top_spend_projects,
    _resolve_allowed_projects,
    execute_cached_bigquery_sql,
)
from finops_agent.config import settings

logger = logging.getLogger(__name__)

_PROJECT_ID_RE = re.compile(r"^[a-z0-9\-]+$")
_SERVICE_NAME_RE = re.compile(r"^[a-zA-Z0-9._\-]+$")
_BQ_REGION_RE = re.compile(r"^region-[a-z0-9\-]+$")
_NON_PROD_PATTERN = re.compile(
    r"(?:^|[-_\s])(?:dev|development|staging|stage|test|testing|qa|sandbox|scratch|"
    r"demo|preview|nonprod|non-prod|uat|sit|lab|playground|poc)(?:$|[-_\s])",
    re.IGNORECASE,
)

BQ_ON_DEMAND_USD_PER_TB = 6.25
LIVE_JOBS_CACHE_TTL_SECONDS = 120
_MAX_SQL_SNIPPET_CHARS = 300
_MAX_RUN_LIST_PAGES = 20
_DISCOVERY_BUILD_LOCK = DISCOVERY_BUILD_LOCK


def build_google_api_client(
    service_name: str, version: str, creds: Any, timeout_seconds: int = 15
) -> Any:
    """Builds an isolated googleapiclient discovery resource with a socket timeout (single-thread use only)."""
    import google_auth_httplib2
    import httplib2
    from googleapiclient.discovery import build

    authed_http = google_auth_httplib2.AuthorizedHttp(
        creds, http=httplib2.Http(timeout=timeout_seconds)
    )
    with _DISCOVERY_BUILD_LOCK:
        return build(service_name, version, http=authed_http, cache_discovery=False)


def is_non_prod_name(name: str) -> bool:
    """Returns True when a GCP project or Cloud Run service name indicates a non-prod env."""
    if not name or not isinstance(name, str):
        return False
    return bool(_NON_PROD_PATTERN.search(name.strip()))


def _resolve_bq_region(location: str | None = None) -> str:
    """Normalises a BigQuery location string into an ``INFORMATION_SCHEMA`` region qualifier."""
    raw = (location or settings.google_cloud_billing_location or "us").strip().lower()
    if _BQ_REGION_RE.fullmatch(raw):
        return raw
    if raw in ("eu", "europe"):
        return "region-eu"
    if raw == "us":
        return "region-us"
    candidate = f"region-{raw}"
    if _BQ_REGION_RE.fullmatch(candidate):
        return candidate
    return "region-us"


def _parse_referenced_tables(raw: Any) -> list[str]:
    """Parses BigQuery ``TO_JSON_STRING(referenced_tables)`` into ``project.dataset.table`` IDs."""
    parsed: Any = raw
    if isinstance(raw, str):
        if not raw.strip():
            return []
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return []
    if not isinstance(parsed, list):
        return []
    tables: list[str] = []
    for item in parsed:
        if isinstance(item, dict):
            parts = [
                str(item.get("project_id") or "").strip(),
                str(item.get("dataset_id") or "").strip(),
                str(item.get("table_id") or "").strip(),
            ]
            if all(parts):
                tables.append(".".join(parts))
        elif isinstance(item, str) and item.strip():
            tables.append(item.strip())
    return list(dict.fromkeys(tables))


def _truncate_sql_snippet(query_text: Any, max_chars: int = _MAX_SQL_SNIPPET_CHARS) -> str:
    """Collapses whitespace and truncates a SQL string safely for report output."""
    if not query_text or not isinstance(query_text, str):
        return ""
    compact = re.sub(r"\s+", " ", query_text).strip()
    if len(compact) <= max_chars:
        return compact
    return compact[:max_chars].rstrip() + "..."


def _extract_location_and_service(resource_name: str) -> tuple[str, str]:
    """Extracts ``(location, service_name)`` from a Cloud Run v2 resource path."""
    parts = (resource_name or "").strip().split("/")
    location = ""
    svc = ""
    if "locations" in parts:
        idx = parts.index("locations")
        if idx + 1 < len(parts):
            location = parts[idx + 1]
    if "services" in parts:
        idx = parts.index("services")
        if idx + 1 < len(parts):
            svc = parts[idx + 1]
    return location, svc


def _query_cloud_run_monitoring_project(
    m_client: Any,
    proj: str,
    interval: Any,
    view_enum: Any,
    safe_service: str | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Queries Cloud Run Monitoring metrics for one project, grouped by service/revision."""
    notes: list[str] = []
    rev_map: dict[tuple[str, str], dict[str, Any]] = {}
    svc_filter = f' AND resource.labels.service_name = "{safe_service}"' if safe_service else ""

    metric_specs = [
        ("billable_instance_time", "run.googleapis.com/container/billable_instance_time"),
        ("request_count", "run.googleapis.com/request_count"),
        ("cpu_util", "run.googleapis.com/container/cpu/utilizations"),
        ("mem_util", "run.googleapis.com/container/memory/utilizations"),
    ]

    for key, metric_type in metric_specs:
        flt = f'metric.type = "{metric_type}" AND resource.type = "cloud_run_revision"{svc_filter}'
        try:
            series = m_client.list_time_series(
                request={
                    "name": f"projects/{proj}",
                    "filter": flt,
                    "interval": interval,
                    "view": view_enum,
                }
            )
            for ts in series:
                svc = str(ts.resource.labels.get("service_name", "unknown-service"))
                rev = str(ts.resource.labels.get("revision_name", "unknown-revision"))
                bucket = rev_map.setdefault(
                    (svc, rev),
                    {
                        "project_id": proj,
                        "service_name": svc,
                        "revision_name": rev,
                        "billable_instance_seconds": 0.0,
                        "request_count": 0,
                        "error_5xx_count": 0,
                        "_cpu_weighted_sum": 0.0,
                        "_cpu_weight": 0.0,
                        "_mem_weighted_sum": 0.0,
                        "_mem_weight": 0.0,
                    },
                )
                if key == "billable_instance_time":
                    for pt in ts.points:
                        val = numeric_or_default(getattr(pt.value, "double_value", None), 0.0)
                        if val == 0.0:
                            val = numeric_or_default(getattr(pt.value, "int64_value", None), 0.0)
                        bucket["billable_instance_seconds"] += val
                elif key == "request_count":
                    resp_class = str(ts.metric.labels.get("response_code_class", ""))
                    cnt = sum(
                        int(numeric_or_default(getattr(pt.value, "int64_value", None), 0.0))
                        for pt in ts.points
                    )
                    bucket["request_count"] += cnt
                    if resp_class.startswith("5"):
                        bucket["error_5xx_count"] += cnt
                elif key == "cpu_util":
                    for pt in ts.points:
                        dist = getattr(pt.value, "distribution_value", None)
                        mean = numeric_or_default(getattr(dist, "mean", None), -1.0)
                        if mean >= 0.0:
                            weight = numeric_or_default(getattr(dist, "count", None), 0.0)
                            w = weight if weight > 0.0 else 1.0
                            bucket["_cpu_weighted_sum"] += mean * w
                            bucket["_cpu_weight"] += w
                elif key == "mem_util":
                    for pt in ts.points:
                        dist = getattr(pt.value, "distribution_value", None)
                        mean = numeric_or_default(getattr(dist, "mean", None), -1.0)
                        if mean >= 0.0:
                            weight = numeric_or_default(getattr(dist, "count", None), 0.0)
                            w = weight if weight > 0.0 else 1.0
                            bucket["_mem_weighted_sum"] += mean * w
                            bucket["_mem_weight"] += w
        except Exception as exc:
            logger.warning("Cloud Run monitoring query %s failed for %s: %s", key, proj, exc)
            notes.append(f"{proj} ({key}): {exc}")

    rows: list[dict[str, Any]] = []
    for bucket in rev_map.values():
        cpu_w = bucket.pop("_cpu_weight")
        cpu_ws = bucket.pop("_cpu_weighted_sum")
        mem_w = bucket.pop("_mem_weight")
        mem_ws = bucket.pop("_mem_weighted_sum")
        req_cnt = int(bucket["request_count"])
        err_5xx = int(bucket["error_5xx_count"])
        bucket["billable_instance_seconds"] = round(bucket["billable_instance_seconds"], 2)
        bucket["error_5xx_rate_pct"] = round((err_5xx / req_cnt) * 100.0, 2) if req_cnt > 0 else 0.0
        bucket["avg_cpu_utilisation"] = round(cpu_ws / cpu_w, 4) if cpu_w > 0.0 else None
        bucket["avg_memory_utilisation"] = round(mem_ws / mem_w, 4) if mem_w > 0.0 else None
        rows.append(bucket)
    return rows, notes


def _query_cloud_run_deployments_project(
    log_client: Any,
    proj: str,
    start_iso: str,
    end_iso: str,
    safe_service: str | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Queries Cloud Audit Logs for Cloud Run revision deployments in a single project."""
    svc_clause = (
        f' AND protoPayload.resourceName:"/services/{safe_service}"' if safe_service else ""
    )
    log_filter = (
        'protoPayload.serviceName="run.googleapis.com" '
        'AND (protoPayload.methodName:"ReplaceService" '
        'OR protoPayload.methodName:"CreateService" '
        'OR protoPayload.methodName:"UpdateService") '
        f'AND timestamp >= "{start_iso}" AND timestamp <= "{end_iso}"{svc_clause}'
    )
    deploys: list[dict[str, Any]] = []
    notes: list[str] = []
    try:
        entries = list(
            log_client.list_entries(
                resource_names=[f"projects/{proj}"],
                filter_=log_filter,
                order_by="timestamp desc",
                max_results=50,
            )
        )
        for entry in entries:
            proto: dict[str, Any] = {}
            ts_val = getattr(entry, "timestamp", None)
            if hasattr(entry, "payload") and isinstance(entry.payload, dict):
                proto = entry.payload
            elif hasattr(entry, "to_api_repr"):
                repr_data = entry.to_api_repr()
                if isinstance(repr_data, dict):
                    proto = repr_data.get("protoPayload", {}) or {}
                    ts_val = ts_val or repr_data.get("timestamp")
            auth = proto.get("authenticationInfo", {}) or {}
            resp = proto.get("response", {}) or {}
            resource_name = str(proto.get("resourceName", "") or "")
            _, svc_name = _extract_location_and_service(resource_name)
            if safe_service and svc_name != safe_service:
                continue
            latest_rev = str(resp.get("latestCreatedRevision") or resp.get("name") or "")
            rev_name = latest_rev.split("/")[-1] if "/" in latest_rev else latest_rev
            ts_str = (
                _format_iso_utc(_parse_iso_utc(ts_val))
                if isinstance(ts_val, (datetime, str)) and ts_val
                else ""
            )
            deploys.append(
                {
                    "project_id": proj,
                    "service_name": svc_name or resource_name,
                    "revision_name": rev_name,
                    "method": str(proto.get("methodName", "") or ""),
                    "principal": str(auth.get("principalEmail", "unknown-caller") or ""),
                    "timestamp": ts_str,
                }
            )
    except Exception as exc:
        logger.warning("Cloud Run deploy audit query failed for %s: %s", proj, exc)
        notes.append(f"{proj}: could not query Cloud Run deployment audit logs ({exc})")
    return deploys, notes


def _audit_cloud_run_configs_project(
    run_api: Any,
    proj: str,
    safe_service: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Lists Cloud Run Admin v2 services in one project (paginated) and flags non-prod waste."""
    configs: list[dict[str, Any]] = []
    flags: list[dict[str, Any]] = []
    notes: list[str] = []
    try:
        services_resource = run_api.projects().locations().services()
        req = services_resource.list(parent=f"projects/{proj}/locations/-")
        pages_read = 0
        resp: dict[str, Any] = {}
        while req is not None and pages_read < _MAX_RUN_LIST_PAGES:
            resp = req.execute() or {}
            pages_read += 1
            for svc in resp.get("services", []) or []:
                full_name = str(svc.get("name", "") or "")
                location, svc_name = _extract_location_and_service(full_name)
                if safe_service and svc_name != safe_service:
                    continue
                template = svc.get("template", {}) or {}
                tpl_scaling = template.get("scaling", {}) or {}
                svc_scaling = svc.get("scaling", {}) or {}
                min_inst = int(
                    numeric_or_default(
                        tpl_scaling.get("minInstanceCount", svc_scaling.get("minInstanceCount", 0)),
                        0.0,
                    )
                )
                raw_max = tpl_scaling.get("maxInstanceCount", svc_scaling.get("maxInstanceCount"))
                max_inst = int(numeric_or_default(raw_max, 0.0)) if raw_max is not None else None
                containers = template.get("containers", []) or []
                # In proto3 JSON, false booleans are omitted: when resources.limits is present
                # and cpuIdle is absent, Cloud Run v2 treats cpuIdle as False (always-allocated CPU).
                cpu_idle = not any(
                    isinstance(c, dict)
                    and isinstance(c.get("resources"), dict)
                    and (
                        c["resources"].get("cpuIdle") is False
                        or (bool(c["resources"].get("limits")) and "cpuIdle" not in c["resources"])
                    )
                    for c in containers
                )
                always_allocated_cpu = not cpu_idle
                timeout = str(template.get("timeout", "") or "")
                non_prod = is_non_prod_name(proj) or is_non_prod_name(svc_name)

                cfg = {
                    "project_id": proj,
                    "service_name": svc_name,
                    "location": location,
                    "min_instances": min_inst,
                    "max_instances": max_inst,
                    "cpu_idle": cpu_idle,
                    "always_allocated_cpu": always_allocated_cpu,
                    "timeout": timeout,
                    "is_non_prod": non_prod,
                }
                configs.append(cfg)
                if non_prod and (min_inst > 0 or always_allocated_cpu):
                    reasons: list[str] = []
                    if min_inst > 0:
                        reasons.append(f"minInstanceCount={min_inst}")
                    if always_allocated_cpu:
                        reasons.append("cpuIdle=False (always-allocated CPU)")
                    flags.append(
                        {
                            "project_id": proj,
                            "service_name": svc_name,
                            "location": location,
                            "min_instances": min_inst,
                            "always_allocated_cpu": always_allocated_cpu,
                            "reasons": reasons,
                        }
                    )
            if not resp.get("nextPageToken"):
                break
            req = services_resource.list_next(previous_request=req, previous_response=resp)
        if pages_read >= _MAX_RUN_LIST_PAGES and resp.get("nextPageToken"):
            notes.append(
                f"{proj}: Cloud Run Admin v2 service list truncated at {_MAX_RUN_LIST_PAGES} pages."
            )
    except Exception as exc:
        logger.warning("Cloud Run Admin v2 config listing failed for %s: %s", proj, exc)
        notes.append(
            f"{proj}: Cloud Run Admin v2 config check unavailable (check roles/run.viewer "
            f"and run.googleapis.com API): {exc}"
        )
    return configs, flags, notes


def investigate_cloud_run_forensics(
    project_ids: list[str],
    start_time: str | datetime,
    end_time: str | datetime,
    service_name: str | None = None,
) -> dict[str, Any]:
    """Correlates Cloud Run Monitoring metrics, Audit Log deploys, and Admin v2 configs."""
    clean_projects = [
        p.strip()
        for p in dict.fromkeys(project_ids)
        if isinstance(p, str) and _PROJECT_ID_RE.fullmatch(p.strip())
    ]
    safe_service = (
        service_name.strip()
        if isinstance(service_name, str) and _SERVICE_NAME_RE.fullmatch(service_name.strip())
        else None
    )
    start_dt = _parse_iso_utc(start_time)
    end_dt = _parse_iso_utc(end_time)
    start_iso = _format_iso_utc(start_dt)
    end_iso = _format_iso_utc(end_dt)

    if not clean_projects:
        return {
            "start_time": start_iso,
            "end_time": end_iso,
            "target_projects": [],
            "service_filter": safe_service,
            "revision_metrics": [],
            "recent_deployments": [],
            "service_configs": [],
            "non_prod_waste_flags": [],
            "config_audit_notes": [],
            "monitoring_notes": [],
            "deploy_audit_notes": [],
        }

    revision_metrics: list[dict[str, Any]] = []
    recent_deployments: list[dict[str, Any]] = []
    service_configs: list[dict[str, Any]] = []
    non_prod_waste_flags: list[dict[str, Any]] = []
    monitoring_notes: list[str] = []
    deploy_audit_notes: list[str] = []
    config_audit_notes: list[str] = []

    mon_client = None
    mon_interval = None
    mon_view = None
    try:
        from google.cloud import monitoring_v3

        mon_creds, _ = google.auth.default()
        mon_client = monitoring_v3.MetricServiceClient(credentials=mon_creds)
        mon_interval = monitoring_v3.TimeInterval(
            {
                "start_time": {"seconds": int(start_dt.timestamp())},
                "end_time": {"seconds": int(end_dt.timestamp())},
            }
        )
        mon_view = monitoring_v3.ListTimeSeriesRequest.TimeSeriesView.FULL
    except Exception as exc:
        logger.warning("Could not initialise Cloud Monitoring client for Cloud Run: %s", exc)
        monitoring_notes.append(f"Cloud Monitoring client unavailable: {exc}")

    log_client = None
    try:
        from google.cloud import logging as cloud_logging

        log_creds, default_proj = google.auth.default(
            scopes=["https://www.googleapis.com/auth/logging.read"]
        )
        target_proj = settings.google_cloud_billing_project or default_proj
        log_client = cloud_logging.Client(credentials=log_creds, project=target_proj)
    except Exception as exc:
        logger.warning("Could not initialise Cloud Logging client for Cloud Run deploys: %s", exc)
        deploy_audit_notes.append(f"Cloud Logging client unavailable: {exc}")

    run_creds = None
    try:
        run_creds, _ = google.auth.default()
    except Exception as exc:
        logger.warning("Could not initialise credentials for Cloud Run Admin v2: %s", exc)
        config_audit_notes.append(f"Cloud Run Admin v2 client unavailable: {exc}")

    def probe_project(proj: str) -> dict[str, Any]:
        out: dict[str, Any] = {
            "revs": [],
            "mon_notes": [],
            "deploys": [],
            "dep_notes": [],
            "cfgs": [],
            "flags": [],
            "cfg_notes": [],
        }
        if mon_client is not None:
            out["revs"], out["mon_notes"] = _query_cloud_run_monitoring_project(
                mon_client, proj, mon_interval, mon_view, safe_service
            )
        if log_client is not None:
            out["deploys"], out["dep_notes"] = _query_cloud_run_deployments_project(
                log_client, proj, start_iso, end_iso, safe_service
            )
        if run_creds is not None:
            # googleapiclient (httplib2) is NOT thread-safe: build an isolated client per thread
            try:
                thread_run_api = build_google_api_client("run", "v2", run_creds)
                out["cfgs"], out["flags"], out["cfg_notes"] = _audit_cloud_run_configs_project(
                    thread_run_api, proj, safe_service
                )
            except Exception as exc:
                logger.warning("Cloud Run Admin v2 build failed for %s: %s", proj, exc)
                out["cfg_notes"].append(f"{proj}: Cloud Run Admin v2 client unavailable: {exc}")
        return out

    with ThreadPoolExecutor(max_workers=min(len(clean_projects), 5)) as executor:
        for out in executor.map(probe_project, clean_projects):
            revision_metrics.extend(out["revs"])
            monitoring_notes.extend(out["mon_notes"])
            recent_deployments.extend(out["deploys"])
            deploy_audit_notes.extend(out["dep_notes"])
            service_configs.extend(out["cfgs"])
            non_prod_waste_flags.extend(out["flags"])
            config_audit_notes.extend(out["cfg_notes"])

    revision_metrics.sort(
        key=lambda r: (float(r["billable_instance_seconds"]), int(r["request_count"])),
        reverse=True,
    )
    recent_deployments.sort(key=lambda d: d.get("timestamp", ""), reverse=True)

    return {
        "start_time": start_iso,
        "end_time": end_iso,
        "target_projects": clean_projects,
        "service_filter": safe_service,
        "revision_metrics": revision_metrics,
        "recent_deployments": recent_deployments,
        "service_configs": service_configs,
        "non_prod_waste_flags": non_prod_waste_flags,
        "config_audit_notes": config_audit_notes,
        "monitoring_notes": monitoring_notes,
        "deploy_audit_notes": deploy_audit_notes,
    }


def get_cloud_run_forensics(
    days: int = 7,
    date_str: str | None = None,
    project_id: str | None = None,
    service_name: str | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Analyses Cloud Run revision metrics, deployments, and non-prod warm-instance waste."""
    from unittest.mock import MagicMock

    allowed_projects = _resolve_allowed_projects(tool_context)
    lookback = min(max(int(days or 7), 1), 90)

    clean_project: str | None = None
    if project_id:
        candidate = project_id.strip()
        if not _PROJECT_ID_RE.fullmatch(candidate):
            return {
                "error": (
                    f"Invalid project_id '{project_id}'. "
                    "Must contain only lowercase letters, digits, and hyphens."
                ),
            }
        clean_project = candidate

    if allowed_projects is not None and (
        len(allowed_projects) == 0 or (clean_project and clean_project not in allowed_projects)
    ):
        return {
            "status": "no_permitted_projects",
            "days": lookback,
            "date": date_str,
            "target_projects": [],
            "revision_metrics": [],
            "recent_deployments": [],
            "service_configs": [],
            "non_prod_waste_flags": [],
            "config_audit_notes": [],
            "monitoring_notes": [],
            "deploy_audit_notes": [],
        }

    clean_service: str | None = None
    if service_name:
        svc_cand = service_name.strip()
        if not _SERVICE_NAME_RE.fullmatch(svc_cand):
            return {
                "error": (
                    f"Invalid service_name '{service_name}'. "
                    "Must contain only letters, digits, dots, underscores, and hyphens."
                ),
            }
        clean_service = svc_cand

    now_ts = time.time()
    state = getattr(tool_context, "state", None)
    cache_key = (
        f"cloud_run_forensics_{lookback}d_{date_str or 'window'}_"
        f"{clean_project or 'all'}_{clean_service or 'all'}"
    )
    if state is not None and not isinstance(state, MagicMock):
        cached = state.get(cache_key)
        if isinstance(cached, dict):
            if date_str:
                logger.info("[BLACKBOARD HIT] Reusing cached Cloud Run forensics '%s'.", cache_key)
                return cached
            if (
                isinstance(cached.get("payload"), dict)
                and now_ts - float(cached.get("cached_at", 0.0)) < LIVE_JOBS_CACHE_TTL_SECONDS
            ):
                logger.info("[BLACKBOARD HIT] Reusing cached Cloud Run forensics '%s'.", cache_key)
                return cached["payload"]

    now = datetime.now(UTC)
    telemetry_window_capped_days: int | None = None
    if date_str:
        recent_spikes = (
            state.get("recentSpikes")
            if state is not None and not isinstance(state, MagicMock)
            else None
        )
        date_formatted, _ = resolve_spike_dates(date_str, recent_spikes)
        window_start_iso = f"{date_formatted}T00:00:00Z"
        window_end_iso = f"{date_formatted}T23:59:59Z"
    else:
        capped_days = min(lookback, 7)
        if lookback > 7:
            telemetry_window_capped_days = capped_days
        window_start_iso = _format_iso_utc(now - timedelta(days=capped_days))
        window_end_iso = _format_iso_utc(now)

    if clean_project:
        target_projects = [clean_project]
    elif allowed_projects is not None:
        target_projects = (
            _get_recent_top_spend_projects(
                tool_context=tool_context,
                allowed_projects=allowed_projects,
                limit=5,
                lookback_days=7,
            )
            or sorted(allowed_projects)[:5]
        )
    elif settings.google_cloud_billing_project:
        target_projects = [settings.google_cloud_billing_project]
    else:
        target_projects = []

    probe = investigate_cloud_run_forensics(
        project_ids=target_projects,
        start_time=window_start_iso,
        end_time=window_end_iso,
        service_name=clean_service,
    )
    result: dict[str, Any] = {
        "status": "ok",
        "days": lookback,
        "date": date_str,
        "telemetry_window": {"start_time": window_start_iso, "end_time": window_end_iso},
        **probe,
    }
    if telemetry_window_capped_days is not None:
        result["telemetry_window_capped_days"] = telemetry_window_capped_days

    if state is not None and not isinstance(state, MagicMock):
        state[cache_key] = result if date_str else {"cached_at": now_ts, "payload": result}
        logger.info("[BLACKBOARD WRITE] Saved '%s' to session state.", cache_key)

    return result


def get_top_bigquery_cost_jobs(
    hours: int = 24,
    project_id: str | None = None,
    project_ids: list[str] | None = None,
    location: str | None = None,
    limit: int = 10,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Queries ``INFORMATION_SCHEMA.JOBS_BY_PROJECT`` for top BigQuery jobs by bytes billed."""
    from unittest.mock import MagicMock

    allowed_projects = _resolve_allowed_projects(tool_context)
    clamped_hours = min(max(int(hours or 24), 1), 168)
    clamped_limit = min(max(int(limit or 10), 1), 25)
    bq_region = _resolve_bq_region(location)

    clean_project: str | None = None
    if project_id:
        candidate = project_id.strip()
        if not _PROJECT_ID_RE.fullmatch(candidate):
            return {
                "error": (
                    f"Invalid project_id '{project_id}'. "
                    "Must contain only lowercase letters, digits, and hyphens."
                ),
            }
        clean_project = candidate

    clean_project_list: list[str] | None = None
    if not clean_project and project_ids is not None:
        validated: list[str] = []
        for item in project_ids:
            candidate = str(item).strip()
            if not _PROJECT_ID_RE.fullmatch(candidate):
                return {
                    "error": (
                        f"Invalid project_id '{item}' in project_ids. "
                        "Must contain only lowercase letters, digits, and hyphens."
                    ),
                }
            if candidate not in validated:
                validated.append(candidate)
        clean_project_list = validated

    if allowed_projects is not None:
        allowed_set = set(allowed_projects)
        if len(allowed_set) == 0 or (clean_project and clean_project not in allowed_set):
            return {
                "status": "no_permitted_projects",
                "hours": clamped_hours,
                "limit": clamped_limit,
                "bq_region": bq_region,
                "unit_cost_per_tb_usd": BQ_ON_DEMAND_USD_PER_TB,
                "target_projects": [],
                "total_bytes_billed": 0,
                "total_tb_billed": 0.0,
                "total_estimated_cost_usd": 0.0,
                "jobs": [],
                "project_errors": [],
                "scope_note": "No permitted target projects resolved for BigQuery job forensics.",
            }
        if clean_project_list is not None:
            clean_project_list = [p for p in clean_project_list if p in allowed_set]
            if not clean_project_list:
                return {
                    "status": "no_permitted_projects",
                    "hours": clamped_hours,
                    "limit": clamped_limit,
                    "bq_region": bq_region,
                    "unit_cost_per_tb_usd": BQ_ON_DEMAND_USD_PER_TB,
                    "target_projects": [],
                    "total_bytes_billed": 0,
                    "total_tb_billed": 0.0,
                    "total_estimated_cost_usd": 0.0,
                    "jobs": [],
                    "project_errors": [],
                    "scope_note": "No permitted target projects resolved for BigQuery job forensics.",
                }

    if clean_project:
        cache_scope = clean_project
    elif clean_project_list is not None:
        cache_scope = ",".join(sorted(clean_project_list)) or "none"
    else:
        cache_scope = "all"

    now_ts = time.time()
    ttl_bucket = int(now_ts // LIVE_JOBS_CACHE_TTL_SECONDS)
    state = getattr(tool_context, "state", None)
    cache_key = f"top_bq_jobs_{clamped_hours}h_{clamped_limit}_{cache_scope}_{bq_region}"
    if state is not None and not isinstance(state, MagicMock):
        cached = state.get(cache_key)
        if isinstance(cached, dict) and isinstance(cached.get("payload"), dict):
            if now_ts - float(cached.get("cached_at", 0.0)) < LIVE_JOBS_CACHE_TTL_SECONDS:
                logger.info("[BLACKBOARD HIT] Reusing cached BigQuery top jobs '%s'.", cache_key)
                return cached["payload"]

    if clean_project:
        target_projects = [clean_project]
    elif clean_project_list is not None:
        target_projects = clean_project_list
    elif allowed_projects is not None:
        target_projects = (
            _get_recent_top_spend_projects(
                tool_context=tool_context,
                allowed_projects=allowed_projects,
                limit=5,
                lookback_days=7,
            )
            or sorted(allowed_projects)[:5]
        )
    elif settings.google_cloud_billing_project:
        target_projects = [settings.google_cloud_billing_project]
    else:
        target_projects = []

    # Build a read-only snapshot of allowed_projects for worker threads so tool_context.state
    # is never mutated concurrently inside ThreadPoolExecutor.
    thread_state: dict[str, Any] = {}
    if allowed_projects is not None:
        thread_state["allowed_projects"] = list(allowed_projects)
    thread_session = SimpleNamespace(
        id=f"{getattr(getattr(tool_context, 'session', None), 'id', 'default')}-t{ttl_bucket}"
    )

    def query_project(proj: str) -> tuple[list[dict[str, Any]], str | None]:
        thread_ctx = SimpleNamespace(state=dict(thread_state), session=thread_session, user_id=None)
        sql = f"""
SELECT
  project_id,
  job_id,
  user_email,
  job_type,
  statement_type,
  creation_time,
  total_bytes_billed,
  total_slot_ms,
  cache_hit,
  TO_JSON_STRING(referenced_tables) AS referenced_tables_json,
  TO_JSON_STRING(labels) AS labels_json,
  SUBSTR(query, 1, 500) AS query_text
FROM `{proj}`.`{bq_region}`.INFORMATION_SCHEMA.JOBS_BY_PROJECT
WHERE creation_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {clamped_hours} HOUR)
  AND state = 'DONE'
  AND total_bytes_billed > 0
  AND (statement_type IS NULL OR statement_type != 'SCRIPT')
ORDER BY total_bytes_billed DESC
LIMIT {clamped_limit};
"""
        try:
            rows = execute_cached_bigquery_sql(sql=sql, tool_context=thread_ctx)
            jobs_out: list[dict[str, Any]] = []
            for row in rows:
                bytes_billed = int(numeric_or_default(row.get("total_bytes_billed"), 0.0))
                tb_billed = bytes_billed / float(1024**4)
                est_usd = tb_billed * BQ_ON_DEMAND_USD_PER_TB
                jobs_out.append(
                    {
                        "project_id": str(row.get("project_id") or proj),
                        "job_id": str(row.get("job_id") or ""),
                        "user_email": str(row.get("user_email") or "unknown"),
                        "job_type": str(row.get("job_type") or ""),
                        "statement_type": str(row.get("statement_type") or ""),
                        "creation_time": str(row.get("creation_time") or ""),
                        "total_bytes_billed": bytes_billed,
                        "tb_billed": round(tb_billed, 4),
                        "estimated_cost_usd": round(est_usd, 4),
                        "total_slot_ms": int(numeric_or_default(row.get("total_slot_ms"), 0.0)),
                        "cache_hit": bool(row.get("cache_hit", False)),
                        "referenced_tables": _parse_referenced_tables(
                            row.get("referenced_tables_json")
                        ),
                        "labels": parse_billing_labels(row.get("labels_json")),
                        "query_snippet": _truncate_sql_snippet(row.get("query_text")),
                    }
                )
            return jobs_out, None
        except Exception as exc:
            logger.warning(
                "Could not query INFORMATION_SCHEMA.JOBS_BY_PROJECT for %s (%s): %s",
                proj,
                bq_region,
                exc,
            )
            return [], f"{proj} ({bq_region}): {exc}"

    all_jobs: list[dict[str, Any]] = []
    project_errors: list[str] = []
    if target_projects:
        with ThreadPoolExecutor(max_workers=min(len(target_projects), 5)) as executor:
            for jobs_out, err in executor.map(query_project, target_projects):
                all_jobs.extend(jobs_out)
                if err:
                    project_errors.append(err)

    all_jobs.sort(key=lambda j: int(j["total_bytes_billed"]), reverse=True)
    top_jobs = all_jobs[:clamped_limit]
    total_bytes = sum(int(j["total_bytes_billed"]) for j in top_jobs)
    total_tb = total_bytes / float(1024**4)

    result: dict[str, Any] = {
        "status": "ok",
        "hours": clamped_hours,
        "limit": clamped_limit,
        "bq_region": bq_region,
        "unit_cost_per_tb_usd": BQ_ON_DEMAND_USD_PER_TB,
        "target_projects": target_projects,
        "total_bytes_billed": total_bytes,
        "total_tb_billed": round(total_tb, 4),
        "total_estimated_cost_usd": round(total_tb * BQ_ON_DEMAND_USD_PER_TB, 4),
        "jobs": top_jobs,
        "project_errors": project_errors,
        "scope_note": (
            f"Queried INFORMATION_SCHEMA.JOBS_BY_PROJECT in `{bq_region}` across "
            f"{len(target_projects)} permitted project(s) (excluding SCRIPT parent jobs to "
            f"prevent double-counting). Totals cover the top {len(top_jobs)} returned jobs; "
            f"on-demand estimate uses ${BQ_ON_DEMAND_USD_PER_TB:.2f}/TiB (1024^4 bytes, "
            "does not reflect flat-rate/edition reservations)."
        ),
    }

    if state is not None and not isinstance(state, MagicMock):
        state[cache_key] = {"cached_at": now_ts, "payload": result}
        logger.info("[BLACKBOARD WRITE] Saved '%s' to session state.", cache_key)

    return result


def _normalise_usage_scale(usage_unit: str) -> tuple[float, str]:
    """Maps a raw billing ``usage.unit`` to a human-readable FinOps unit-economics scale."""
    u = (usage_unit or "").strip().lower()
    if "token" in u:
        return 1_000_000.0, "1M tokens"
    if "request" in u or "call" in u or "invocation" in u:
        return 1_000.0, "1k requests"
    # Preserve time-weighted storage/memory units (e.g. gibibyte-months, byte-seconds)
    if any(suffix in u for suffix in ("-month", "-second", "-hour", "month", "second", "hour")):
        return 1.0, usage_unit or "unit"
    if u in ("tebibyte", "tebibytes", "tb", "tib"):
        return 1.0, "TB"
    if u in ("gibibyte", "gibibytes", "gb", "gib"):
        return 1024.0, "TB"
    if u in ("byte", "bytes"):
        return float(1024**4), "TB"
    return 1.0, usage_unit or "unit"


def compute_unit_economics(top_movers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Separates healthy traffic/volume growth from unit-cost efficiency regressions."""
    results: list[dict[str, Any]] = []
    for mover in top_movers:
        spike_cost = numeric_or_default(mover.get("spike_day_cost"), 0.0)
        prev_cost = numeric_or_default(mover.get("prev_day_cost"), 0.0)
        if spike_cost <= 0 and prev_cost <= 0:
            continue

        spike_usage = numeric_or_default(mover.get("spike_day_usage"), 0.0)
        prev_usage = numeric_or_default(mover.get("prev_day_usage"), 0.0)
        raw_unit = str(mover.get("usage_unit") or "")
        scale, unit_label = _normalise_usage_scale(raw_unit)

        spike_units = spike_usage / scale if scale else 0.0
        prev_units = prev_usage / scale if scale else 0.0

        spike_unit_cost = (spike_cost / spike_units) if spike_units > 0 else None
        prev_unit_cost = (prev_cost / prev_units) if prev_units > 0 else None

        usage_delta_pct = (
            ((spike_units - prev_units) / prev_units) * 100.0 if prev_units > 0 else None
        )
        unit_cost_delta_pct = (
            ((spike_unit_cost - prev_unit_cost) / prev_unit_cost) * 100.0
            if (spike_unit_cost is not None and prev_unit_cost is not None and prev_unit_cost > 0)
            else None
        )

        if usage_delta_pct is None or unit_cost_delta_pct is None:
            driver = "insufficient_baseline"
        elif usage_delta_pct >= 10.0 and unit_cost_delta_pct >= 10.0:
            driver = "mixed_volume_and_unit_cost"
        elif unit_cost_delta_pct >= 10.0 and unit_cost_delta_pct > usage_delta_pct:
            driver = "efficiency_regression"
        elif usage_delta_pct >= 10.0:
            driver = "volume_growth"
        elif unit_cost_delta_pct <= -10.0:
            driver = "efficiency_improvement"
        elif usage_delta_pct <= -10.0:
            driver = "volume_decline"
        else:
            driver = "stable"

        results.append(
            {
                "project_id": str(mover.get("project_id") or "unknown-project"),
                "service": str(mover.get("service") or ""),
                "sku": str(mover.get("sku") or ""),
                "unit_label": unit_label,
                "spike_units": round(spike_units, 4),
                "prev_units": round(prev_units, 4),
                "usage_delta_pct": (
                    round(usage_delta_pct, 2) if usage_delta_pct is not None else None
                ),
                "spike_unit_cost": (
                    round(spike_unit_cost, 4) if spike_unit_cost is not None else None
                ),
                "prev_unit_cost": (
                    round(prev_unit_cost, 4) if prev_unit_cost is not None else None
                ),
                "unit_cost_delta_pct": (
                    round(unit_cost_delta_pct, 2) if unit_cost_delta_pct is not None else None
                ),
                "driver": driver,
            }
        )
    return results
