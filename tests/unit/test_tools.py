"""
Description: Unit tests for custom database tools.
Why: Validates that SQL query rewriting, caching, and project row-level security scoping filters prevent data leaks.
How: Sets up fixtures to mock BigQuery client executions and asserts query wrapping under various ALLOWED_PROJECTS_VAR scopes.
"""

from unittest.mock import MagicMock, patch

import pytest
from finops_agent.app_utils.context import ALLOWED_PROJECTS_VAR
from finops_agent.app_utils.tools import (
    execute_cached_bigquery_sql,
    get_precomputed_spend_analysis,
    get_today_top_services_and_usage,
    investigate_today_service_logs,
)


@pytest.fixture
def mock_settings():
    with patch("finops_agent.app_utils.tools.settings") as mock_set:
        mock_set.google_cloud_billing_project = "billing-proj"
        mock_set.billing_export_dataset = "billing_dataset"
        mock_set.google_cloud_billing_account = "123456-7890AB-CDEF01"
        mock_set.spend_analysis_daily_cost_threshold = 0.5
        yield mock_set


@pytest.fixture
def mock_bq_client():
    with patch("finops_agent.app_utils.tools._get_bq_client") as mock_get_client:
        client = MagicMock()
        mock_job = MagicMock()
        client.query.return_value = mock_job
        mock_job.result.return_value = []
        mock_get_client.return_value = client
        yield client


@pytest.fixture
def mock_context():
    ctx = MagicMock()
    ctx.user_id = None
    ctx.state = {}
    return ctx


def test_execute_cached_bigquery_sql_no_restriction(mock_bq_client, mock_settings, mock_context):
    """Test that query is not modified when ALLOWED_PROJECTS_VAR is None (no restriction)."""
    token = ALLOWED_PROJECTS_VAR.set(None)
    try:
        mock_bq_client.query.return_value.result.return_value = [{"col1": "val1"}]
        sql = "SELECT * FROM `billing-proj.billing_dataset.gcp_billing_export_v1_123456_7890AB_CDEF01`"
        res = execute_cached_bigquery_sql(sql, mock_context)
        assert res == [{"col1": "val1"}]
        mock_bq_client.query.assert_called_once_with(sql)
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)


def test_execute_cached_bigquery_sql_with_restriction(mock_bq_client, mock_settings, mock_context):
    """Test that query is rewritten to restrict projects to the user's allowed list."""
    token = ALLOWED_PROJECTS_VAR.set({"allowed-project-1", "allowed-project-2"})
    try:
        mock_bq_client.query.return_value.result.return_value = [{"col1": "val1"}]
        sql = "SELECT * FROM `billing-proj.billing_dataset.gcp_billing_export_v1_123456_7890AB_CDEF01` WHERE cost > 0"
        res = execute_cached_bigquery_sql(sql, mock_context)
        assert res == [{"col1": "val1"}]

        called_sql = mock_bq_client.query.call_args[0][0]
        assert "project.id IN (" in called_sql
        assert "'allowed-project-1'" in called_sql
        assert "'allowed-project-2'" in called_sql
        assert "gcp_billing_export_v1_123456_7890AB_CDEF01" in called_sql
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)


def test_execute_cached_bigquery_sql_empty_allowed_projects(
    mock_bq_client, mock_settings, mock_context
):
    """Test that query is rewritten to return 0 rows (LIMIT 0) when user has no allowed projects."""
    token = ALLOWED_PROJECTS_VAR.set(set())
    try:
        mock_bq_client.query.return_value.result.return_value = []
        sql = "SELECT * FROM `billing-proj.billing_dataset.gcp_billing_export_v1_123456_7890AB_CDEF01`"
        res = execute_cached_bigquery_sql(sql, mock_context)
        assert res == []
        called_sql = mock_bq_client.query.call_args[0][0]
        assert "LIMIT 0" in called_sql
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)


def test_execute_cached_bigquery_sql_agent_vs_user_visibility(
    mock_bq_client, mock_settings, mock_context
):
    """Test when agent can see more projects than the user (database contains other projects).

    The query must be forced to only search user's allowed projects, preventing the agent from
    accessing other projects' data even if the agent is querying the whole dataset.
    """
    token = ALLOWED_PROJECTS_VAR.set({"allowed-project-1"})
    try:
        mock_bq_client.query.return_value.result.return_value = []
        # Agent tries to run a query listing cost for all projects (e.g. GROUP BY project.id)
        sql = "SELECT project.id, SUM(cost) FROM `billing-proj.billing_dataset.gcp_billing_export_v1_123456_7890AB_CDEF01` GROUP BY project.id"
        execute_cached_bigquery_sql(sql, mock_context)

        called_sql = mock_bq_client.query.call_args[0][0]
        # The query must be rewritten to wrap the table in a subquery that filters by allowed-project-1
        assert "project.id IN ('allowed-project-1')" in called_sql
        assert "'secret-project-1'" not in called_sql
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)


@patch("finops_agent.app_utils.project_discovery.get_user_accessible_projects")
def test_execute_cached_bigquery_sql_dynamic_resolution(
    mock_get_projects, mock_bq_client, mock_settings
):
    """Test that query is rewritten using dynamically resolved allowed projects from user_id in the context."""
    mock_get_projects.return_value = {"allowed-project-1"}

    mock_context = MagicMock()
    mock_context.user_id = "user@example.com"
    mock_context.state = {}

    mock_bq_client.query.return_value.result.return_value = []
    sql = "SELECT * FROM `billing-proj.billing_dataset.gcp_billing_export_v1_123456_7890AB_CDEF01`"

    execute_cached_bigquery_sql(sql, mock_context)

    mock_get_projects.assert_called_once_with("user@example.com")
    called_sql = mock_bq_client.query.call_args[0][0]
    assert "project.id IN ('allowed-project-1')" in called_sql


def test_execute_cached_bigquery_sql_session_caching(mock_bq_client, mock_settings, mock_context):
    """Verify that execute_cached_bigquery_sql caches query results in session state and skips BQ on subsequent runs."""
    token = ALLOWED_PROJECTS_VAR.set(None)
    try:
        sql = "SELECT SUM(cost) FROM `billing-proj.billing_dataset.gcp_billing_export_v1_123456_7890AB_CDEF01`"

        # Configure BQ client to return different rows on subsequent calls to detect bypass
        mock_bq_client.query.return_value.result.side_effect = [
            [{"cost": 100.0}],
            [{"cost": 200.0}],
        ]

        # 1. First execution: Cache Miss -> should query BigQuery
        res1 = execute_cached_bigquery_sql(sql, mock_context)
        assert res1 == [{"cost": 100.0}]
        assert mock_bq_client.query.call_count == 1

        # 2. Second execution with same SQL: Cache Hit -> should return cached result, call_count remains 1
        res2 = execute_cached_bigquery_sql(sql, mock_context)
        assert res2 == [{"cost": 100.0}]
        assert mock_bq_client.query.call_count == 1
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)


def test_execute_cached_bigquery_sql_filter_pushdown(mock_bq_client, mock_settings, mock_context):
    """Verify that temporal and partition filters are parsed from the outer query and pushed down into the scoping subquery."""
    token = ALLOWED_PROJECTS_VAR.set({"allowed-project-1"})
    try:
        mock_bq_client.query.return_value.result.return_value = []
        sql = (
            "SELECT service.description, SUM(cost) "
            "FROM `billing-proj.billing_dataset.gcp_billing_export_v1_123456_7890AB_CDEF01` "
            "WHERE export_time >= TIMESTAMP(DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)) "
            "AND usage_start_time >= TIMESTAMP('2026-07-01') "
            "GROUP BY 1"
        )
        execute_cached_bigquery_sql(sql, mock_context)

        called_sql = mock_bq_client.query.call_args[0][0]

        # Check that the subquery standard table contains BOTH project scoping and the pushed-down date filters
        assert (
            "WHERE project.id IN ('allowed-project-1') AND export_time >= TIMESTAMP(DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)) AND usage_start_time >= TIMESTAMP('2026-07-01')"
            in called_sql
        )
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)


def test_execute_cached_bigquery_sql_targeted_scoping(mock_bq_client, mock_settings, mock_context):
    """Verify that explicit project filters in the SQL are intersected with allowed_projects to narrow the scoping filter."""
    token = ALLOWED_PROJECTS_VAR.set(
        {"allowed-project-1", "allowed-project-2", "allowed-project-3"}
    )
    try:
        mock_bq_client.query.return_value.result.return_value = []

        # Scenario 1: Query specifies a single project that the user has access to
        sql1 = (
            "SELECT service.description, SUM(cost) "
            "FROM `billing-proj.billing_dataset.gcp_billing_export_v1_123456_7890AB_CDEF01` "
            "WHERE project.id = 'allowed-project-2' "
            "GROUP BY 1"
        )
        execute_cached_bigquery_sql(sql1, mock_context)
        called_sql1 = mock_bq_client.query.call_args[0][0]
        # Should only scope to allowed-project-2 (intersection of {1,2,3} and {2})
        assert "project.id IN ('allowed-project-2')" in called_sql1
        assert "allowed-project-1" not in called_sql1

        # Scenario 2: Query specifies a project that the user does NOT have access to
        mock_bq_client.query.reset_mock()
        sql2 = (
            "SELECT service.description, SUM(cost) "
            "FROM `billing-proj.billing_dataset.gcp_billing_export_v1_123456_7890AB_CDEF01` "
            "WHERE project.id = 'unauthorized-project' "
            "GROUP BY 1"
        )
        execute_cached_bigquery_sql(sql2, mock_context)
        called_sql2 = mock_bq_client.query.call_args[0][0]
        # Intersection is empty, should rewrite to LIMIT 0
        assert "LIMIT 0" in called_sql2
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)


def test_execute_cached_bigquery_sql_dynamic_routing(mock_bq_client, mock_settings, mock_context):
    """Verify that queries targeting the resource table are routed to the standard table if no resource properties are referenced."""
    token = ALLOWED_PROJECTS_VAR.set({"allowed-project-1"})
    try:
        mock_bq_client.query.return_value.result.return_value = []
        sql = (
            "SELECT MIN(DATE(usage_start_time)) "
            "FROM `billing-proj.billing_dataset.gcp_billing_export_resource_v1_123456_7890AB_CDEF01`"
        )
        execute_cached_bigquery_sql(sql, mock_context)
        called_sql = mock_bq_client.query.call_args[0][0]
        # Should have routed to the standard table instead of the resource table
        assert "gcp_billing_export_v1_123456_7890AB_CDEF01" in called_sql
        assert "gcp_billing_export_resource_v1" not in called_sql
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)


def test_execute_cached_bigquery_sql_defensive_temporal(
    mock_bq_client, mock_settings, mock_context
):
    """Verify that a default 90-day partition filter on export_time is defensively injected if no date filters are present."""
    token = ALLOWED_PROJECTS_VAR.set({"allowed-project-1"})
    try:
        mock_bq_client.query.return_value.result.return_value = []
        sql = (
            "SELECT project.id, SUM(cost) "
            "FROM `billing-proj.billing_dataset.gcp_billing_export_v1_123456_7890AB_CDEF01` "
            "GROUP BY 1"
        )
        execute_cached_bigquery_sql(sql, mock_context)
        called_sql = mock_bq_client.query.call_args[0][0]
        # Should have injected the 90-day export_time filter defensively into the subquery
        assert "export_time >= TIMESTAMP(DATE_SUB(CURRENT_DATE(), INTERVAL 90 DAY))" in called_sql
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)


def test_get_precomputed_spend_analysis_defaults(mock_bq_client, mock_settings, mock_context):
    """Verify that get_precomputed_spend_analysis generates 30/60 day intervals by default."""
    token = ALLOWED_PROJECTS_VAR.set(None)
    try:
        res = get_precomputed_spend_analysis(tool_context=mock_context)
        assert res["mtdChange"] == 100.0
        assert mock_bq_client.query.call_count == 3

        calls = [arg[0][0] for arg in mock_bq_client.query.call_args_list]
        # Daily service costs query
        assert "INTERVAL 30 DAY" in calls[0]
        # Period/MTD SKU spend query (uses days * 2 = 60)
        assert "INTERVAL 60 DAY" in calls[1]
        # Waste query
        assert "INTERVAL 30 DAY" in calls[2]
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)


def test_get_precomputed_spend_analysis_aligns_mtd_and_anomalies(
    mock_bq_client, mock_settings, mock_context
):
    """Verify UTC calendar-MTD, lookback floor when days < today.day, apples-to-apples PoP mtdChange,
    telemetry-day forecast denominator, and ISO dates (with frozen mid-month UTC clock)."""
    import datetime as dt

    token = ALLOWED_PROJECTS_VAR.set(None)
    fixed_now = dt.datetime(2026, 5, 15, 12, 0, 0, tzinfo=dt.UTC)
    month_start = dt.date(2026, 5, 1)
    prev_month_day = dt.date(2026, 4, 26)
    days_in_month = 31

    daily_rows = [
        {
            "usage_date": prev_month_day.isoformat(),
            "service_description": "Gemini API",
            "daily_cost": 10.0,
        },
        {
            "usage_date": month_start.isoformat(),
            "service_description": "Gemini API",
            "daily_cost": 5.0,
        },
    ]
    period_rows = [
        {
            "is_current_period": True,
            "project_id": "proj-a",
            "service_description": "Gemini API",
            "sku_description": "Tokens",
            "period_cost": 15.0,
            "currency": "GBP",
        },
        {
            "is_current_period": False,
            "project_id": "proj-a",
            "service_description": "Gemini API",
            "sku_description": "Tokens",
            "period_cost": 10.0,
            "currency": "GBP",
        },
    ]
    seen_sql: list[str] = []

    def query_side_effect(sql):
        seen_sql.append(sql)
        mock_job = MagicMock()
        if "DATE(usage_start_time)" in sql:
            mock_job.result.return_value = daily_rows
        elif "is_current_period" in sql:
            mock_job.result.return_value = period_rows
        else:
            mock_job.result.return_value = []
        return mock_job

    mock_bq_client.query.side_effect = query_side_effect

    class _FrozenDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    try:
        with patch("finops_agent.app_utils.tools.datetime", _FrozenDateTime):
            res = get_precomputed_spend_analysis(days=30, tool_context=mock_context)
            assert res["mtdSpend"] == 5.0
            assert res["periodSpend"] == 15.0
            # Apples-to-apples from res2: curr_period_spend (15.0) vs prev_spend (10.0) => +50.0%
            assert res["mtdChange"] == 50.0
            # Latest current-month telemetry day is month_start (day=1)
            assert res["forecast"] == round((5.0 / 1) * days_in_month, 2)
            assert res["anomaliesCount"] == 0
            assert [s["date"] for s in res["recentSpikes"]] == [
                prev_month_day.isoformat(),
                month_start.isoformat(),
            ]
            # Verify days=7 on May 15 still scans back 15 days to month_start for full MTD
            seen_sql.clear()
            short_res = get_precomputed_spend_analysis(days=7, tool_context=mock_context)
            assert "INTERVAL 15 DAY" in seen_sql[0]
            assert short_res["mtdSpend"] == 5.0
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)


def test_get_precomputed_spend_analysis_includes_low_spend_days_in_anomaly_baseline(
    mock_bq_client, mock_settings, mock_context
):
    """Low-spend days (<= 0.50) must pass q1's 0.01 SQL floor and feed count_statistical_anomalies."""
    import datetime

    token = ALLOWED_PROJECTS_VAR.set(None)
    today = datetime.datetime.now(datetime.UTC).date()
    daily_rows = [
        {
            "usage_date": (today - datetime.timedelta(days=5 - idx)).isoformat(),
            "service_description": "Artifact Registry",
            "daily_cost": cost,
        }
        for idx, cost in enumerate([0.10, 0.12, 0.08, 0.13, 0.07, 2.00])
    ]
    seen_sql: list[str] = []

    def query_side_effect(sql):
        seen_sql.append(sql)
        mock_job = MagicMock()
        if "DATE(usage_start_time)" in sql:
            mock_job.result.return_value = daily_rows
        else:
            mock_job.result.return_value = []
        return mock_job

    mock_bq_client.query.side_effect = query_side_effect
    try:
        res = get_precomputed_spend_analysis(days=30, tool_context=mock_context)
        assert "HAVING gross_daily_cost > 0.01 OR ABS(net_daily_cost) > 0.01" in seen_sql[0]
        assert len(res["recentSpikes"]) == 1
        assert res["anomaliesCount"] == 1
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)


def test_get_today_top_services_and_usage(mock_bq_client, mock_settings, mock_context):
    """Verify that get_today_top_services_and_usage queries INFORMATION_SCHEMA and updates state['today_top_services']."""
    token = ALLOWED_PROJECTS_VAR.set(None)
    try:
        mock_bq_client.query.return_value.result.return_value = [
            {
                "project_id": "test-project",
                "tb_billed": 0.5,
                "estimated_cost_usd": 3.12,
                "query_count": 5,
            }
        ]
        res = get_today_top_services_and_usage(tool_context=mock_context)
        assert "top_services" in res
        assert len(res["top_services"]) > 0
        assert mock_context.state["today_top_services"] == res["top_services"]
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)


def test_investigate_today_service_logs_with_blackboard(mock_context):
    """Verify that investigate_today_service_logs reads today_top_services from state if target_services is omitted."""
    mock_context.state["today_top_services"] = [
        {"service_name": "BigQuery", "gcp_service_id": "bigquery.googleapis.com"},
        {"service_name": "Vertex AI", "gcp_service_id": "aiplatform.googleapis.com"},
    ]
    with patch("google.auth.default", return_value=(MagicMock(), "test-proj")):
        with patch("google.cloud.logging.Client") as mock_logging:
            mock_client_inst = MagicMock()
            mock_client_inst.list_entries.return_value = []
            mock_logging.return_value = mock_client_inst

            res = investigate_today_service_logs(tool_context=mock_context)
            assert res["target_services"] == ["BigQuery", "Vertex AI"]
            assert "bigquery.googleapis.com" in res["log_filter"]
            assert "aiplatform.googleapis.com" in res["log_filter"]


def test_investigate_today_service_logs_detects_operational_anomaly(mock_context):
    """Verify that investigate_today_service_logs sets today_operational_anomaly when error log entries are returned."""
    mock_context.state["today_top_services"] = [
        {"service_name": "Cloud Run", "gcp_service_id": "run.googleapis.com"}
    ]

    mock_entry = MagicMock()
    mock_entry.severity = "ERROR"
    mock_entry.payload = {
        "serviceName": "run.googleapis.com",
        "methodName": "CreateRevision",
        "status": {"code": 13, "message": "Internal error scaling instances"},
        "authenticationInfo": {"principalEmail": "service-acc@proj.iam.gserviceaccount.com"},
    }

    with patch("google.auth.default", return_value=(MagicMock(), "test-proj")):
        with patch("google.cloud.logging.Client") as mock_logging:
            mock_client_inst = MagicMock()
            mock_client_inst.list_entries.return_value = [mock_entry]
            mock_logging.return_value = mock_client_inst

            res = investigate_today_service_logs(tool_context=mock_context)
            assert res["has_operational_anomaly"] is True
            assert res["error_count"] == 1
            assert mock_context.state["today_operational_anomaly"] is True
            assert len(mock_context.state["anomaly_details"]) == 1


def test_in_memory_bq_cache_evicts_lru_sessions(mock_settings, mock_bq_client):
    """Verify _IN_MEMORY_BQ_CACHE enforces MAX_IN_MEMORY_BQ_SESSIONS with LRU eviction."""
    from finops_agent.app_utils import tools

    tools._IN_MEMORY_BQ_CACHE.clear()
    try:
        with patch.object(tools, "MAX_IN_MEMORY_BQ_SESSIONS", 2):
            for sid in ("sess-1", "sess-2"):
                ctx = MagicMock()
                ctx.session.id = sid
                ctx.state = {"allowed_projects": ["proj-a"]}
                execute_cached_bigquery_sql("SELECT 1", ctx)

            # Touch sess-1 so sess-2 becomes the least-recently-used session
            ctx1 = MagicMock()
            ctx1.session.id = "sess-1"
            ctx1.state = {"allowed_projects": ["proj-a"]}
            execute_cached_bigquery_sql("SELECT 1", ctx1)

            ctx3 = MagicMock()
            ctx3.session.id = "sess-3"
            ctx3.state = {"allowed_projects": ["proj-a"]}
            execute_cached_bigquery_sql("SELECT 1", ctx3)

            assert "sess-2" not in tools._IN_MEMORY_BQ_CACHE
            assert set(tools._IN_MEMORY_BQ_CACHE.keys()) == {"sess-1", "sess-3"}

        # Verify MAX_QUERIES_PER_SESSION LRU eviction within a single session
        tools._IN_MEMORY_BQ_CACHE.clear()
        with patch.object(tools, "MAX_QUERIES_PER_SESSION", 2):
            ctx = MagicMock()
            ctx.session.id = "sess-q"
            ctx.state = {"allowed_projects": ["proj-a"]}
            execute_cached_bigquery_sql("SELECT 1", ctx)
            execute_cached_bigquery_sql("SELECT 2", ctx)
            execute_cached_bigquery_sql("SELECT 1", ctx)  # refresh SELECT 1
            execute_cached_bigquery_sql("SELECT 3", ctx)  # evicts SELECT 2

            cached_queries = list(tools._IN_MEMORY_BQ_CACHE["sess-q"].keys())
            assert len(cached_queries) == 2
            assert any("SELECT 1" in q for q in cached_queries)
            assert any("SELECT 3" in q for q in cached_queries)
            assert not any("SELECT 2" in q for q in cached_queries)
    finally:
        tools._IN_MEMORY_BQ_CACHE.clear()


def test_get_precomputed_root_cause_export_time_buffer_and_excludes_tax(
    mock_bq_client, mock_settings, mock_context
):
    """Verify get_precomputed_root_cause uses a +2 day export_time buffer and excludes tax/adjustment."""
    from finops_agent.app_utils.tools import get_precomputed_root_cause

    token = ALLOWED_PROJECTS_VAR.set({"proj-a"})
    try:
        mock_bq_client.query.return_value.result.return_value = []
        get_precomputed_root_cause("2026-12-19", mock_context)
        called_sql = mock_bq_client.query.call_args[0][0]
        assert "export_time < TIMESTAMP_ADD(TIMESTAMP('2026-12-19'), INTERVAL 3 DAY)" in called_sql
        assert (
            "usage_start_time < TIMESTAMP_ADD(TIMESTAMP('2026-12-19'), INTERVAL 1 DAY)"
            in called_sql
        )
        assert "cost_type NOT IN ('tax', 'adjustment')" in called_sql
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)


def test_get_today_top_services_uses_dynamic_top_spend_projects(
    mock_bq_client, mock_settings, mock_context
):
    """Verify Monitoring and Audit Log probes target top 7-day spend projects rather than name heuristics."""
    mock_context.state["allowed_projects"] = ["alpha-billing", "beta-ai", "gamma-idle"]
    seen_sqls: list[str] = []

    def query_side_effect(sql):
        seen_sqls.append(sql)
        mock_job = MagicMock()
        if "INFORMATION_SCHEMA.JOBS_BY_PROJECT" in sql:
            mock_job.result.return_value = []
        elif "usage_start_time >= TIMESTAMP(CURRENT_DATE())" in sql:
            mock_job.result.return_value = []
        elif "INTERVAL 7 DAY" in sql:
            mock_job.result.return_value = [{"project_id": "beta-ai", "total_cost": 120.0}]
        else:
            mock_job.result.return_value = []
        return mock_job

    mock_bq_client.query.side_effect = query_side_effect

    mock_ts = MagicMock()
    mock_ts.resource.labels = {"service": "generativelanguage.googleapis.com"}
    mock_ts.metric.labels = {}
    mock_point = MagicMock()
    mock_point.value.int64_value = 17
    mock_ts.points = [mock_point]

    mock_mon_client = MagicMock()
    mock_mon_client.list_time_series.return_value = [mock_ts]

    mock_log_entry = MagicMock()
    mock_log_entry.to_api_repr.return_value = {
        "protoPayload": {"serviceName": "aiplatform.googleapis.com"}
    }
    mock_log_client = MagicMock()
    mock_log_client.list_entries.return_value = iter([mock_log_entry])

    with (
        patch("google.auth.default", return_value=(MagicMock(), "billing-proj")),
        patch("google.cloud.monitoring_v3.MetricServiceClient", return_value=mock_mon_client),
        patch("google.cloud.logging.Client", return_value=mock_log_client),
    ):
        res = get_today_top_services_and_usage(tool_context=mock_context, force_refresh=True)

    today_queries = [s for s in seen_sqls if "usage_start_time >= TIMESTAMP(CURRENT_DATE())" in s]
    assert today_queries and "export_time >= TIMESTAMP(CURRENT_DATE())" in today_queries[0]
    assert "cost_type NOT IN ('tax', 'adjustment')" in today_queries[0]

    mon_projects = [
        c.kwargs["request"]["name"] for c in mock_mon_client.list_time_series.call_args_list
    ]
    assert "projects/beta-ai" in mon_projects
    assert "projects/gamma-idle" not in mon_projects

    log_resources = [
        r for c in mock_log_client.list_entries.call_args_list for r in c.kwargs["resource_names"]
    ]
    assert "projects/beta-ai" in log_resources
    assert "projects/gamma-idle" not in log_resources

    audit_items = [s for s in res["top_services"] if s.get("source") == "RealTimeCloudLogging"]
    assert any(item["project_id"] == "beta-ai" for item in audit_items)


def test_investigate_today_service_logs_scoped_projects_monitoring_and_disclosure(mock_context):
    """Verify log investigation scopes to spiking projects, enforces allowed_projects, uses Monitoring, and discloses disabled Data Access logs."""
    mock_context.state["allowed_projects"] = ["proj-spike", "proj-noisy-1", "proj-noisy-2"]
    mock_context.state["today_top_services"] = [
        {
            "service_name": "Gemini API",
            "gcp_service_id": "generativelanguage.googleapis.com",
            "project_id": "proj-spike",
        }
    ]

    mock_ts = MagicMock()
    mock_ts.resource.labels = {"service": "generativelanguage.googleapis.com"}
    mock_ts.metric.labels = {
        "method": "GenerateContent",
        "response_code_class": "2xx",
    }
    mock_point = MagicMock()
    mock_point.value.int64_value = 42
    mock_ts.points = [mock_point]

    mock_mon_client = MagicMock()
    mock_mon_client.list_time_series.return_value = [mock_ts]

    mock_log_client = MagicMock()
    mock_log_client.list_entries.return_value = []

    with (
        patch("google.auth.default", return_value=(MagicMock(), "billing-proj")),
        patch("google.cloud.monitoring_v3.MetricServiceClient", return_value=mock_mon_client),
        patch("google.cloud.logging.Client", return_value=mock_log_client),
    ):
        res = investigate_today_service_logs(tool_context=mock_context)

        assert res["target_projects"] == ["proj-spike"]
        log_resources = [
            r
            for c in mock_log_client.list_entries.call_args_list
            for r in c.kwargs["resource_names"]
        ]
        assert log_resources == ["projects/proj-spike"]
        assert res["data_access_logs_status"] == "no_entries_may_be_disabled"
        assert "Data Access" in res["data_access_disclosure"]
        assert "serviceruntime" in res["data_access_disclosure"]
        assert any(m["request_count"] == 42 for m in res["monitoring_api_metrics"])

        # Explicit target_projects must intersect with allowed_projects (no unauthorised leaks)
        mock_log_client.list_entries.reset_mock()
        res_explicit = investigate_today_service_logs(
            target_services=["Gemini API"],
            target_projects=["proj-spike", "proj-unauthorised"],
            tool_context=mock_context,
        )
        assert res_explicit["target_projects"] == ["proj-spike"]
        explicit_resources = [
            r
            for c in mock_log_client.list_entries.call_args_list
            for r in c.kwargs["resource_names"]
        ]
        assert explicit_resources == ["projects/proj-spike"]


def test_get_precomputed_spend_analysis_excludes_tax_and_supports_net_basis(
    mock_bq_client, mock_settings, mock_context
):
    """Verify spend analysis excludes tax/adjustment rows and supports gross vs net (after credits) basis."""
    import datetime as dt

    token = ALLOWED_PROJECTS_VAR.set(None)
    today = dt.datetime.now(dt.UTC).date()
    daily_rows = [
        {
            "usage_date": today.isoformat(),
            "service_description": "Gemini API",
            "daily_cost": 100.0,
            "gross_daily_cost": 100.0,
            "net_daily_cost": 80.0,
        }
    ]
    net_daily_rows = [
        {
            "usage_date": today.isoformat(),
            "service_description": "Gemini API",
            "daily_cost": 80.0,
            "gross_daily_cost": 100.0,
            "net_daily_cost": 80.0,
        }
    ]
    period_rows = [
        {
            "is_current_period": True,
            "project_id": "proj-a",
            "service_description": "Gemini API",
            "sku_description": "Tokens",
            "period_cost": 100.0,
            "currency": "GBP",
        }
    ]
    net_period_rows = [
        {
            "is_current_period": True,
            "project_id": "proj-a",
            "service_description": "Gemini API",
            "sku_description": "Tokens",
            "period_cost": 80.0,
            "currency": "GBP",
        }
    ]
    seen_sql: list[str] = []

    def query_side_effect(sql):
        seen_sql.append(sql)
        mock_job = MagicMock()
        is_net_query = "UNNEST(credits)" in sql
        if "DATE(usage_start_time)" in sql:
            mock_job.result.return_value = (
                net_daily_rows if "UNNEST(credits) AS c), 0))) as daily_cost" in sql else daily_rows
            )
        elif "is_current_period" in sql:
            mock_job.result.return_value = net_period_rows if is_net_query else period_rows
        else:
            mock_job.result.return_value = []
        return mock_job

    mock_bq_client.query.side_effect = query_side_effect
    try:
        gross_res = get_precomputed_spend_analysis(days=30, tool_context=mock_context)
        assert len(seen_sql) == 3
        for sql in seen_sql:
            assert "cost_type NOT IN ('tax', 'adjustment')" in sql
        assert gross_res["costBasis"] == "gross"
        assert gross_res["mtdSpend"] == 100.0
        assert gross_res["mtdGrossSpend"] == 100.0
        assert gross_res["mtdNetSpend"] == 80.0
        assert gross_res["creditsTotal"] == -20.0
        assert "precomputed_spend_analysis_30_gross" in mock_context.state

        seen_sql.clear()
        net_res = get_precomputed_spend_analysis(
            days=30, cost_basis="net", tool_context=mock_context
        )
        assert len(seen_sql) == 3
        for sql in seen_sql:
            assert "cost_type NOT IN ('tax', 'adjustment')" in sql
            assert "UNNEST(credits)" in sql
        assert net_res["costBasis"] == "net"
        assert net_res["mtdSpend"] == 80.0
        assert net_res["mtdGrossSpend"] == 100.0
        assert net_res["mtdNetSpend"] == 80.0
        assert net_res["creditsTotal"] == -20.0
        assert "precomputed_spend_analysis_30_net" in mock_context.state
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)


def test_get_precomputed_spend_analysis_preserves_zero_net_rows(
    mock_bq_client, mock_settings, mock_context
):
    """H2 regression: q1 HAVING keeps 100%-credited net-zero days via gross_daily_cost / ABS(net_daily_cost)."""
    token = ALLOWED_PROJECTS_VAR.set(None)
    seen_sql: list[str] = []

    def capture(sql):
        seen_sql.append(sql)
        job = MagicMock()
        job.result.return_value = []
        return job

    mock_bq_client.query.side_effect = capture
    try:
        get_precomputed_spend_analysis(days=30, cost_basis="net", tool_context=mock_context)
        assert "HAVING gross_daily_cost > 0.01 OR ABS(net_daily_cost) > 0.01" in seen_sql[0]
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)


def test_execute_cached_bigquery_sql_allows_none_tool_context(mock_bq_client):
    """Verify execute_cached_bigquery_sql works safely when tool_context is None."""
    mock_job = MagicMock()
    mock_job.result.return_value = []
    mock_bq_client.query.return_value = mock_job
    token = ALLOWED_PROJECTS_VAR.set(["proj-a"])
    try:
        rows = execute_cached_bigquery_sql("SELECT 1 WHERE export_time >= TIMESTAMP('2026-12-01')")
        assert rows == []
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)
