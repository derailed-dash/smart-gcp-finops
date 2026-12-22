"""Dashboard metrics aggregation and telemetry compiler for the FinOps UI.

What:
    Compiles summary metrics, cost trends, spending forecasts, budget alerts, cost anomalies, and zombie
    resource breakdowns for display in the React frontend dashboard.

Why:
    Serves the Backend for Frontend (BFF) API with aggregated, pre-filtered FinOps data so the UI can quickly
    render rich visual charts and action cards without executing complex SQL logic client-side.

How:
    Executes optimized BigQuery SQL queries against GCP billing export tables, enforces user project permission
    scoping filters via context variables, caches query results in memory, and merges Cloud Asset Inventory data.
"""

import calendar
import logging
import re
import statistics
import threading
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from google.cloud import bigquery

from finops_agent.app_utils.billing_common import (
    NET_COST_SQL_EXPR,
    NON_USAGE_COST_TYPE_FILTER,
    get_cost_sql_expr,
    normalise_cost_basis,
    numeric_or_default,
)
from finops_agent.app_utils.tools import _get_bq_client
from finops_agent.config import settings

logger = logging.getLogger(__name__)

# Local query cache for dashboard data to avoid duplicate queries
_DASHBOARD_QUERY_CACHE: dict[str, tuple[float, list]] = {}
_DASHBOARD_CACHE_LOCK = threading.Lock()
DASHBOARD_CACHE_TTL = 300  # 5 minutes


def execute_dashboard_query(client: bigquery.Client, sql: str) -> list:
    """Executes a query and caches the result locally for 5 minutes."""
    now = time.time()
    normalised_sql = re.sub(r"\s+", " ", sql).strip()

    with _DASHBOARD_CACHE_LOCK:
        expired_keys = [k for k, (expiry, _) in _DASHBOARD_QUERY_CACHE.items() if now > expiry]
        for ek in expired_keys:
            del _DASHBOARD_QUERY_CACHE[ek]

        if normalised_sql in _DASHBOARD_QUERY_CACHE:
            expiry, result = _DASHBOARD_QUERY_CACHE[normalised_sql]
            if now <= expiry:
                logger.debug("Dashboard query cache hit.")
                return result

    logger.debug("Dashboard query cache miss. Executing query...")
    job = client.query(sql)
    result = list(job.result())

    with _DASHBOARD_CACHE_LOCK:
        _DASHBOARD_QUERY_CACHE[normalised_sql] = (time.time() + DASHBOARD_CACHE_TTL, result)

    return result


def count_statistical_anomalies(daily_totals: Sequence[float]) -> int:
    """Counts daily totals exceeding the statistical baseline (mean + 1.2 * std_dev)."""
    if len(daily_totals) < 5:
        return 0
    median_val = statistics.median(daily_totals[:-1])
    baseline_days = [val for val in daily_totals[:-1] if val >= median_val * 0.25]
    if len(baseline_days) >= 3:
        mean = statistics.mean(baseline_days)
        std_dev = statistics.stdev(baseline_days)
    else:
        mean = statistics.mean(daily_totals[:-1])
        std_dev = statistics.stdev(daily_totals[:-1])
    threshold = mean + 1.2 * std_dev if std_dev > 0 else mean * 1.15
    return sum(1 for total in daily_totals if total > threshold)


def _is_ai_service(service_name: str) -> bool:
    """Returns True when a GCP billing service belongs to AI/Gemini."""
    lowered = (service_name or "").strip().lower()
    return any(
        token in lowered
        for token in (
            "vertex",
            "gemini",
            "generative",
            "ai platform",
            "agent platform",
        )
    )


def _is_serverless_service(service_name: str) -> bool:
    """Returns True when a GCP billing service belongs to Serverless."""
    lowered = (service_name or "").strip().lower()
    return any(
        token in lowered
        for token in (
            "cloud run",
            "cloud functions",
            "run functions",
            "app engine",
            "pub/sub",
        )
    )


def _is_ai_or_serverless_service(service_name: str) -> bool:
    """Returns True when a GCP billing service belongs to AI/Gemini or Serverless."""
    return _is_ai_service(service_name) or _is_serverless_service(service_name)


def _pick_biggest_mover(
    pairs: list[tuple[str, float, float]],
    window: str,
    date_label: str,
) -> dict[str, Any] | None:
    """Selects the service with the largest absolute currency delta (tie-breaking on positive)."""
    best_tuple: tuple[float, int, str, float, float] | None = None
    for srv, curr_val, prev_val in pairs:
        delta = curr_val - prev_val
        if abs(delta) < 0.01:
            continue
        rank = (abs(delta), 1 if delta > 0 else 0, srv, delta, prev_val)
        if best_tuple is None or rank > best_tuple:
            best_tuple = rank
    if best_tuple is None:
        return None
    _, _, srv, delta, prev_val = best_tuple
    return {
        "service": srv,
        "delta": round(delta, 2),
        "deltaPct": round((delta / prev_val) * 100.0, 1) if prev_val > 0 else None,
        "direction": "up" if delta > 0 else ("down" if delta < 0 else "flat"),
        "window": window,
        "date": date_label,
    }


def get_actual_dashboard_metrics(
    allowed_projects: set[str] | None = None,
    client_day: int | None = None,
    client_month_days: int | None = None,
    days: int = 30,
    cost_basis: str = "gross",
) -> dict:
    """
    Queries BigQuery billing tables to assemble the real-time dashboard metrics payload.

    Excludes non-usage tax/adjustment rows from trend and anomaly calculations, supports
    'gross' vs 'net' (after credits) cost basis, and leaves CAI zombie sweeps on-demand via
    InfrastructureAuditor so initial dashboard loads stay fast.
    """
    basis = normalise_cost_basis(cost_basis)
    cost_expr = get_cost_sql_expr(basis)

    # 1. Setup default fallback response in case of any failures
    fallback_response = {
        "currency": "GBP",
        "costBasis": basis,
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
        "explorer": [],
    }

    try:
        client = _get_bq_client()
    except Exception as e:
        logger.error(f"Failed to initialize BigQuery client for dashboard data: {e}")
        return fallback_response

    billing_suffix = settings.google_cloud_billing_account.replace("-", "_")
    standard_table_id = f"{settings.google_cloud_billing_project}.{settings.billing_export_dataset}.gcp_billing_export_v1_{billing_suffix}"

    # 0. Setup access control project filter
    project_filter = ""
    scoped_projects_count: int | None = None
    scoped_projects_list: list[str] | None = None
    if allowed_projects is not None:
        sanitized_projects = sorted(p for p in allowed_projects if re.fullmatch(r"[a-z0-9\-]+", p))
        scoped_projects_count = len(sanitized_projects)
        scoped_projects_list = sanitized_projects
        if not sanitized_projects:
            project_filter = "AND 1=0"
        else:
            proj_list = ", ".join(f"'{p}'" for p in sanitized_projects)
            project_filter = f"AND project.id IN ({proj_list})"

    # Construct SQL Queries
    currency = "GBP"
    now = datetime.now(UTC)
    current_year_month = now.strftime("%Y-%m")

    month_query = f"""
    SELECT
      FORMAT_TIMESTAMP('%Y-%m', usage_start_time) as billing_month,
      SUM(cost) as monthly_cost,
      SUM({NET_COST_SQL_EXPR}) as monthly_net_cost,
      ANY_VALUE(currency) as currency
    FROM `{standard_table_id}`
    WHERE export_time >= TIMESTAMP(DATE_SUB(DATE_TRUNC(CURRENT_DATE(), MONTH), INTERVAL 2 MONTH))
    AND usage_start_time >= TIMESTAMP(DATE_SUB(DATE_TRUNC(CURRENT_DATE(), MONTH), INTERVAL 2 MONTH))
    AND {NON_USAGE_COST_TYPE_FILTER}
    {project_filter}
    GROUP BY 1
    ORDER BY billing_month DESC
    """

    daily_query = f"""
    SELECT
      DATE(usage_start_time) as usage_date,
      service.description as service_description,
      SUM({cost_expr}) as daily_cost
    FROM `{standard_table_id}`
    WHERE export_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {days} DAY)
    AND usage_start_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {days} DAY)
    AND {NON_USAGE_COST_TYPE_FILTER}
    {project_filter}
    GROUP BY 1, 2
    HAVING daily_cost > 0.01
    ORDER BY usage_date ASC
    """

    explorer_query = f"""
    SELECT
      project.id as project_id,
      service.description as service_description,
      FORMAT_TIMESTAMP('%Y-%m', usage_start_time) as billing_month,
      SUM({cost_expr}) as monthly_cost
    FROM `{standard_table_id}`
    WHERE export_time >= TIMESTAMP(DATE_SUB(DATE_TRUNC(CURRENT_DATE(), MONTH), INTERVAL 1 MONTH))
    AND usage_start_time >= TIMESTAMP(DATE_SUB(DATE_TRUNC(CURRENT_DATE(), MONTH), INTERVAL 1 MONTH))
    AND {NON_USAGE_COST_TYPE_FILTER}
    {project_filter}
    GROUP BY 1, 2, 3
    HAVING monthly_cost > 0.01
    ORDER BY monthly_cost DESC
    """

    telemetry_day_query = f"""
    SELECT EXTRACT(DAY FROM MAX(usage_start_time)) as max_day
    FROM `{standard_table_id}`
    WHERE export_time >= TIMESTAMP(DATE_TRUNC(CURRENT_DATE(), MONTH))
    AND usage_start_time >= TIMESTAMP(DATE_TRUNC(CURRENT_DATE(), MONTH))
    AND {NON_USAGE_COST_TYPE_FILTER}
    {project_filter}
    """

    # Dispatch tasks concurrently via ThreadPoolExecutor (no CAI zombie sweep on hot dashboard path)
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=4) as executor:
        future_month = executor.submit(execute_dashboard_query, client, month_query)
        future_daily = executor.submit(execute_dashboard_query, client, daily_query)
        future_explorer = executor.submit(execute_dashboard_query, client, explorer_query)
        future_telemetry_day = (
            executor.submit(execute_dashboard_query, client, telemetry_day_query)
            if client_day is None
            else None
        )

        # 2. Process Month-to-Date Spend, Currency, and MoM Change
        mtd_spend = 0.0
        mtd_gross_spend = 0.0
        mtd_net_spend = 0.0
        mtd_change = 0.0
        forecast = 0.0

        try:
            month_results = future_month.result()

            for row in month_results:
                cur = getattr(row, "currency", None)
                if isinstance(cur, str) and cur:
                    currency = cur
                    break

            gross_costs: dict[str, float] = {}
            net_costs: dict[str, float] = {}
            for row in month_results:
                if not row.billing_month:
                    continue
                gross_val = numeric_or_default(getattr(row, "monthly_cost", 0.0), 0.0)
                net_val = numeric_or_default(getattr(row, "monthly_net_cost", None), gross_val)
                gross_costs[row.billing_month] = gross_val
                net_costs[row.billing_month] = net_val

            mtd_gross_spend = gross_costs.get(current_year_month, 0.0)
            mtd_net_spend = net_costs.get(current_year_month, 0.0)
            active_costs = net_costs if basis == "net" else gross_costs
            mtd_spend = active_costs.get(current_year_month, 0.0)
            prev_month = now.replace(day=1) - timedelta(days=1)
            prev_year_month = prev_month.strftime("%Y-%m")
            prev_mtd_spend = active_costs.get(prev_year_month, 0.0)

            if prev_mtd_spend > 0:
                mtd_change = round(((mtd_spend - prev_mtd_spend) / prev_mtd_spend) * 100, 1)

            days_in_month = (
                client_month_days
                if client_month_days is not None
                else calendar.monthrange(now.year, now.month)[1]
            )

            if client_day is not None:
                elapsed_days = max(int(client_day), 1)
            else:
                elapsed_days = max(now.day, 1)
                try:
                    day_results = (
                        future_telemetry_day.result() if future_telemetry_day is not None else []
                    )
                    if day_results and day_results[0].max_day is not None:
                        elapsed_days = max(int(day_results[0].max_day), 1)
                        elapsed_days = min(elapsed_days, days_in_month)
                except Exception as e:
                    logger.error(f"Error querying telemetry elapsed days for forecast: {e}")

            forecast = round(max(0.0, (mtd_spend / elapsed_days) * days_in_month), 2)
            if basis == "net" and mtd_spend < 0:
                mtd_spend = 0.0
            else:
                mtd_spend = 0.0 if abs(mtd_spend) < 0.005 else round(mtd_spend, 2)
        except Exception as e:
            logger.error(f"Error querying monthly costs: {e}")

        # 3. Process Daily Costs & Statistical Anomaly Detection
        recent_spikes = []
        top_services = []
        anomalies_count = 0
        daily_map: dict[str, dict[str, float]] = {}
        sorted_dates: list[str] = []

        try:
            daily_results = future_daily.result()

            service_totals = {}
            for row in daily_results:
                srv = row.service_description or "Unknown Service"
                cost = float(row.daily_cost)
                service_totals[srv] = service_totals.get(srv, 0.0) + cost

            sorted_services = sorted(service_totals.items(), key=lambda x: x[1], reverse=True)
            top_n_services = [name for name, total in sorted_services[:3] if total > 0]

            for row in daily_results:
                sort_key = (
                    row.usage_date.strftime("%Y-%m-%d")
                    if hasattr(row.usage_date, "strftime")
                    else str(row.usage_date)
                )
                srv = row.service_description or "Unknown Service"
                cost = float(row.daily_cost)

                if sort_key not in daily_map:
                    daily_map[sort_key] = {}
                daily_map[sort_key][srv] = daily_map[sort_key].get(srv, 0.0) + cost

            sorted_dates = sorted(daily_map.keys())
            for sort_key in sorted_dates:
                day_costs = daily_map[sort_key]
                row_dict: dict[str, Any] = {"date": sort_key}

                other_sum = 0.0
                for srv, cost in day_costs.items():
                    if srv in top_n_services:
                        row_dict[srv] = round(cost, 2)
                    else:
                        other_sum += cost

                for srv in top_n_services:
                    if srv not in row_dict:
                        row_dict[srv] = 0.0

                if other_sum > 0:
                    row_dict["Other"] = round(other_sum, 2)
                elif len(sorted_services) > 3:
                    row_dict["Other"] = 0.0

                recent_spikes.append(row_dict)

            top_services = list(top_n_services)
            if any("Other" in r for r in recent_spikes):
                top_services.append("Other")

            daily_totals = [sum(r[k] for k in r if k != "date") for r in recent_spikes]
            anomalies_count = count_statistical_anomalies(daily_totals)

        except Exception as e:
            logger.error(f"Error querying daily costs or detecting anomalies: {e}")

        # 4. Zombie scans are kept on-demand via InfrastructureAuditor (not run on dashboard load)
        zombies: list[dict[str, Any]] = []
        zombie_waste = 0.0

        # 5. Process Cost Explorer Breakdown
        explorer = []
        service_mom_totals: dict[str, list[float]] = {}
        try:
            explorer_results = future_explorer.result()

            explorer_data_map = {}
            for row in explorer_results:
                proj_id = row.project_id or "unknown-project"
                service_desc = row.service_description or "Unknown Service"
                month = row.billing_month
                cost = float(row.monthly_cost)

                key = (proj_id, service_desc)
                if key not in explorer_data_map:
                    explorer_data_map[key] = {}
                explorer_data_map[key][month] = cost

            prev_month = now.replace(day=1) - timedelta(days=1)
            prev_year_month = prev_month.strftime("%Y-%m")

            for (proj_id, service_desc), months_costs in explorer_data_map.items():
                mtd_cost = months_costs.get(current_year_month, 0.0)
                prev_cost = months_costs.get(prev_year_month, 0.0)
                if mtd_cost > 0 or prev_cost > 0:
                    totals = service_mom_totals.setdefault(service_desc, [0.0, 0.0])
                    totals[0] += mtd_cost
                    totals[1] += prev_cost
                if mtd_cost <= 0:
                    continue

                change = 0.0
                if prev_cost > 0:
                    change = round(((mtd_cost - prev_cost) / prev_cost) * 100, 1)

                explorer.append(
                    {
                        "project": proj_id,
                        "service": service_desc,
                        "cost": round(mtd_cost, 2),
                        "change": change,
                    }
                )

            explorer.sort(key=lambda x: x["cost"], reverse=True)

        except Exception as e:
            logger.error(f"Error querying explorer data: {e}")

    # 6. Compute AI Share, Serverless Share, combined Share, and Biggest Mover (DoD with MoM fallback)
    total_explorer_spend = 0.0
    raw_ai_spend = 0.0
    raw_serverless_spend = 0.0
    raw_ai_serverless_spend = 0.0
    for row in explorer:
        row_cost = float(row["cost"])
        srv_name = str(row["service"])
        total_explorer_spend += row_cost
        is_ai = _is_ai_service(srv_name)
        is_serverless = _is_serverless_service(srv_name)
        if is_ai:
            raw_ai_spend += row_cost
        if is_serverless:
            raw_serverless_spend += row_cost
        if is_ai or is_serverless:
            raw_ai_serverless_spend += row_cost

    def _share_pct(part: float) -> float:
        if total_explorer_spend <= 0:
            return 0.0
        return min(100.0, round((part / total_explorer_spend) * 100.0, 1))

    ai_spend = max(0.0, raw_ai_spend)
    serverless_spend = max(0.0, raw_serverless_spend)
    ai_serverless_spend = max(0.0, raw_ai_serverless_spend)
    ai_share_pct = _share_pct(ai_spend)
    serverless_share_pct = _share_pct(serverless_spend)
    ai_serverless_share_pct = _share_pct(ai_serverless_spend)

    biggest_mover: dict[str, Any] | None = None
    today_utc_str = now.strftime("%Y-%m-%d")
    complete_dates = [d for d in sorted_dates if d < today_utc_str]
    if len(complete_dates) >= 2:
        latest_date = complete_dates[-1]
        prev_date = complete_dates[-2]
        is_adjacent_day = False
        try:
            latest_dt = datetime.strptime(latest_date, "%Y-%m-%d").date()
            prev_dt = datetime.strptime(prev_date, "%Y-%m-%d").date()
            is_adjacent_day = (latest_dt - prev_dt).days == 1
        except ValueError:
            is_adjacent_day = False
        if is_adjacent_day:
            latest_day = daily_map.get(latest_date, {})
            prev_day = daily_map.get(prev_date, {})
            dod_pairs = [
                (srv, float(latest_day.get(srv, 0.0)), float(prev_day.get(srv, 0.0)))
                for srv in set(latest_day.keys()) | set(prev_day.keys())
            ]
            biggest_mover = _pick_biggest_mover(dod_pairs, window="DoD", date_label=latest_date)

    if biggest_mover is None and service_mom_totals:
        mom_pairs = [
            (srv, curr_sum, prev_sum) for srv, (curr_sum, prev_sum) in service_mom_totals.items()
        ]
        biggest_mover = _pick_biggest_mover(mom_pairs, window="MoM", date_label=current_year_month)

    # Construct complete payload
    payload = {
        "currency": currency,
        "costBasis": basis,
        "mtdSpend": mtd_spend,
        "mtdGrossSpend": round(mtd_gross_spend, 2),
        # Deliberately clamp negative net MTD to 0.0 (avoiding -£0.01 rounding dust and negative
        # KPI spend cards); creditsTotal below retains the exact unclamped credit delta.
        "mtdNetSpend": (
            0.0 if (mtd_net_spend < 0 or abs(mtd_net_spend) < 0.005) else round(mtd_net_spend, 2)
        ),
        "creditsTotal": round(mtd_net_spend - mtd_gross_spend, 2),
        "mtdChange": mtd_change,
        "forecast": forecast,
        "forecastLabel": "Projected end-of-month",
        "anomaliesCount": anomalies_count,
        "zombieWaste": zombie_waste,
        "aiSpend": round(ai_spend, 2),
        "aiSharePct": ai_share_pct,
        "serverlessSpend": round(serverless_spend, 2),
        "serverlessSharePct": serverless_share_pct,
        "aiServerlessSpend": round(ai_serverless_spend, 2),
        "aiServerlessSharePct": ai_serverless_share_pct,
        "biggestMover": biggest_mover,
        "recentSpikes": recent_spikes,
        "topServices": top_services,
        "zombies": zombies,
        "explorer": explorer,
    }
    if scoped_projects_count is not None:
        payload["scopedProjectsCount"] = scoped_projects_count
    if scoped_projects_list is not None:
        payload["scopedProjects"] = scoped_projects_list
    return payload
