import time
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from finops_agent.app_utils.dashboard_data import (
    _DASHBOARD_QUERY_CACHE,
    execute_dashboard_query,
    get_actual_dashboard_metrics,
)


@pytest.fixture(autouse=True)
def clear_dashboard_cache():
    _DASHBOARD_QUERY_CACHE.clear()
    yield
    _DASHBOARD_QUERY_CACHE.clear()


@patch("finops_agent.app_utils.zombie_tools.list_zombie_resources")
@patch("finops_agent.app_utils.dashboard_data._get_bq_client")
def test_get_actual_dashboard_metrics(mock_get_bq_client, mock_list_zombies):
    # Mock BigQuery Client and query results
    mock_client = MagicMock()
    mock_get_bq_client.return_value = mock_client

    # Setup month query mock results
    now_utc = datetime.now(UTC)
    mock_month_row_1 = MagicMock()
    mock_month_row_1.billing_month = now_utc.strftime("%Y-%m")
    mock_month_row_1.monthly_cost = 1000.0
    mock_month_row_1.currency = "GBP"

    mock_month_row_2 = MagicMock()
    prev_month = now_utc.replace(day=1) - timedelta(days=1)
    mock_month_row_2.billing_month = prev_month.strftime("%Y-%m")
    mock_month_row_2.monthly_cost = 800.0
    mock_month_row_2.currency = "GBP"

    # Setup daily query mock results
    mock_daily_row_1 = MagicMock()
    mock_daily_row_1.usage_date = now_utc.date()
    mock_daily_row_1.service_description = "Cloud Run"
    mock_daily_row_1.daily_cost = 50.0

    mock_daily_row_2 = MagicMock()
    mock_daily_row_2.usage_date = now_utc.date()
    mock_daily_row_2.service_description = "Gemini API"
    mock_daily_row_2.daily_cost = 150.0

    # Setup explorer query mock results
    mock_exp_row_1 = MagicMock()
    mock_exp_row_1.project_id = "test-project-prod"
    mock_exp_row_1.service_description = "Compute Engine"
    mock_exp_row_1.billing_month = now_utc.strftime("%Y-%m")
    mock_exp_row_1.monthly_cost = 600.0

    # Configure mock query execution side effects
    def query_side_effect(sql):
        mock_job = MagicMock()
        if "project.id as project_id" in sql:
            mock_job.result.return_value = [mock_exp_row_1]
        elif "MAX(usage_start_time)" in sql:
            mock_max_row = MagicMock()
            mock_max_row.max_day = now_utc.day
            mock_job.result.return_value = [mock_max_row]
        elif "FORMAT_TIMESTAMP" in sql:
            mock_job.result.return_value = [mock_month_row_1, mock_month_row_2]
        elif "DATE(usage_start_time)" in sql:
            mock_job.result.return_value = [mock_daily_row_1, mock_daily_row_2]
        else:
            mock_job.result.return_value = []
        return mock_job

    mock_client.query.side_effect = query_side_effect

    # Run the function
    metrics = get_actual_dashboard_metrics()

    # Verifications
    assert metrics["mtdSpend"] == 1000.0
    assert metrics["mtdChange"] == 25.0  # (1000 - 800) / 800 * 100
    assert metrics["zombieWaste"] == 0.0
    assert metrics["zombies"] == []
    mock_list_zombies.assert_not_called()
    assert len(metrics["explorer"]) == 1
    assert metrics["explorer"][0]["project"] == "test-project-prod"
    assert metrics["explorer"][0]["cost"] == 600.0

    # Verify the telemetry-based forecast linear projection
    import calendar

    days_in_month = calendar.monthrange(now_utc.year, now_utc.month)[1]
    expected_forecast = round((1000.0 / now_utc.day) * days_in_month, 2)
    assert metrics["forecast"] == expected_forecast

    # Verify currency was folded into month_query (no separate SELECT DISTINCT currency scan)
    executed_sqls = [call.args[0] for call in mock_client.query.call_args_list]
    assert not any("SELECT DISTINCT currency" in sql for sql in executed_sqls)
    assert any("ANY_VALUE(currency)" in sql for sql in executed_sqls)
    assert metrics["currency"] == "GBP"

    # Verify that explicit client_day and client_month_days are prioritized correctly
    metrics_custom = get_actual_dashboard_metrics(client_day=15, client_month_days=30)
    assert metrics_custom["forecast"] == 2000.0


@patch("finops_agent.app_utils.zombie_tools.list_zombie_resources")
@patch("finops_agent.app_utils.dashboard_data._get_bq_client")
def test_get_actual_dashboard_metrics_with_allowed_projects(mock_get_bq_client, mock_list_zombies):
    """Test get_actual_dashboard_metrics scopes costs to allowed projects without running zombie scans."""
    mock_client = MagicMock()
    mock_get_bq_client.return_value = mock_client

    mock_job = MagicMock()
    mock_job.result.return_value = []
    mock_client.query.return_value = mock_job

    allowed_projects = {"p1"}
    metrics = get_actual_dashboard_metrics(allowed_projects=allowed_projects)

    called_sql = mock_client.query.call_args[0][0]
    assert "project.id IN ('p1')" in called_sql
    assert metrics["zombies"] == []
    assert metrics["zombieWaste"] == 0.0
    mock_list_zombies.assert_not_called()


def test_execute_dashboard_query_evicts_expired_entries():
    """Verify expired dashboard cache entries are evicted while fresh entries remain cached."""
    now = time.time()
    _DASHBOARD_QUERY_CACHE["SELECT expired"] = (now - 10, ["stale"])
    _DASHBOARD_QUERY_CACHE["SELECT fresh"] = (now + 60, ["cached"])

    mock_client = MagicMock()
    result = execute_dashboard_query(mock_client, "SELECT   fresh")

    assert result == ["cached"]
    assert "SELECT expired" not in _DASHBOARD_QUERY_CACHE
    assert "SELECT fresh" in _DASHBOARD_QUERY_CACHE
    mock_client.query.assert_not_called()


@patch("finops_agent.app_utils.zombie_tools.list_zombie_resources")
@patch("finops_agent.app_utils.dashboard_data._get_bq_client")
def test_get_actual_dashboard_metrics_sorts_allowed_projects(mock_get_bq_client, mock_list_zombies):
    """Verify project IN (...) clause is deterministically sorted for stable query cache keys."""
    mock_client = MagicMock()
    mock_get_bq_client.return_value = mock_client

    mock_job = MagicMock()
    mock_job.result.return_value = []
    mock_client.query.return_value = mock_job
    mock_list_zombies.return_value = []

    get_actual_dashboard_metrics(allowed_projects={"z-proj", "a-proj", "m-proj"})

    called_sql = mock_client.query.call_args[0][0]
    assert "project.id IN ('a-proj', 'm-proj', 'z-proj')" in called_sql


@patch("finops_agent.app_utils.zombie_tools.list_zombie_resources")
@patch("finops_agent.app_utils.dashboard_data._get_bq_client")
def test_get_actual_dashboard_metrics_sorts_dates_across_year_boundary(
    mock_get_bq_client, mock_list_zombies
):
    """Verify daily trend dates sort chronologically across December-to-January year boundaries."""
    from datetime import date

    mock_client = MagicMock()
    mock_get_bq_client.return_value = mock_client
    mock_list_zombies.return_value = []

    rows = []
    for d in [date(2027, 1, 2), date(2026, 12, 30), date(2027, 1, 1), date(2026, 12, 31)]:
        r = MagicMock()
        r.usage_date = d
        r.service_description = "Cloud Run"
        r.daily_cost = 10.0
        rows.append(r)

    def query_side_effect(sql):
        mock_job = MagicMock()
        if "DATE(usage_start_time)" in sql:
            mock_job.result.return_value = rows
        else:
            mock_job.result.return_value = []
        return mock_job

    mock_client.query.side_effect = query_side_effect

    metrics = get_actual_dashboard_metrics()
    assert [entry["date"] for entry in metrics["recentSpikes"]] == [
        "2026-12-30",
        "2026-12-31",
        "2027-01-01",
        "2027-01-02",
    ]


@patch("finops_agent.app_utils.zombie_tools.list_zombie_resources")
@patch("finops_agent.app_utils.dashboard_data._get_bq_client")
def test_get_actual_dashboard_metrics_rejects_trailing_newline_project_id(
    mock_get_bq_client, mock_list_zombies
):
    """Verify project ID sanitisation uses fullmatch so trailing newlines are rejected."""
    mock_client = MagicMock()
    mock_get_bq_client.return_value = mock_client
    mock_list_zombies.return_value = []

    mock_job = MagicMock()
    mock_job.result.return_value = []
    mock_client.query.return_value = mock_job

    get_actual_dashboard_metrics(allowed_projects={"good-proj", "bad-proj\n"})

    called_sql = mock_client.query.call_args[0][0]
    assert "project.id IN ('good-proj')" in called_sql


def test_count_statistical_anomalies_and_scoped_projects_count():
    """Verify shared statistical anomaly detector and scopedProjectsCount exposure."""
    from finops_agent.app_utils.dashboard_data import count_statistical_anomalies

    assert count_statistical_anomalies([1.0, 1.0, 1.0, 10.0]) == 0
    assert count_statistical_anomalies([2.0, 2.2, 1.8, 2.3, 1.7, 8.0]) == 1
    assert count_statistical_anomalies([2.0, 2.0, 2.0, 2.0, 2.0, 8.0]) == 1

    with (
        patch("finops_agent.app_utils.zombie_tools.list_zombie_resources", return_value=[]),
        patch("finops_agent.app_utils.dashboard_data._get_bq_client") as mock_get_bq_client,
    ):
        mock_client = MagicMock()
        mock_job = MagicMock()
        mock_job.result.return_value = []
        mock_client.query.return_value = mock_job
        mock_get_bq_client.return_value = mock_client

        metrics = get_actual_dashboard_metrics(allowed_projects={"proj-b", "proj-a"})
        assert metrics["scopedProjectsCount"] == 2
        assert metrics["scopedProjects"] == ["proj-a", "proj-b"]

        empty_metrics = get_actual_dashboard_metrics(allowed_projects=set())
        assert empty_metrics["scopedProjectsCount"] == 0
        assert empty_metrics["scopedProjects"] == []


@patch("finops_agent.app_utils.zombie_tools.list_zombie_resources")
@patch("finops_agent.app_utils.dashboard_data._get_bq_client")
def test_get_actual_dashboard_metrics_skips_zombie_scan_excludes_tax_and_supports_net_basis(
    mock_get_bq_client, mock_list_zombies
):
    """Verify dashboard skips CAI zombie scans, excludes tax/adjustment rows, and supports gross vs net."""
    mock_client = MagicMock()
    mock_get_bq_client.return_value = mock_client
    now_utc = datetime.now(UTC)

    mock_month_row = MagicMock()
    mock_month_row.billing_month = now_utc.strftime("%Y-%m")
    mock_month_row.monthly_cost = 1000.0
    mock_month_row.monthly_net_cost = 850.0
    mock_month_row.currency = "GBP"

    executed_sqls: list[str] = []

    def query_side_effect(sql):
        executed_sqls.append(sql)
        mock_job = MagicMock()
        if "FORMAT_TIMESTAMP" in sql:
            mock_job.result.return_value = [mock_month_row]
        elif "MAX(usage_start_time)" in sql:
            max_row = MagicMock()
            max_row.max_day = now_utc.day
            mock_job.result.return_value = [max_row]
        else:
            mock_job.result.return_value = []
        return mock_job

    mock_client.query.side_effect = query_side_effect

    gross_metrics = get_actual_dashboard_metrics()
    mock_list_zombies.assert_not_called()
    assert gross_metrics["zombies"] == []
    assert gross_metrics["zombieWaste"] == 0.0
    assert len(executed_sqls) == 4
    for sql in executed_sqls:
        assert "cost_type NOT IN ('tax', 'adjustment')" in sql
        assert "export_time >=" in sql
    assert gross_metrics["costBasis"] == "gross"
    assert gross_metrics["mtdSpend"] == 1000.0
    assert gross_metrics["mtdGrossSpend"] == 1000.0
    assert gross_metrics["mtdNetSpend"] == 850.0
    assert gross_metrics["creditsTotal"] == -150.0

    executed_sqls.clear()
    net_metrics = get_actual_dashboard_metrics(cost_basis="net")
    mock_list_zombies.assert_not_called()
    assert any("UNNEST(credits)" in sql for sql in executed_sqls if "DATE(usage_start_time)" in sql)
    assert any(
        "UNNEST(credits)" in sql for sql in executed_sqls if "project.id as project_id" in sql
    )
    assert net_metrics["costBasis"] == "net"
    assert net_metrics["mtdSpend"] == 850.0
    assert net_metrics["mtdGrossSpend"] == 1000.0
    assert net_metrics["mtdNetSpend"] == 850.0
    assert net_metrics["creditsTotal"] == -150.0


@patch("finops_agent.app_utils.dashboard_data._get_bq_client")
def test_get_actual_dashboard_metrics_computes_ai_serverless_share_and_biggest_mover(
    mock_get_bq_client,
):
    """Verify Batch 6 AI & Serverless spend share and DoD biggestMover KPIs."""
    mock_client = MagicMock()
    mock_get_bq_client.return_value = mock_client
    now_utc = datetime.now(UTC)
    ym = now_utc.strftime("%Y-%m")

    month_row = MagicMock()
    month_row.billing_month = ym
    month_row.monthly_cost = 100.0
    month_row.monthly_net_cost = 90.0
    month_row.currency = "GBP"

    d1_ai = MagicMock(
        usage_date=(now_utc - timedelta(days=2)).date(),
        service_description="Vertex AI",
        daily_cost=3.5,
    )
    d1_run = MagicMock(
        usage_date=(now_utc - timedelta(days=2)).date(),
        service_description="Cloud Run",
        daily_cost=1.5,
    )
    d2_ai = MagicMock(
        usage_date=(now_utc - timedelta(days=1)).date(),
        service_description="Vertex AI",
        daily_cost=17.0,
    )
    d2_run = MagicMock(
        usage_date=(now_utc - timedelta(days=1)).date(),
        service_description="Cloud Run",
        daily_cost=2.0,
    )
    # Partial UTC today row should be excluded from DoD Biggest Mover calculation
    d_today_partial = MagicMock(
        usage_date=now_utc.date(),
        service_description="Vertex AI",
        daily_cost=0.5,
    )

    exp_ai = MagicMock(
        project_id="proj-a",
        service_description="Vertex AI",
        billing_month=ym,
        monthly_cost=60.0,
    )
    exp_run = MagicMock(
        project_id="proj-a",
        service_description="Cloud Run",
        billing_month=ym,
        monthly_cost=15.0,
    )
    exp_bq = MagicMock(
        project_id="proj-a",
        service_description="BigQuery",
        billing_month=ym,
        monthly_cost=25.0,
    )

    def query_side_effect(sql):
        mock_job = MagicMock()
        if "FORMAT_TIMESTAMP" in sql and "project.id" not in sql:
            mock_job.result.return_value = [month_row]
        elif "DATE(usage_start_time)" in sql:
            mock_job.result.return_value = [d1_ai, d1_run, d2_ai, d2_run, d_today_partial]
        elif "project.id as project_id" in sql:
            mock_job.result.return_value = [exp_ai, exp_run, exp_bq]
        elif "MAX(usage_start_time)" in sql:
            max_row = MagicMock()
            max_row.max_day = max(now_utc.day, 1)
            mock_job.result.return_value = [max_row]
        else:
            mock_job.result.return_value = []
        return mock_job

    mock_client.query.side_effect = query_side_effect

    metrics = get_actual_dashboard_metrics(cost_basis="gross")
    assert metrics["aiSpend"] == 60.0
    assert metrics["aiSharePct"] == 60.0
    assert metrics["serverlessSpend"] == 15.0
    assert metrics["serverlessSharePct"] == 15.0
    assert metrics["aiServerlessSpend"] == 75.0
    assert metrics["aiServerlessSharePct"] == 75.0
    assert metrics["biggestMover"] is not None
    assert metrics["biggestMover"]["service"] == "Vertex AI"
    assert metrics["biggestMover"]["delta"] == 13.5
    assert metrics["biggestMover"]["direction"] == "up"
    assert metrics["biggestMover"]["window"] == "DoD"

    from finops_agent.app_utils.dashboard_data import (
        _is_ai_service,
        _is_serverless_service,
    )

    assert _is_serverless_service("App Engine") is True
    assert _is_serverless_service("Cloud Run Functions") is True
    assert _is_serverless_service("Cloud Pub/Sub") is True
    assert _is_ai_service("App Engine") is False


@patch("finops_agent.app_utils.dashboard_data._get_bq_client")
def test_get_actual_dashboard_metrics_mom_fallback_uses_true_currency_delta(mock_get_bq_client):
    """Verify MoM biggestMover aggregates across projects and reports curr - prev, not total MTD."""
    mock_client = MagicMock()
    mock_get_bq_client.return_value = mock_client
    now_utc = datetime.now(UTC)
    ym = now_utc.strftime("%Y-%m")
    prev_ym = (now_utc.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")

    month_row = MagicMock(
        billing_month=ym,
        monthly_cost=120.0,
        monthly_net_cost=120.0,
        currency="GBP",
    )
    # Vertex AI across 2 projects: curr = 80, prev = 70 -> true MoM delta = +10
    # Tiny service: curr = 0.50, prev = 0.10 -> +400% but only +0.40
    # Cloud Run: curr = 20, prev = 45 -> true MoM delta = -25 (largest |delta|)
    explorer_rows = [
        MagicMock(
            project_id="proj-a",
            service_description="Vertex AI",
            billing_month=ym,
            monthly_cost=50.0,
        ),
        MagicMock(
            project_id="proj-a",
            service_description="Vertex AI",
            billing_month=prev_ym,
            monthly_cost=45.0,
        ),
        MagicMock(
            project_id="proj-b",
            service_description="Vertex AI",
            billing_month=ym,
            monthly_cost=30.0,
        ),
        MagicMock(
            project_id="proj-b",
            service_description="Vertex AI",
            billing_month=prev_ym,
            monthly_cost=25.0,
        ),
        MagicMock(
            project_id="proj-a",
            service_description="Secret Manager",
            billing_month=ym,
            monthly_cost=0.5,
        ),
        MagicMock(
            project_id="proj-a",
            service_description="Secret Manager",
            billing_month=prev_ym,
            monthly_cost=0.1,
        ),
        MagicMock(
            project_id="proj-a",
            service_description="Cloud Run",
            billing_month=ym,
            monthly_cost=20.0,
        ),
        MagicMock(
            project_id="proj-a",
            service_description="Cloud Run",
            billing_month=prev_ym,
            monthly_cost=45.0,
        ),
    ]

    def query_side_effect(sql):
        mock_job = MagicMock()
        if "FORMAT_TIMESTAMP" in sql and "project.id" not in sql:
            mock_job.result.return_value = [month_row]
        elif "project.id as project_id" in sql:
            mock_job.result.return_value = explorer_rows
        elif "MAX(usage_start_time)" in sql:
            mock_job.result.return_value = [MagicMock(max_day=max(now_utc.day, 1))]
        else:
            # Fewer than 2 daily rows forces MoM fallback
            mock_job.result.return_value = []
        return mock_job

    mock_client.query.side_effect = query_side_effect

    metrics = get_actual_dashboard_metrics(cost_basis="gross")
    mover = metrics["biggestMover"]
    assert mover is not None
    assert mover["window"] == "MoM"
    assert mover["service"] == "Cloud Run"
    assert mover["delta"] == -25.0
    assert mover["deltaPct"] == round((-25.0 / 45.0) * 100.0, 1)
    assert mover["direction"] == "down"


@patch("finops_agent.app_utils.dashboard_data._get_bq_client")
def test_get_actual_dashboard_metrics_clamps_negative_net_forecast_and_tiny_mtd(
    mock_get_bq_client,
):
    """Verify net credit rounding slightly below zero clamps forecast to 0.0 and tiny MTD to 0.0."""
    mock_client = MagicMock()
    mock_get_bq_client.return_value = mock_client
    now_utc = datetime.now(UTC)
    ym = now_utc.strftime("%Y-%m")

    month_row = MagicMock(
        billing_month=ym,
        monthly_cost=73.73,
        monthly_net_cost=-0.006,
        currency="GBP",
    )

    def query_side_effect(sql):
        mock_job = MagicMock()
        if "FORMAT_TIMESTAMP" in sql and "project.id" not in sql:
            mock_job.result.return_value = [month_row]
        else:
            mock_job.result.return_value = []
        return mock_job

    mock_client.query.side_effect = query_side_effect

    metrics = get_actual_dashboard_metrics(cost_basis="net", client_day=21, client_month_days=31)
    assert metrics["mtdSpend"] == 0.0
    assert str(metrics["mtdSpend"]) == "0.0"
    assert metrics["mtdNetSpend"] == 0.0
    assert str(metrics["mtdNetSpend"]) == "0.0"
    assert metrics["forecast"] == 0.0
