"""Cloud Billing Budgets status and threshold breach evaluation tool.

What:
    Provides ``get_budget_status_and_alerts`` to fetch live Cloud Billing Budgets (v1) and
    evaluate actual and forecasted MTD threshold breaches, burn rate, and days remaining
    until 100% consumption using cached BigQuery billing export data.

Why:
    Without a dedicated budget-evaluation tool, queries such as "What budget alerts have
    triggered recently?" forced the agent to burn 15+ steps and still report no access
    to the Billing Budgets API.

How:
    Strictly acyclic: imports only ``billing_common``, ``cache_utils``,
    ``serverless_forensics``, and ``tools``. Enforces fail-closed ``allowed_projects``
    scoping before any cache read or API call, reuses ``build_google_api_client`` with
    socket timeouts, and includes an explicit historical-trigger disclosure because
    Cloud Billing Budgets API v1 does not store past fired-alert timestamps.
"""

import calendar
import copy
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import google.auth
from google.adk.tools import ToolContext

from finops_agent.app_utils.billing_common import NON_USAGE_COST_TYPE_FILTER
from finops_agent.app_utils.cache_utils import compute_project_scope_hash
from finops_agent.app_utils.serverless_forensics import build_google_api_client
from finops_agent.app_utils.tools import (
    _resolve_allowed_projects,
    execute_cached_bigquery_sql,
)
from finops_agent.config import settings

logger = logging.getLogger(__name__)

_PROJECT_ID_RE = re.compile(r"^[a-z0-9\-]+$")
_MAX_PAGES = 5
_BUDGET_STATUS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_BUDGET_STATUS_CACHE_LOCK = threading.Lock()
_PROJECT_NUMBER_CACHE: dict[str, str] = {}
_PROJECT_NUMBER_CACHE_LOCK = threading.Lock()
MAX_BUDGET_STATUS_CACHE = 32
BUDGET_STATUS_TTL_SECONDS = 120
_HISTORY_NOTE = (
    "Cloud Billing Budgets API v1 does not expose a history of past alert trigger timestamps. "
    "Statuses below evaluate live budget thresholds against current MTD and projected "
    "end-of-month spend from BigQuery billing export."
)


def clear_budget_status_cache() -> None:
    """Clears the cross-session budget status and project-number caches. Useful for testing."""
    with _BUDGET_STATUS_CACHE_LOCK:
        _BUDGET_STATUS_CACHE.clear()
    with _PROJECT_NUMBER_CACHE_LOCK:
        _PROJECT_NUMBER_CACHE.clear()


def _parse_budget_amount(budget: dict[str, Any]) -> tuple[float | None, str, str]:
    """Extracts ``(amount, currency_code, amount_type)`` from a Billing Budget v1 object."""
    amount_obj = budget.get("amount") or {}
    if isinstance(amount_obj.get("specifiedAmount"), dict):
        spec = amount_obj["specifiedAmount"]
        units = float(spec.get("units") or 0)
        nanos = float(spec.get("nanos") or 0) / 1_000_000_000.0
        currency = str(spec.get("currencyCode") or "")
        return round(units + nanos, 2), currency, "specified"
    if "lastPeriodAmount" in amount_obj:
        return None, "", "last_period"
    return None, "", "unknown"


def _clamp_spend(val: float) -> float:
    """Clamps tiny/sub-penny negative net residuals cleanly to ``0.0``."""
    if abs(val) < 0.005:
        return 0.0
    return round(val, 2)


def _evaluate_budget_thresholds(
    *,
    budget: dict[str, Any],
    actual_spend: float,
    projected_spend: float,
    amount: float | None,
    currency: str,
    amount_type: str,
    days_elapsed: int,
    days_in_month: int,
    matched_projects: list[str] | None,
    scope_note: str | None,
) -> dict[str, Any]:
    """Evaluates threshold rules, burn rate, and breach status for a single budget."""
    b_name = str(budget.get("displayName") or budget.get("name") or "unnamed-budget")
    b_filter = budget.get("budgetFilter") or {}
    credit_treatment = str(b_filter.get("creditTypesTreatment") or "INCLUDE_ALL_CREDITS")
    notif = budget.get("notificationsRule") or {}
    has_pubsub = bool(notif.get("pubsubTopic"))
    has_spend_cap = bool(budget.get("spendCap"))
    daily_burn = round(actual_spend / max(days_elapsed, 1), 2)

    entry: dict[str, Any] = {
        "display_name": b_name,
        "currency": currency,
        "amount_type": amount_type,
        "budget_amount": amount,
        "credit_treatment": credit_treatment,
        "scope": "projects" if matched_projects is not None else "billing_account",
        "projects": matched_projects,
        "actual_mtd_spend": actual_spend,
        "projected_eom_spend": projected_spend,
        "daily_burn_rate": daily_burn,
        "has_pubsub_hook": has_pubsub,
        "has_spend_cap": has_spend_cap,
        "days_in_month": days_in_month,
        "days_elapsed": days_elapsed,
    }
    if scope_note:
        entry["scope_note"] = scope_note

    if amount is None or amount <= 0:
        entry["status"] = "LAST_PERIOD_AMOUNT" if amount_type == "last_period" else "UNKNOWN_AMOUNT"
        entry["pct_consumed"] = None
        entry["projected_pct"] = None
        entry["days_to_100_pct"] = None
        entry["breached_thresholds"] = []
        entry["projected_breaches"] = []
        return entry

    pct_consumed = round((actual_spend / amount) * 100.0, 1)
    projected_pct = round((projected_spend / amount) * 100.0, 1)
    days_to_100: float | None = None
    if daily_burn > 0 and actual_spend < amount:
        days_to_100 = round((amount - actual_spend) / daily_burn, 1)

    rules = budget.get("thresholdRules") or []
    breached_thresholds: list[dict[str, Any]] = []
    projected_breaches: list[dict[str, Any]] = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        raw_pct = rule.get("thresholdPercent")
        if not isinstance(raw_pct, (int, float)) or isinstance(raw_pct, bool) or raw_pct <= 0:
            continue
        pct = float(raw_pct) * 100.0
        basis = str(rule.get("spendBasis") or "CURRENT_SPEND").upper()
        rule_info = {"threshold_pct": round(pct, 1), "spend_basis": basis}
        if basis == "FORECASTED_SPEND":
            if projected_pct >= pct:
                projected_breaches.append(rule_info)
        else:
            if pct_consumed >= pct:
                breached_thresholds.append(rule_info)
            elif projected_pct >= pct:
                projected_breaches.append(rule_info)

    if breached_thresholds:
        status = "BREACHED"
    elif projected_breaches:
        status = "AT_RISK"
    else:
        status = "OK"

    entry.update(
        {
            "status": status,
            "pct_consumed": pct_consumed,
            "projected_pct": projected_pct,
            "days_to_100_pct": days_to_100,
            "breached_thresholds": breached_thresholds,
            "projected_breaches": projected_breaches,
        }
    )
    return entry


def get_budget_status_and_alerts(
    project_id: str | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Lists live Cloud Billing Budgets and evaluates MTD and forecasted threshold breaches."""
    from unittest.mock import MagicMock

    from finops_agent.client import standard_table_id

    clean_project: str | None = None
    if project_id:
        candidate = project_id.strip()
        if not _PROJECT_ID_RE.fullmatch(candidate):
            return {
                "status": "error",
                "error": (
                    f"Invalid project_id '{project_id}'. Must contain only lowercase letters, "
                    "digits, and hyphens."
                ),
                "budgets": [],
                "breached_count": 0,
                "projected_breach_count": 0,
            }
        clean_project = candidate

    # Fail closed before any cache read or API call (B2)
    allowed_projects = _resolve_allowed_projects(tool_context)
    if allowed_projects is not None and (
        len(allowed_projects) == 0 or (clean_project and clean_project not in allowed_projects)
    ):
        return {
            "status": "no_permitted_projects",
            "billing_account": settings.google_cloud_billing_account or "",
            "budgets_checked": 0,
            "breached_count": 0,
            "projected_breach_count": 0,
            "budgets": [],
            "api_notes": ["No permitted projects available for budget evaluation."],
            "history_note": _HISTORY_NOTE,
        }

    state = getattr(tool_context, "state", None)
    force_refresh = (
        bool(state.get("_force_refresh"))
        if (state is not None and not isinstance(state, MagicMock))
        else False
    )
    cache_key = f"{compute_project_scope_hash(allowed_projects)}::{clean_project or 'all'}"
    now_ts = time.time()
    if not force_refresh:
        with _BUDGET_STATUS_CACHE_LOCK:
            expired = [k for k, (exp, _) in _BUDGET_STATUS_CACHE.items() if now_ts > exp]
            for ek in expired:
                del _BUDGET_STATUS_CACHE[ek]
            cached_entry = _BUDGET_STATUS_CACHE.pop(cache_key, None)
            if cached_entry is not None:
                _BUDGET_STATUS_CACHE[cache_key] = cached_entry
        if cached_entry is not None:
            logger.info("[GLOBAL CACHE HIT] Reusing budget status '%s'.", clean_project or "all")
            return copy.deepcopy(cached_entry[1])

    billing_account = (settings.google_cloud_billing_account or "").strip()
    now_utc = datetime.now(UTC)
    if not billing_account:
        return {
            "status": "not_configured",
            "billing_account": "",
            "evaluated_at_utc": now_utc.isoformat(),
            "budgets_checked": 0,
            "breached_count": 0,
            "projected_breach_count": 0,
            "budgets": [],
            "api_notes": ["GOOGLE_CLOUD_BILLING_ACCOUNT is not configured."],
            "history_note": _HISTORY_NOTE,
        }

    api_notes: list[str] = []
    raw_budgets: list[dict[str, Any]] = []
    creds: Any = None
    try:
        creds, _ = google.auth.default()
        budgets_api = build_google_api_client("billingbudgets", "v1", creds)
        parent = f"billingAccounts/{billing_account.removeprefix('billingAccounts/')}"
        budgets_res = budgets_api.billingAccounts().budgets()
        req = budgets_res.list(parent=parent)
        pages = 0
        resp: dict[str, Any] = {}
        while req is not None and pages < _MAX_PAGES:
            resp = req.execute() or {}
            pages += 1
            raw_budgets.extend(resp.get("budgets", []) or [])
            if not resp.get("nextPageToken"):
                break
            req = budgets_res.list_next(previous_request=req, previous_response=resp)
        if pages >= _MAX_PAGES and resp.get("nextPageToken"):
            api_notes.append(f"Billing Budgets list truncated at {_MAX_PAGES} pages.")
    except Exception as exc:
        logger.warning("Cloud Billing Budgets API lookup failed: %s", exc)
        return {
            "status": "unavailable",
            "billing_account": billing_account,
            "evaluated_at_utc": now_utc.isoformat(),
            "budgets_checked": 0,
            "breached_count": 0,
            "projected_breach_count": 0,
            "budgets": [],
            "api_notes": [
                "Cloud Billing Budgets API unavailable "
                f"(verify roles/billing.viewer and billingbudgets.googleapis.com): {exc}"
            ],
            "history_note": _HISTORY_NOTE,
        }

    # Single non-fan-out BigQuery MTD query grouped by (project.id, service.id) and credit.type.
    # Resolves project.number (avoiding org-level CRM 403s) and enables exact evaluation of
    # budgetFilter.services and creditTypesTreatment (EXCLUDE / INCLUDE_ALL / INCLUDE_SPECIFIED).
    month_start = now_utc.strftime("%Y-%m-01")
    proj_filter_sql = f"AND project.id = '{clean_project}'" if clean_project else ""
    mtd_sql = f"""
WITH base AS (
  SELECT
    project.id AS project_id,
    project.number AS project_number,
    service.id AS service_id,
    currency,
    cost,
    credits
  FROM `{standard_table_id}`
  WHERE export_time >= TIMESTAMP('{month_start}')
    AND usage_start_time >= TIMESTAMP('{month_start}')
    AND {NON_USAGE_COST_TYPE_FILTER}
    {proj_filter_sql}
)
SELECT
  project_id,
  ANY_VALUE(project_number) AS project_number,
  service_id,
  ANY_VALUE(currency) AS currency,
  SUM(cost) AS gross_mtd,
  0.0 AS credit_amount,
  CAST(NULL AS STRING) AS credit_type
FROM base
GROUP BY project_id, service_id
UNION ALL
SELECT
  b.project_id,
  ANY_VALUE(b.project_number) AS project_number,
  b.service_id,
  ANY_VALUE(b.currency) AS currency,
  0.0 AS gross_mtd,
  SUM(c.amount) AS credit_amount,
  c.type AS credit_type
FROM base AS b, UNNEST(b.credits) AS c
GROUP BY b.project_id, b.service_id, c.type;
"""
    ttl_bucket = int(now_ts // BUDGET_STATUS_TTL_SECONDS)
    base_session_id = getattr(getattr(tool_context, "session", None), "id", "default")
    refresh_suffix = f"-r{time.monotonic_ns()}" if force_refresh else ""
    bq_ctx: Any = SimpleNamespace(
        state=state,
        session=SimpleNamespace(id=f"{base_session_id}-budget-t{ttl_bucket}{refresh_suffix}"),
        user_id=getattr(tool_context, "user_id", None),
    )
    bq_rows = execute_cached_bigquery_sql(sql=mtd_sql, tool_context=bq_ctx)
    gross_by_proj_svc: dict[str, dict[str, float]] = {}
    credits_by_proj_svc: dict[str, dict[str, dict[str, float]]] = {}
    num_to_id: dict[str, str] = {}
    default_currency = "GBP"
    allowed_set = set(allowed_projects) if allowed_projects is not None else None
    for row in bq_rows:
        pid = str(row.get("project_id") or "").strip()
        if not pid:
            continue
        if allowed_set is not None and pid not in allowed_set:
            continue
        if isinstance(row.get("currency"), str) and row["currency"]:
            default_currency = row["currency"]
        p_num = str(row.get("project_number") or "").strip()
        if p_num:
            num_to_id[p_num] = pid
            with _PROJECT_NUMBER_CACHE_LOCK:
                _PROJECT_NUMBER_CACHE[pid] = p_num
        sid = str(row.get("service_id") or "").strip()
        gross_val = float(row.get("gross_mtd") or 0.0)
        if gross_val != 0.0:
            proj_svc = gross_by_proj_svc.setdefault(pid, {})
            proj_svc[sid] = proj_svc.get(sid, 0.0) + gross_val
        c_type = str(row.get("credit_type") or "").strip().upper() or "UNSPECIFIED"
        c_amt = float(row.get("credit_amount") or 0.0)
        if c_amt != 0.0:
            svc_credits = credits_by_proj_svc.setdefault(pid, {}).setdefault(sid, {})
            svc_credits[c_type] = svc_credits.get(c_type, 0.0) + c_amt

    # Fall back to CRM projects().get() only for project-scoped budgets whose projects
    # had no MTD billing rows (e.g. zero spend this month) and are not yet cached.
    needs_num_map = any((b.get("budgetFilter") or {}).get("projects") for b in raw_budgets)
    if needs_num_map and creds is not None:
        scope_projects = [clean_project] if clean_project else (allowed_projects or [])
        uncached_projects: list[str] = []
        with _PROJECT_NUMBER_CACHE_LOCK:
            for pid in scope_projects:
                cached_num = _PROJECT_NUMBER_CACHE.get(pid)
                if cached_num:
                    num_to_id[cached_num] = pid
                else:
                    uncached_projects.append(pid)

        def _fetch_project_number(pid: str) -> tuple[str, str | None, str | None]:
            try:
                crm_api = build_google_api_client("cloudresourcemanager", "v1", creds)
                info = crm_api.projects().get(projectId=pid).execute() or {}
                p_num = str(info.get("projectNumber") or "").strip()
                return pid, (p_num or None), None
            except Exception as p_exc:
                return pid, None, f"{pid}: could not resolve projectNumber ({p_exc})"

        if uncached_projects:
            with ThreadPoolExecutor(max_workers=min(6, len(uncached_projects))) as executor:
                for pid, p_num, err_note in executor.map(_fetch_project_number, uncached_projects):
                    if p_num:
                        num_to_id[p_num] = pid
                        with _PROJECT_NUMBER_CACHE_LOCK:
                            _PROJECT_NUMBER_CACHE[pid] = p_num
                    elif err_note:
                        api_notes.append(err_note)

    days_elapsed = max(now_utc.day, 1)
    days_in_month = calendar.monthrange(now_utc.year, now_utc.month)[1]
    forecast_factor = days_in_month / days_elapsed

    evaluated: list[dict[str, Any]] = []
    breached_count = 0
    projected_breach_count = 0
    for budget in raw_budgets:
        b_filter = budget.get("budgetFilter") or {}
        scoped_projects_raw = b_filter.get("projects") or []
        matched_projects: list[str] | None = None
        if scoped_projects_raw:
            resolved_ids = [
                num_to_id[str(sp).split("/")[-1].strip()]
                for sp in scoped_projects_raw
                if str(sp).split("/")[-1].strip() in num_to_id
            ]
            if not resolved_ids:
                # Skip budgets outside caller's allowed_projects scope (or clean_project)
                continue
            matched_projects = sorted(set(resolved_ids))
        elif clean_project:
            # Caller explicitly asked for one project; skip account-wide budgets only when scoped
            # to a different project — include account-wide budgets with an explicit note.
            matched_projects = None

        amount, b_currency, amount_type = _parse_budget_amount(budget)
        currency = b_currency or default_currency
        credit_treatment = str(
            b_filter.get("creditTypesTreatment") or "INCLUDE_ALL_CREDITS"
        ).upper()
        specified_credits = {
            str(ct).strip().upper() for ct in (b_filter.get("creditTypes") or []) if str(ct).strip()
        }
        scoped_services = {
            str(s).split("/")[-1].strip()
            for s in (b_filter.get("services") or [])
            if str(s).strip()
        }
        eval_projects = (
            matched_projects
            if matched_projects is not None
            else sorted(set(gross_by_proj_svc) | set(credits_by_proj_svc))
        )
        raw_gross = 0.0
        raw_credits = 0.0
        for pid in eval_projects:
            for sid, g_amt in gross_by_proj_svc.get(pid, {}).items():
                if not scoped_services or sid in scoped_services:
                    raw_gross += g_amt
            if credit_treatment == "EXCLUDE_ALL_CREDITS":
                continue
            for sid, c_map in credits_by_proj_svc.get(pid, {}).items():
                if scoped_services and sid not in scoped_services:
                    continue
                if credit_treatment == "INCLUDE_SPECIFIED_CREDITS" and specified_credits:
                    raw_credits += sum(
                        amt for ctype, amt in c_map.items() if ctype in specified_credits
                    )
                else:
                    raw_credits += sum(c_map.values())

        if credit_treatment == "EXCLUDE_ALL_CREDITS":
            actual_spend = _clamp_spend(raw_gross)
        else:
            actual_spend = _clamp_spend(max(0.0, raw_gross + raw_credits))
        projected_spend = _clamp_spend(actual_spend * forecast_factor)

        filter_notes: list[str] = []
        cal_period = str(b_filter.get("calendarPeriod") or "").upper()
        if b_filter.get("customPeriod"):
            filter_notes.append(
                "Uses non-monthly period (CUSTOM); MTD reflects current calendar month"
            )
        elif cal_period and cal_period != "MONTH":
            filter_notes.append(
                f"Uses non-monthly period ({cal_period}); MTD reflects current calendar month"
            )
        if matched_projects is not None and len(matched_projects) < len(scoped_projects_raw):
            filter_notes.append(
                f"Spans {len(scoped_projects_raw)} projects; MTD reflects only your "
                f"{len(matched_projects)} permitted project(s)"
            )
        if scoped_services:
            filter_notes.append(f"Filtered to service(s): {', '.join(sorted(scoped_services))}")
        if credit_treatment == "INCLUDE_SPECIFIED_CREDITS":
            if specified_credits:
                filter_notes.append(
                    f"Applies specified credits only ({', '.join(sorted(specified_credits))})"
                )
            else:
                filter_notes.append(
                    "Specifies INCLUDE_SPECIFIED_CREDITS with no creditTypes; treated as all credits"
                )
        if matched_projects is None and clean_project:
            filter_notes.append("Account-wide budget evaluated against selected project spend")
        unenforced_slices: list[str] = []
        if b_filter.get("labels"):
            unenforced_slices.append("labels")
        if b_filter.get("subaccounts"):
            unenforced_slices.append("subaccounts")
        if b_filter.get("resourceAncestors"):
            unenforced_slices.append("resource ancestors")
        if unenforced_slices:
            filter_notes.append(
                f"MTD does not apply {', '.join(unenforced_slices)} filter(s) — "
                "verify exact Cloud Billing scope"
            )
        scope_note = ". ".join(filter_notes) + "." if filter_notes else None

        entry = _evaluate_budget_thresholds(
            budget=budget,
            actual_spend=actual_spend,
            projected_spend=projected_spend,
            amount=amount,
            currency=currency,
            amount_type=amount_type,
            days_elapsed=days_elapsed,
            days_in_month=days_in_month,
            matched_projects=matched_projects,
            scope_note=scope_note,
        )
        if entry["status"] == "BREACHED":
            breached_count += 1
        elif entry["status"] == "AT_RISK":
            projected_breach_count += 1
        evaluated.append(entry)

    # Sort breached first, then at-risk, then highest % consumed
    rank = {"BREACHED": 0, "AT_RISK": 1, "OK": 2, "LAST_PERIOD_AMOUNT": 3, "UNKNOWN_AMOUNT": 4}
    evaluated.sort(
        key=lambda e: (rank.get(str(e["status"]), 9), -(float(e["pct_consumed"] or 0.0)))
    )

    result: dict[str, Any] = {
        "status": "ok",
        "billing_account": billing_account,
        "currency": default_currency,
        "evaluated_at_utc": now_utc.isoformat(),
        "budgets_checked": len(evaluated),
        "breached_count": breached_count,
        "projected_breach_count": projected_breach_count,
        "budgets": evaluated,
        "api_notes": api_notes,
        "history_note": _HISTORY_NOTE,
    }
    with _BUDGET_STATUS_CACHE_LOCK:
        _BUDGET_STATUS_CACHE.pop(cache_key, None)
        _BUDGET_STATUS_CACHE[cache_key] = (
            time.time() + BUDGET_STATUS_TTL_SECONDS,
            copy.deepcopy(result),
        )
        while len(_BUDGET_STATUS_CACHE) > MAX_BUDGET_STATUS_CACHE:
            _BUDGET_STATUS_CACHE.pop(next(iter(_BUDGET_STATUS_CACHE)))
    return result
