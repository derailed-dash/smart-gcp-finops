"""Blast-radius cost guardrail audits across budgets, Cloud Run, BigQuery, and API keys.

What:
    Provides ``audit_cost_guardrails`` to audit top active GCP projects for missing or weak
    cost-containment controls:
    1. Cloud Billing Budgets (``billingbudgets`` v1): missing coverage for target projects,
       missing Pub/Sub notification hook, or ``>= 100%``-only threshold rules.
    2. Cloud Run ceilings & timeouts (``run`` v2): reuses
       ``serverless_forensics._audit_cloud_run_configs_project`` to flag unbounded/high
       ``maxInstanceCount``, timeouts ``> 300s``, and non-prod ``minInstanceCount > 0`` or
       always-allocated CPU (``cpuIdle=False``).
    3. BigQuery daily query quotas & large-scan hygiene (``serviceusage`` v1beta1 + bounded
       7-day ``INFORMATION_SCHEMA.JOBS_BY_PROJECT`` excluding ``SCRIPT`` parent jobs).
    4. Unrestricted Google/Gemini API keys (``apikeys`` v2): missing ``apiTargets`` or missing
       client restrictions. **Never** reads, logs, or returns ``keyString``.

Why:
    Fast cost spikes on APIs, Gemini, and serverless are easiest to cap *before* they happen
    by auditing blast-radius guardrails proactively.

How:
    Strictly acyclic: imports only ``billing_common``, ``serverless_forensics``, and ``tools``.
    Builds isolated ``googleapiclient.discovery`` clients per worker thread under
    ``_DISCOVERY_BUILD_LOCK`` so ``httplib2.Http()`` is never shared across threads.
"""

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import google.auth
from google.adk.tools import ToolContext

from finops_agent.app_utils.billing_common import numeric_or_default
from finops_agent.app_utils.serverless_forensics import (
    _audit_cloud_run_configs_project,
    _resolve_bq_region,
    build_google_api_client,
)
from finops_agent.app_utils.tools import (
    _get_recent_top_spend_projects,
    _resolve_allowed_projects,
    execute_cached_bigquery_sql,
)
from finops_agent.config import settings

logger = logging.getLogger(__name__)

_PROJECT_ID_RE = re.compile(r"^[a-z0-9\-]+$")
_TIMEOUT_SEC_RE = re.compile(r"^(\d+(?:\.\d+)?)s$")
_MAX_PAGES = 20
_SEV_RANK = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
_BQ_MEDIUM_JOB_BYTES = 100 * (1024**3)  # 100 GiB
_BQ_HIGH_JOB_BYTES = 500 * (1024**3)  # 500 GiB
_CLIENT_RESTRICTION_KEYS = (
    "browserKeyRestrictions",
    "serverKeyRestrictions",
    "androidKeyRestrictions",
    "iosKeyRestrictions",
)
_build_api = build_google_api_client


def _parse_timeout_seconds(timeout_str: str) -> float | None:
    """Parses Cloud Run timeout strings like ``'300s'`` into seconds."""
    if not timeout_str:
        return None
    m = _TIMEOUT_SEC_RE.fullmatch(timeout_str.strip())
    return float(m.group(1)) if m else None


def _make_finding(
    severity: str,
    category: str,
    project_id: str,
    resource: str,
    issue: str,
    remediation: str,
) -> dict[str, str]:
    return {
        "severity": severity,
        "category": category,
        "project_id": project_id,
        "resource": resource,
        "issue": issue,
        "remediation": remediation,
    }


def _check_billing_budgets(
    creds: Any,
    target_projects: list[str],
    billing_account: str,
) -> tuple[list[dict[str, str]], int, list[str]]:
    """Audits Cloud Billing Budgets coverage and Pub/Sub notification rules."""
    findings: list[dict[str, str]] = []
    notes: list[str] = []
    budgets: list[dict[str, Any]] = []

    if not billing_account:
        notes.append("GOOGLE_CLOUD_BILLING_ACCOUNT not configured; skipped Cloud Billing Budgets.")
        return findings, 0, notes

    try:
        budgets_api = _build_api("billingbudgets", "v1", creds)
        parent = f"billingAccounts/{billing_account.removeprefix('billingAccounts/')}"
        budgets_res = budgets_api.billingAccounts().budgets()
        req = budgets_res.list(parent=parent)
        pages = 0
        resp: dict[str, Any] = {}
        while req is not None and pages < _MAX_PAGES:
            resp = req.execute() or {}
            pages += 1
            budgets.extend(resp.get("budgets", []) or [])
            if not resp.get("nextPageToken"):
                break
            req = budgets_res.list_next(previous_request=req, previous_response=resp)
        if pages >= _MAX_PAGES and resp.get("nextPageToken"):
            notes.append(f"Billing Budgets list truncated at {_MAX_PAGES} pages.")
    except Exception as exc:
        logger.warning("Billing Budgets audit failed: %s", exc)
        notes.append(
            f"Billing Budgets unavailable (check roles/billing.viewer and billingbudgets API): {exc}"
        )
        return findings, 0, notes

    # Resolve project numbers so project-scoped budgets match project IDs reliably.
    proj_num_map: dict[str, str] = {}
    try:
        crm_api = _build_api("cloudresourcemanager", "v1", creds)
        for proj in target_projects:
            try:
                p_info = crm_api.projects().get(projectId=proj).execute() or {}
                p_num = str(p_info.get("projectNumber") or "").strip()
                if p_num:
                    proj_num_map[proj] = p_num
            except Exception as p_exc:
                notes.append(f"{proj}: could not resolve projectNumber ({p_exc})")
    except Exception as crm_exc:
        notes.append(f"Cloud Resource Manager unavailable for project-number resolution: {crm_exc}")

    account_wide_budget = False
    covered_numbers: set[str] = set()
    for budget in budgets:
        b_name = str(budget.get("displayName") or budget.get("name") or "unnamed-budget")
        b_filter = budget.get("budgetFilter", {}) or {}
        scoped_projects = b_filter.get("projects") or []
        if (
            not scoped_projects
            and not b_filter.get("services")
            and not b_filter.get("resourceAncestors")
            and not b_filter.get("labels")
            and not b_filter.get("subaccounts")
        ):
            account_wide_budget = True
        elif (
            not b_filter.get("services")
            and not b_filter.get("resourceAncestors")
            and not b_filter.get("labels")
            and not b_filter.get("subaccounts")
        ):
            # Only treat whole-project budgets (not service/label/subaccount/folder-scoped caps)
            # as covering all services in the project.
            for sp in scoped_projects:
                num = str(sp).split("/")[-1].strip()
                if num:
                    covered_numbers.add(num)

        notif = budget.get("notificationsRule", {}) or {}
        # Cloud Billing Budget API v1 forbids notificationsRule.pubsubTopic when spendCap is set.
        if not budget.get("spendCap") and not notif.get("pubsubTopic"):
            findings.append(
                _make_finding(
                    "MEDIUM",
                    "billing_budget",
                    "billing-account",
                    b_name,
                    "Budget has no Pub/Sub notification hook for automated killswitch/alerting.",
                    "Attach a Pub/Sub topic to notificationsRule.pubsubTopic for automated response.",
                )
            )

        rules = budget.get("thresholdRules") or []
        percents = [
            float(r["thresholdPercent"])
            for r in rules
            if isinstance(r, dict)
            and isinstance(r.get("thresholdPercent"), (int, float))
            and not isinstance(r.get("thresholdPercent"), bool)
        ]
        if not percents or min(percents) >= 1.0:
            findings.append(
                _make_finding(
                    "MEDIUM",
                    "billing_budget",
                    "billing-account",
                    b_name,
                    "Budget lacks early-warning threshold rules below 100%.",
                    "Add threshold rules at 50%, 80%, and 90% in addition to 100%.",
                )
            )

    if not account_wide_budget:
        for proj in target_projects:
            p_num = proj_num_map.get(proj)
            if p_num and p_num in covered_numbers:
                continue
            if not p_num and budgets:
                # Project number lookup failed; avoid emitting a false-positive HIGH finding
                # (audit_notes already explains coverage could not be verified).
                continue
            findings.append(
                _make_finding(
                    "HIGH",
                    "billing_budget",
                    proj,
                    f"projects/{proj}",
                    "No project-scoped or account-wide Cloud Billing Budget covers this project.",
                    f"Create a Cloud Billing Budget covering {proj} with Pub/Sub alerts at 50%/80%/100%.",
                )
            )

    return findings, len(budgets), notes


def _audit_cloud_run_guardrails_project(
    creds: Any,
    proj: str,
) -> tuple[list[dict[str, str]], list[str]]:
    """Checks Cloud Run scaling ceilings, timeouts, and non-prod warm/always-on CPU."""
    findings: list[dict[str, str]] = []
    notes: list[str] = []
    try:
        run_api = _build_api("run", "v2", creds)
        configs, _, cfg_notes = _audit_cloud_run_configs_project(run_api, proj, None)
        notes.extend(cfg_notes)
    except Exception as exc:
        logger.warning("Cloud Run guardrail audit failed for %s: %s", proj, exc)
        notes.append(f"{proj}: Cloud Run Admin v2 check unavailable ({exc})")
        return findings, notes

    for cfg in configs:
        svc = str(cfg.get("service_name") or "unknown")
        loc = str(cfg.get("location") or "")
        res_label = f"{svc} ({loc})" if loc else svc
        max_inst = cfg.get("max_instances")
        min_inst = int(cfg.get("min_instances", 0) or 0)
        is_non_prod = bool(cfg.get("is_non_prod", False))
        always_cpu = bool(cfg.get("always_allocated_cpu", False))
        timeout_sec = _parse_timeout_seconds(str(cfg.get("timeout") or ""))

        if max_inst is None or int(max_inst) == 0:
            findings.append(
                _make_finding(
                    "HIGH",
                    "cloud_run",
                    proj,
                    res_label,
                    "Cloud Run service has no explicit maxInstanceCount ceiling.",
                    "Set --max-instances to bound runaway traffic and cost blast radius.",
                )
            )
        elif (is_non_prod and int(max_inst) > 20) or (not is_non_prod and int(max_inst) > 100):
            cap = 20 if is_non_prod else 100
            findings.append(
                _make_finding(
                    "MEDIUM",
                    "cloud_run",
                    proj,
                    res_label,
                    f"Cloud Run maxInstanceCount={max_inst} exceeds recommended cap ({cap}).",
                    f"Review autoscaling demand and tighten maxInstanceCount closer to {cap}.",
                )
            )

        if timeout_sec is not None and timeout_sec > 300.0:
            findings.append(
                _make_finding(
                    "MEDIUM",
                    "cloud_run",
                    proj,
                    res_label,
                    f"Cloud Run request timeout ({int(timeout_sec)}s) exceeds 300s.",
                    "Reduce request timeout to limit stalled billable instance time.",
                )
            )

        if is_non_prod and (min_inst > 0 or always_cpu):
            reasons: list[str] = []
            if min_inst > 0:
                reasons.append(f"minInstanceCount={min_inst}")
            if always_cpu:
                reasons.append("cpuIdle=False (always-allocated CPU)")
            findings.append(
                _make_finding(
                    "MEDIUM",
                    "cloud_run",
                    proj,
                    res_label,
                    f"Non-prod Cloud Run service keeps idle capacity billed ({', '.join(reasons)}).",
                    "Set minInstanceCount=0 and cpuIdle=True (request-based billing) in non-prod.",
                )
            )

    return findings, notes


def _audit_bigquery_guardrails_project(
    creds: Any,
    proj: str,
    bq_region: str,
    thread_ctx: Any,
) -> tuple[list[dict[str, str]], list[str]]:
    """Checks BigQuery daily query quota overrides and large single-job byte scans."""
    findings: list[dict[str, str]] = []
    notes: list[str] = []

    try:
        su_api = _build_api("serviceusage", "v1beta1", creds)
        metrics_res = su_api.services().consumerQuotaMetrics()
        req = metrics_res.list(parent=f"projects/{proj}/services/bigquery.googleapis.com")
        metrics: list[dict[str, Any]] = []
        pages = 0
        resp: dict[str, Any] = {}
        while req is not None and pages < _MAX_PAGES:
            resp = req.execute() or {}
            pages += 1
            metrics.extend(resp.get("metrics", []) or [])
            if not resp.get("nextPageToken"):
                break
            req = metrics_res.list_next(previous_request=req, previous_response=resp)
        if pages >= _MAX_PAGES and resp.get("nextPageToken"):
            notes.append(
                f"{proj}: Service Usage quota metrics list truncated at {_MAX_PAGES} pages."
            )
        has_custom_daily_cap = False
        daily_metric_found = False
        for metric in metrics:
            metric_id = str(metric.get("metric") or "")
            display_name = str(metric.get("displayName") or "")
            limits = metric.get("consumerQuotaLimits", []) or []
            limit_names = " ".join(
                str(lim.get("name") or "") for lim in limits if isinstance(lim, dict)
            )
            is_daily_query_metric = (
                metric_id == "bigquery.googleapis.com/quota/query/usage"
                or "query usage per day" in display_name.lower()
                or "QueryUsagePerDay" in display_name
                or "QueryUsagePerUserPerDay" in display_name
                or "QueryUsagePerDay" in metric_id
                or "QueryUsagePerUserPerDay" in metric_id
                or "QueryUsagePerDay" in limit_names
                or "QueryUsagePerUserPerDay" in limit_names
            )
            if not is_daily_query_metric:
                continue
            daily_metric_found = True
            for limit_obj in limits:
                for bucket in limit_obj.get("quotaBuckets", []) or []:
                    override = bucket.get("consumerOverride")
                    if override is None:
                        continue
                    override_val = (
                        override.get("overrideValue") if isinstance(override, dict) else override
                    )
                    if override_val is not None and str(override_val).strip() not in ("", "-1"):
                        has_custom_daily_cap = True
                        break
        if daily_metric_found and not has_custom_daily_cap:
            findings.append(
                _make_finding(
                    "MEDIUM",
                    "bigquery_quota",
                    proj,
                    "bigquery.googleapis.com/QueryUsagePerDay",
                    "No custom BigQuery daily query quota override is configured.",
                    "Configure a QueryUsagePerDay / QueryUsagePerUserPerDay quota cap via Service Usage.",
                )
            )
    except Exception as exc:
        logger.warning("Service Usage BQ quota check failed for %s: %s", proj, exc)
        notes.append(
            f"{proj}: BigQuery quota check unavailable (check roles/serviceusage.serviceUsageViewer): {exc}"
        )

    sql = f"""
SELECT
  project_id,
  job_id,
  user_email,
  total_bytes_billed,
  creation_time
FROM `{proj}`.`{bq_region}`.INFORMATION_SCHEMA.JOBS_BY_PROJECT
WHERE creation_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 168 HOUR)
  AND state = 'DONE'
  AND total_bytes_billed >= {_BQ_MEDIUM_JOB_BYTES}
  AND (statement_type IS NULL OR statement_type != 'SCRIPT')
ORDER BY total_bytes_billed DESC
LIMIT 5;
"""
    try:
        rows = execute_cached_bigquery_sql(sql=sql, tool_context=thread_ctx)
        for row in rows:
            bytes_billed = int(numeric_or_default(row.get("total_bytes_billed"), 0.0))
            gib = bytes_billed / float(1024**3)
            sev = "HIGH" if bytes_billed >= _BQ_HIGH_JOB_BYTES else "MEDIUM"
            job_id = str(row.get("job_id") or "unknown-job")
            user_email = str(row.get("user_email") or "unknown")
            findings.append(
                _make_finding(
                    sev,
                    "bigquery_quota",
                    proj,
                    job_id,
                    f"Single BigQuery job billed {gib:.1f} GiB (caller: {user_email}).",
                    "Enforce maximum_bytes_billed on query clients and partition/cluster target tables.",
                )
            )
    except Exception as exc:
        logger.warning("BigQuery large-job scan check failed for %s: %s", proj, exc)
        notes.append(f"{proj}: INFORMATION_SCHEMA large-job check unavailable ({exc})")

    return findings, notes


def _audit_api_keys_project(
    creds: Any,
    proj: str,
) -> tuple[list[dict[str, str]], list[str]]:
    """Audits Google/Gemini API keys for missing API or client restrictions.

    Never reads, logs, or returns ``keyString``.
    """
    findings: list[dict[str, str]] = []
    notes: list[str] = []
    try:
        ak_api = _build_api("apikeys", "v2", creds)
        keys_res = ak_api.projects().locations().keys()
        req = keys_res.list(parent=f"projects/{proj}/locations/global")
        keys: list[dict[str, Any]] = []
        pages = 0
        resp: dict[str, Any] = {}
        while req is not None and pages < _MAX_PAGES:
            resp = req.execute() or {}
            pages += 1
            keys.extend(resp.get("keys", []) or [])
            if not resp.get("nextPageToken"):
                break
            req = keys_res.list_next(previous_request=req, previous_response=resp)
        if pages >= _MAX_PAGES and resp.get("nextPageToken"):
            notes.append(f"{proj}: API Keys list truncated at {_MAX_PAGES} pages.")
    except Exception as exc:
        logger.warning("API Keys audit failed for %s: %s", proj, exc)
        notes.append(
            f"{proj}: API Keys audit unavailable (check roles/serviceusage.apiKeysViewer "
            f"and apikeys.googleapis.com): {exc}"
        )
        return findings, notes

    for key_meta in keys:
        # Explicitly whitelist non-secret metadata only; never touch keyString.
        uid = str(key_meta.get("uid") or "")
        display_name = str(key_meta.get("displayName") or uid or "unnamed-key")
        restrictions = key_meta.get("restrictions", {}) or {}
        api_targets = restrictions.get("apiTargets") or []
        has_client_restriction = any(bool(restrictions.get(k)) for k in _CLIENT_RESTRICTION_KEYS)

        if not api_targets:
            findings.append(
                _make_finding(
                    "HIGH",
                    "api_key",
                    proj,
                    f"{display_name} ({uid})" if uid else display_name,
                    "API key has no apiTargets restriction (can invoke any enabled billable API).",
                    "Restrict the key to explicit required services (e.g. generativelanguage.googleapis.com).",
                )
            )
        if not has_client_restriction:
            findings.append(
                _make_finding(
                    "MEDIUM",
                    "api_key",
                    proj,
                    f"{display_name} ({uid})" if uid else display_name,
                    "API key has no client restriction (HTTP referrer, IP, Android, or iOS).",
                    "Apply browser/server/mobile restrictions or migrate server calls to IAM/ADC.",
                )
            )

    return findings, notes


def audit_cost_guardrails(
    project_id: str | None = None,
    limit_projects: int = 5,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Audits top active projects for missing budgets, Cloud Run ceilings, BQ quotas, and open API keys."""
    from unittest.mock import MagicMock

    allowed_projects = _resolve_allowed_projects(tool_context)
    clamped_limit = min(max(int(limit_projects or 5), 1), 10)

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

    # Fail closed BEFORE reading session blackboard cache (B2).
    if allowed_projects is not None and (
        len(allowed_projects) == 0 or (clean_project and clean_project not in allowed_projects)
    ):
        return {
            "status": "no_permitted_projects",
            "target_projects": [],
            "budgets_checked": 0,
            "summary": {
                "total_findings": 0,
                "high_count": 0,
                "medium_count": 0,
                "low_count": 0,
                "by_category": {},
            },
            "findings": [],
            "audit_notes": ["No permitted target projects resolved for cost guardrail audit."],
        }

    now_ts = time.time()
    ttl_bucket = int(now_ts // 120)
    state = getattr(tool_context, "state", None)
    cache_key = f"cost_guardrails_{clean_project or 'top'}_{clamped_limit}"
    if state is not None and not isinstance(state, MagicMock):
        cached = state.get(cache_key)
        if isinstance(cached, dict) and isinstance(cached.get("payload"), dict):
            if now_ts - float(cached.get("cached_at", 0.0)) < 120.0:
                logger.info("[BLACKBOARD HIT] Reusing cached cost guardrails '%s'.", cache_key)
                return cached["payload"]

    if clean_project:
        target_projects = [clean_project]
    elif allowed_projects is not None:
        target_projects = (
            _get_recent_top_spend_projects(
                tool_context=tool_context,
                allowed_projects=allowed_projects,
                limit=clamped_limit,
                lookback_days=7,
            )
            or sorted(allowed_projects)[:clamped_limit]
        )
    elif settings.google_cloud_billing_project:
        target_projects = [settings.google_cloud_billing_project]
    else:
        target_projects = []

    findings: list[dict[str, str]] = []
    audit_notes: list[str] = []
    budgets_checked = 0

    try:
        creds, _ = google.auth.default()
    except Exception as exc:
        logger.warning("Could not obtain default credentials for guardrail audit: %s", exc)
        return {
            "status": "auth_error",
            "target_projects": target_projects,
            "budgets_checked": 0,
            "summary": {
                "total_findings": 0,
                "high_count": 0,
                "medium_count": 0,
                "low_count": 0,
                "by_category": {},
            },
            "findings": [],
            "audit_notes": [f"Could not obtain Google Cloud credentials: {exc}"],
        }

    if target_projects:
        b_findings, budgets_checked, b_notes = _check_billing_budgets(
            creds, target_projects, settings.google_cloud_billing_account
        )
        findings.extend(b_findings)
        audit_notes.extend(b_notes)

        bq_region = _resolve_bq_region(None)
        thread_state: dict[str, Any] = {}
        if allowed_projects is not None:
            thread_state["allowed_projects"] = list(allowed_projects)
        session_id = (
            f"{getattr(getattr(tool_context, 'session', None), 'id', 'default')}-t{ttl_bucket}"
        )

        def audit_one_project(proj: str) -> tuple[list[dict[str, str]], list[str]]:
            p_findings: list[dict[str, str]] = []
            p_notes: list[str] = []
            thread_ctx = SimpleNamespace(
                state=dict(thread_state), session=SimpleNamespace(id=session_id), user_id=None
            )
            r_f, r_n = _audit_cloud_run_guardrails_project(creds, proj)
            p_findings.extend(r_f)
            p_notes.extend(r_n)
            q_f, q_n = _audit_bigquery_guardrails_project(creds, proj, bq_region, thread_ctx)
            p_findings.extend(q_f)
            p_notes.extend(q_n)
            k_f, k_n = _audit_api_keys_project(creds, proj)
            p_findings.extend(k_f)
            p_notes.extend(k_n)
            return p_findings, p_notes

        with ThreadPoolExecutor(max_workers=min(len(target_projects), 5)) as executor:
            for p_findings, p_notes in executor.map(audit_one_project, target_projects):
                findings.extend(p_findings)
                audit_notes.extend(p_notes)

    findings.sort(key=lambda f: (_SEV_RANK.get(f["severity"], 9), f["category"], f["project_id"]))

    by_category: dict[str, int] = {}
    high_count = 0
    medium_count = 0
    low_count = 0
    for f in findings:
        by_category[f["category"]] = by_category.get(f["category"], 0) + 1
        if f["severity"] == "HIGH":
            high_count += 1
        elif f["severity"] == "MEDIUM":
            medium_count += 1
        else:
            low_count += 1

    result: dict[str, Any] = {
        "status": "ok",
        "target_projects": target_projects,
        "budgets_checked": budgets_checked,
        "summary": {
            "total_findings": len(findings),
            "high_count": high_count,
            "medium_count": medium_count,
            "low_count": low_count,
            "by_category": by_category,
        },
        "findings": findings,
        "audit_notes": audit_notes,
    }

    if state is not None and not isinstance(state, MagicMock):
        state[cache_key] = {"cached_at": now_ts, "payload": result}
        logger.info("[BLACKBOARD WRITE] Saved '%s' to session state.", cache_key)

    return result
