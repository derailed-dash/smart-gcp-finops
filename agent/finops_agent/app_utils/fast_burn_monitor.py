"""Lightweight hourly fast-burn anomaly monitor and webhook digest formatter.

What:
    Probes Cloud Monitoring ``serviceruntime`` request/error burn rates (current window vs
    trailing baseline) and BigQuery ``INFORMATION_SCHEMA.JOBS_BY_PROJECT`` hourly spend,
    builds structured Markdown + Slack webhook digests with deep links back into FinSavant,
    and supports safe ``dry_run`` or HTTPS webhook delivery.

Why:
    Standard GCP Billing Export has a 3-12+ hour lag. Monitoring API/error velocity and
    BigQuery hourly scan costs catches runaway loops before the invoice lands.
"""

import json
import logging
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from finops_agent.app_utils.serverless_forensics import get_top_bigquery_cost_jobs
from finops_agent.app_utils.telemetry_probes import (
    _format_iso_utc,
    query_service_monitoring_window,
)

logger = logging.getLogger(__name__)

_MONITORED_SERVICES = [
    "generativelanguage.googleapis.com",
    "aiplatform.googleapis.com",
    "run.googleapis.com",
    "bigquery.googleapis.com",
]


def _build_deep_link(finsavant_url: str, prompt: str) -> str:
    encoded = urllib.parse.urlencode({"prompt": prompt})
    base = finsavant_url.strip().rstrip("/") if finsavant_url else ""
    return f"{base}/?{encoded}" if base else f"/?{encoded}"


def evaluate_fast_burn(
    project_ids: list[str],
    lookback_hours: int = 1,
    baseline_hours: int = 24,
    bq_usd_threshold: float = 5.0,
    api_req_multiplier: float = 3.0,
    min_api_reqs: int = 500,
    error_rate_threshold_pct: float = 15.0,
    location: str | None = None,
    finsavant_url: str = "",
) -> dict[str, Any]:
    """Evaluates recent API volume, 429/5xx error rate, and BigQuery hourly burn spikes."""
    clean_projects = [
        p.strip() for p in dict.fromkeys(project_ids) if isinstance(p, str) and p.strip()
    ]
    lb_hours = max(int(lookback_hours or 1), 1)
    bl_hours = max(int(baseline_hours or 24), lb_hours + 1)
    bl_span_hours = bl_hours - lb_hours

    now = datetime.now(UTC)
    curr_start = _format_iso_utc(now - timedelta(hours=lb_hours))
    curr_end = _format_iso_utc(now)
    base_start = _format_iso_utc(now - timedelta(hours=bl_hours))
    base_end = curr_start

    alerts: list[dict[str, Any]] = []
    if not clean_projects:
        return {
            "checked_at": curr_end,
            "lookback_hours": lb_hours,
            "baseline_hours": bl_hours,
            "target_projects": [],
            "alerts": alerts,
            "bigquery_summary": {},
        }

    curr_metrics = query_service_monitoring_window(
        service_ids=_MONITORED_SERVICES,
        project_ids=clean_projects,
        start_time=curr_start,
        end_time=curr_end,
    )
    base_metrics = query_service_monitoring_window(
        service_ids=_MONITORED_SERVICES,
        project_ids=clean_projects,
        start_time=base_start,
        end_time=base_end,
    )

    curr_agg: dict[tuple[str, str], dict[str, int]] = {}
    for m in curr_metrics:
        proj = str(m.get("project_id") or "")
        svc = str(m.get("service") or "")
        cnt = int(m.get("request_count", 0) or 0)
        if cnt <= 0:
            continue
        bucket = curr_agg.setdefault((proj, svc), {"total": 0, "retryable_err": 0})
        bucket["total"] += cnt
        resp_code = str(m.get("response_code") or "")
        resp_class = str(m.get("response_code_class") or "")
        if resp_code == "429" or resp_class.startswith("5") or resp_code.startswith("5"):
            bucket["retryable_err"] += cnt

    base_agg: dict[tuple[str, str], int] = {}
    for m in base_metrics:
        key = (str(m.get("project_id") or ""), str(m.get("service") or ""))
        base_agg[key] = base_agg.get(key, 0) + int(m.get("request_count", 0) or 0)

    for (proj, svc), stats in curr_agg.items():
        total = stats["total"]
        retryable_err = stats["retryable_err"]
        baseline_per_window = (base_agg.get((proj, svc), 0) / float(bl_span_hours)) * lb_hours
        volume_threshold = max(float(min_api_reqs), baseline_per_window * api_req_multiplier)
        if total >= volume_threshold:
            prompt = (
                f"Investigate the {svc} API request spike in project {proj} over the last "
                f"{lb_hours} hour(s) ({total} requests vs {baseline_per_window:.0f} baseline)."
            )
            alerts.append(
                {
                    "alert_type": "api_volume_spike",
                    "severity": "HIGH" if total >= volume_threshold * 2 else "MEDIUM",
                    "project_id": proj,
                    "service": svc,
                    "summary": (
                        f"{svc} on {proj}: {total} reqs in {lb_hours}h "
                        f"(baseline {baseline_per_window:.0f}/{lb_hours}h, threshold {volume_threshold:.0f})"
                    ),
                    "deep_link": _build_deep_link(finsavant_url, prompt),
                }
            )

        err_rate = (retryable_err / float(total)) * 100.0 if total > 0 else 0.0
        if total >= 20 and err_rate >= error_rate_threshold_pct:
            prompt = (
                f"Investigate {retryable_err} 429/5xx errors ({err_rate:.1f}% error rate) "
                f"on {svc} in project {proj} over the last {lb_hours} hour(s)."
            )
            alerts.append(
                {
                    "alert_type": "error_rate_spike",
                    "severity": "HIGH",
                    "project_id": proj,
                    "service": svc,
                    "summary": (
                        f"{svc} on {proj}: {err_rate:.1f}% retryable 429/5xx rate "
                        f"({retryable_err}/{total} reqs in {lb_hours}h)"
                    ),
                    "deep_link": _build_deep_link(finsavant_url, prompt),
                }
            )

    bq_ctx = SimpleNamespace(
        state={"allowed_projects": list(clean_projects)},
        session=SimpleNamespace(id=f"fast-burn-{curr_end}"),
    )
    bq_res = get_top_bigquery_cost_jobs(
        hours=lb_hours,
        project_ids=clean_projects,
        location=location,
        limit=25,
        tool_context=bq_ctx,
    )
    bq_errors = list(bq_res.get("project_errors") or [])
    if bq_errors:
        logger.warning(
            "Fast-burn BigQuery check encountered %d project error(s): %s",
            len(bq_errors),
            "; ".join(bq_errors),
        )
    bq_est = float(bq_res.get("total_estimated_cost_usd", 0.0) or 0.0)
    if bq_est >= bq_usd_threshold:
        top_job = (bq_res.get("jobs") or [{}])[0]
        top_proj = str(top_job.get("project_id") or clean_projects[0])
        prompt = (
            f"List and analyse the top BigQuery jobs in the last {lb_hours} hour(s) "
            f"(estimated ${bq_est:.2f} USD burn)."
        )
        alerts.append(
            {
                "alert_type": "bigquery_hourly_burn",
                "severity": "HIGH" if bq_est >= bq_usd_threshold * 2 else "MEDIUM",
                "project_id": top_proj,
                "service": "bigquery.googleapis.com",
                "summary": (
                    f"BigQuery estimated ${bq_est:.2f} USD ({float(bq_res.get('total_tb_billed') or 0.0):.2f} TiB) "
                    f"in {lb_hours}h (threshold ${bq_usd_threshold:.2f} USD)"
                ),
                "deep_link": _build_deep_link(finsavant_url, prompt),
            }
        )

    return {
        "checked_at": curr_end,
        "lookback_hours": lb_hours,
        "baseline_hours": bl_hours,
        "target_projects": clean_projects,
        "alerts": alerts,
        "bigquery_summary": {
            "total_estimated_cost_usd": bq_est,
            "total_tb_billed": float(bq_res.get("total_tb_billed", 0.0) or 0.0),
            "top_jobs": list(bq_res.get("jobs") or [])[:3],
            "project_errors": bq_errors,
        },
    }


def format_fast_burn_digest(report: dict[str, Any]) -> dict[str, Any]:
    """Formats a fast-burn evaluation report as Markdown and a Slack Block Kit payload."""
    alerts = report.get("alerts") or []
    bq_errors = list((report.get("bigquery_summary") or {}).get("project_errors") or [])
    checked_at = str(report.get("checked_at") or "")
    header = f"FinSavant Fast-Burn Alert Digest ({checked_at})"

    def _append_error_footer(md_lines: list[str], slack_blocks: list[dict[str, Any]]) -> None:
        if not bq_errors:
            return
        md_lines.extend(["", "**Audit / Permission Warnings:**"])
        slack_warn_lines = ["*Audit / Permission Warnings:*"]
        for err in bq_errors:
            err_text = str(err)
            md_lines.append(f"- {err_text}")
            slack_err = err_text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            slack_warn_lines.append(f"• {slack_err}")
        slack_blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "\n".join(slack_warn_lines)},
            }
        )

    if not alerts:
        summary_line = f"No fast-burn anomalies detected across {len(report.get('target_projects') or [])} project(s)."
        md_lines = [
            f"### {header}",
            "",
            summary_line,
        ]
        blocks: list[dict[str, Any]] = [
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"*{header}*\n{summary_line}"},
            }
        ]
        _append_error_footer(md_lines, blocks)
        return {
            "markdown": "\n".join(md_lines),
            "slack_payload": {
                "text": (
                    f"{header}: No fast-burn anomalies detected"
                    + (f" ({len(bq_errors)} warning(s))." if bq_errors else ".")
                ),
                "blocks": blocks,
            },
        }

    lines = [f"### {header}", "", f"**{len(alerts)} anomaly signal(s) detected:**", ""]
    blocks = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*{header}*\n*{len(alerts)} anomaly signal(s) detected:*",
            },
        }
    ]
    for alert in alerts:
        a_type = str(alert.get("alert_type") or "anomaly")
        sev = str(alert.get("severity") or "MEDIUM")
        summary = str(alert.get("summary") or "")
        slack_summary = summary.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        link = str(alert.get("deep_link") or "")
        lines.append(f"- **[{sev}] `{a_type}`** — {summary} ([Investigate in FinSavant]({link}))")
        slack_text = f"*[{sev}] `{a_type}`* — {slack_summary}"
        if link.startswith(("http://", "https://")):
            slack_text += f"\n<{link}|Investigate in FinSavant>"
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": slack_text,
                },
            }
        )

    _append_error_footer(lines, blocks)
    return {
        "markdown": "\n".join(lines),
        "slack_payload": {
            "text": f"{header}: {len(alerts)} anomaly signal(s) detected.",
            "blocks": blocks,
        },
    }


def dispatch_webhook_alert(
    digest: dict[str, Any],
    webhook_url: str,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Delivers a formatted Slack/webhook digest over HTTPS (dry-run by default)."""
    if dry_run:
        return {"sent": False, "dry_run": True}

    parsed = urllib.parse.urlparse((webhook_url or "").strip())
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("Webhook URL must be a valid https:// endpoint.")

    body = json.dumps(digest.get("slack_payload") or {"text": digest.get("markdown", "")}).encode(
        "utf-8"
    )
    req = urllib.request.Request(
        webhook_url.strip(),
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        status_code = int(getattr(resp, "status", 200))
    return {"sent": 200 <= status_code < 300, "dry_run": False, "status_code": status_code}
