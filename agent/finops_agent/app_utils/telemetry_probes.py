"""Reusable Cloud Monitoring and Cloud Audit Log telemetry window probes.

What:
    Provides sanitised, arbitrary-window Cloud Monitoring ``serviceruntime`` and Cloud Audit
    Log query helpers, 5xx error folding, and Data Access log disclosure formatting.

Why:
    Shared between ``tools.py`` (intra-day checks) and ``forensics_tools.py`` (historical spike
    forensics) without creating a circular import between those modules.
"""

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

import google.auth

from finops_agent.config import settings

logger = logging.getLogger(__name__)

_SAFE_SERVICE_ID_RE = re.compile(r"^[a-zA-Z0-9._\-]+$")


def _sanitise_service_ids(service_ids: list[str]) -> list[str]:
    """Filters service identifiers strictly to safe Cloud Monitoring/Logging characters."""
    return list(
        dict.fromkeys(
            s.strip()
            for s in service_ids
            if isinstance(s, str) and _SAFE_SERVICE_ID_RE.fullmatch(s.strip())
        )
    )


def _parse_iso_utc(ts: str | datetime) -> datetime:
    """Parses an ISO-8601 timestamp string or datetime into a timezone-aware UTC datetime."""
    if isinstance(ts, datetime):
        return ts.astimezone(UTC) if ts.tzinfo else ts.replace(tzinfo=UTC)
    text = str(ts).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _format_iso_utc(dt: datetime) -> str:
    """Formats a UTC datetime as canonical RFC 3339 string with trailing 'Z'."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_data_access_disclosure(
    raw_entries_seen: int,
    logging_failed: bool,
    monitoring_total_requests: int,
) -> tuple[str, str]:
    """Returns ``(data_access_logs_status, data_access_disclosure)`` for audit/monitoring results."""
    if raw_entries_seen > 0:
        return "entries_found", ""
    if logging_failed:
        return (
            "query_failed",
            "Cloud Audit Logs could not be queried (check roles/logging.viewer); "
            "Cloud Monitoring serviceruntime metrics are used as the primary API signal.",
        )
    if monitoring_total_requests > 0:
        return (
            "no_entries_may_be_disabled",
            f"Cloud Monitoring serviceruntime recorded {monitoring_total_requests} API requests "
            "in this window, but Cloud Audit Logs returned zero entries — Data Access audit logs "
            "are likely disabled on the target project(s). Using Cloud Monitoring serviceruntime "
            "as the primary API signal; enable Data Access logs for caller-level attribution.",
        )
    return (
        "no_entries_may_be_disabled",
        "No Cloud Audit Log entries were found in this window. Note that Data Access audit logs "
        "are disabled by default on GCP projects unless explicitly enabled, so zero entries does "
        "not necessarily mean zero API traffic; Cloud Monitoring serviceruntime metrics are used "
        "as the primary API signal.",
    )


def _fold_monitoring_errors(
    monitoring_api_metrics: list[dict[str, Any]],
    error_count: int,
    anomaly_details: list[str],
) -> tuple[int, list[str]]:
    """Folds Cloud Monitoring 5xx response-code spikes into error_count and anomaly_details."""
    for metric in monitoring_api_metrics:
        if str(metric.get("response_code_class", "")).startswith("5"):
            cnt = int(metric.get("request_count", 0))
            if cnt > 0:
                error_count += cnt
                msg = (
                    f"5xx error spike in {metric['service']} ({metric['method']}) "
                    f"on {metric['project_id']}: {cnt} failed requests (Cloud Monitoring)"
                )
                if msg not in anomaly_details:
                    anomaly_details.append(msg)
    return error_count, anomaly_details


def query_service_monitoring_window(
    service_ids: list[str],
    project_ids: list[str],
    start_time: str | datetime,
    end_time: str | datetime,
) -> list[dict[str, Any]]:
    """Queries Cloud Monitoring ``serviceruntime.googleapis.com/api/request_count`` for a UTC window.

    Aggregates request counts by ``(project_id, service, method, response_code_class, credential_id)``.
    """
    unique_services = _sanitise_service_ids(service_ids)
    unique_projects = list(dict.fromkeys(p for p in project_ids if p))
    if not unique_services or not unique_projects:
        return []

    start_dt = _parse_iso_utc(start_time)
    end_dt = _parse_iso_utc(end_time)
    service_set = set(unique_services)
    metrics: list[dict[str, Any]] = []

    try:
        from google.cloud import monitoring_v3

        mon_creds, _ = google.auth.default()
        m_client = monitoring_v3.MetricServiceClient(credentials=mon_creds)
        interval = monitoring_v3.TimeInterval(
            {
                "start_time": {"seconds": int(start_dt.timestamp())},
                "end_time": {"seconds": int(end_dt.timestamp())},
            }
        )
        svc_or_filter = " OR ".join(f'resource.labels.service = "{sid}"' for sid in unique_services)
        mon_filter = (
            f'metric.type = "serviceruntime.googleapis.com/api/request_count" AND ({svc_or_filter})'
        )

        def query_project(proj: str) -> list[dict[str, Any]]:
            items: list[dict[str, Any]] = []
            try:
                results = m_client.list_time_series(
                    request={
                        "name": f"projects/{proj}",
                        "filter": mon_filter,
                        "interval": interval,
                        "view": monitoring_v3.ListTimeSeriesRequest.TimeSeriesView.FULL,
                    }
                )
                agg: dict[tuple[str, str, str, str, str], int] = {}
                for ts in results:
                    svc = ts.resource.labels.get(
                        "service", ts.metric.labels.get("service", "unknown")
                    )
                    if service_set and svc not in service_set:
                        continue
                    method = ts.metric.labels.get("method", "unknown")
                    resp_class = ts.metric.labels.get("response_code_class", "unknown")
                    resp_code = str(ts.metric.labels.get("response_code", "") or "")
                    credential_id = (
                        ts.resource.labels.get("credential_id")
                        or ts.metric.labels.get("credential_id")
                        or ""
                    )
                    cnt = sum(p.value.int64_value for p in ts.points)
                    if cnt > 0:
                        k = (svc, method, resp_class, resp_code, credential_id)
                        agg[k] = agg.get(k, 0) + cnt
                for (svc, method, resp_class, resp_code, credential_id), cnt in agg.items():
                    entry: dict[str, Any] = {
                        "project_id": proj,
                        "service": svc,
                        "method": method,
                        "response_code_class": resp_class,
                        "request_count": cnt,
                    }
                    if resp_code:
                        entry["response_code"] = resp_code
                    if credential_id:
                        entry["credential_id"] = credential_id
                    items.append(entry)
            except Exception as pe:
                logger.debug(f"Could not query serviceruntime metrics for project {proj}: {pe}")
            return items

        with ThreadPoolExecutor(max_workers=min(len(unique_projects), 5)) as executor:
            for items in executor.map(query_project, unique_projects):
                metrics.extend(items)
    except Exception as me:
        logger.debug(f"Could not query Cloud Monitoring serviceruntime metrics: {me}")

    metrics.sort(key=lambda m: int(m.get("request_count", 0)), reverse=True)
    return metrics


def query_service_audit_logs_window(
    service_ids: list[str],
    project_ids: list[str],
    start_time: str | datetime,
    end_time: str | datetime,
    max_results_per_project: int = 100,
) -> dict[str, Any]:
    """Queries Cloud Audit Logs per project for an exact UTC ``[start_time, end_time]`` window."""
    unique_services = _sanitise_service_ids(service_ids)
    unique_projects = list(dict.fromkeys(p for p in project_ids if p))

    start_iso = _format_iso_utc(_parse_iso_utc(start_time))
    end_iso = _format_iso_utc(_parse_iso_utc(end_time))
    service_filter_parts = [f'protoPayload.serviceName="{sid}"' for sid in unique_services]
    log_filter = (
        f"({' OR '.join(service_filter_parts)}) "
        f'AND timestamp >= "{start_iso}" AND timestamp <= "{end_iso}"'
        if service_filter_parts
        else f'timestamp >= "{start_iso}" AND timestamp <= "{end_iso}"'
    )

    findings: list[dict[str, Any]] = []
    summary: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    error_count = 0
    anomaly_details: list[str] = []
    raw_entries_seen = 0
    logging_failed = False
    failed_projects: list[str] = []

    if not unique_projects or not unique_services:
        return {
            "log_filter": log_filter,
            "findings": findings,
            "error_count": 0,
            "anomaly_details": [],
            "raw_entries_seen": 0,
            "logging_failed": False,
            "failed_projects": failed_projects,
        }

    try:
        from google.cloud import logging as cloud_logging

        credentials, project_id = google.auth.default(
            scopes=["https://www.googleapis.com/auth/logging.read"]
        )
        target_proj = settings.google_cloud_billing_project or project_id
        client = cloud_logging.Client(credentials=credentials, project=target_proj)

        def fetch_project_entries(proj: str) -> tuple[str, list[Any], bool]:
            try:
                entries = list(
                    client.list_entries(
                        resource_names=[f"projects/{proj}"],
                        filter_=log_filter,
                        max_results=max_results_per_project,
                    )
                )
                return proj, entries, False
            except Exception as pe:
                logger.warning("Could not query audit logs for project %s: %s", proj, pe)
                return proj, [], True

        with ThreadPoolExecutor(max_workers=min(len(unique_projects), 5)) as executor:
            for proj, entries, failed in executor.map(fetch_project_entries, unique_projects):
                if failed:
                    failed_projects.append(proj)
                for entry in entries:
                    raw_entries_seen += 1
                    try:
                        if hasattr(entry, "payload") and isinstance(entry.payload, dict):
                            proto = entry.payload
                            severity = str(getattr(entry, "severity", "DEFAULT")).upper()
                        elif hasattr(entry, "to_api_repr"):
                            repr_data = entry.to_api_repr()
                            if isinstance(repr_data, dict):
                                proto = repr_data.get("protoPayload", {})
                                severity = str(repr_data.get("severity", "DEFAULT")).upper()
                            else:
                                proto = {}
                                severity = "DEFAULT"
                        else:
                            proto = {}
                            severity = "DEFAULT"

                        svc = proto.get("serviceName", "unknown.googleapis.com")
                        method = proto.get("methodName", "unknownMethod")
                        auth = proto.get("authenticationInfo", {}) or {}
                        principal = auth.get("principalEmail", "unknown-caller")
                        status = proto.get("status", {}) or {}
                        status_code = status.get("code", 0)
                        status_msg = status.get("message", "")

                        is_error = status_code > 0 or severity in ("ERROR", "CRITICAL")
                        if is_error:
                            error_count += 1
                            msg = (
                                f"Operational Error in {svc} ({method}) on {proj}: "
                                f"{status_msg or 'Code ' + str(status_code)}"
                            )
                            if msg not in anomaly_details:
                                anomaly_details.append(msg)

                        key = (proj, svc, method, principal)
                        if key not in summary:
                            summary[key] = {
                                "project_id": proj,
                                "service": svc,
                                "method": method,
                                "principal": principal,
                                "call_count": 0,
                                "error_count": 0,
                            }
                        summary[key]["call_count"] += 1
                        if is_error:
                            summary[key]["error_count"] += 1
                    except Exception:
                        pass

        if failed_projects and len(failed_projects) == len(unique_projects):
            logging_failed = True

        findings.extend(summary.values())
    except Exception as e:
        logging_failed = True
        logger.warning(
            f"Could not execute Cloud Logging query directly ({e}). Returning diagnostic summary."
        )

    return {
        "log_filter": log_filter,
        "findings": findings,
        "error_count": error_count,
        "anomaly_details": anomaly_details,
        "raw_entries_seen": raw_entries_seen,
        "logging_failed": logging_failed,
        "failed_projects": failed_projects,
    }
