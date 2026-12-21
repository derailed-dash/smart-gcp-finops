"""
Description: Unit tests for Batch 2 SKU, hourly, label, and historical telemetry forensics tools.
Why: Validates domain classification, historical Monitoring/Audit Log window queries,
     get_spike_forensics probe dispatch, caching, fail-closed tenant scoping, and
     RootCauseAnalyst tool registration.
"""

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def mock_context():
    ctx = MagicMock()
    ctx.user_id = None
    ctx.state = {"allowed_projects": ["proj-ai", "proj-infra", "proj-a"]}
    return ctx


def test_classify_spend_domain_all_five_categories():
    """Verify spend-domain classification maps services cleanly into the 5 forensic lanes."""
    from finops_agent.app_utils.forensics_tools import classify_spend_domain

    assert classify_spend_domain("Gemini API") == "gemini_ai"
    assert classify_spend_domain("Vertex AI", "Gemini 4 Neon Output Tokens") == "gemini_ai"
    assert classify_spend_domain("Cloud Run") == "serverless"
    assert classify_spend_domain("Cloud Functions") == "serverless"
    assert classify_spend_domain("Pub/Sub") == "serverless"
    assert classify_spend_domain("BigQuery") == "bigquery"
    assert classify_spend_domain("Compute Engine") == "persistent_infra"
    assert classify_spend_domain("Cloud SQL") == "persistent_infra"
    assert classify_spend_domain("Cloud Storage") == "persistent_infra"
    assert classify_spend_domain("Maps Platform") == "external_apis"
    assert classify_spend_domain("Cloud Logging") == "external_apis"
    assert classify_spend_domain("Custom API") == "external_apis"


def test_historical_monitoring_and_audit_log_windows():
    """Verify Monitoring and Audit Log window helpers filter to exact [start, end] UTC bounds."""
    from finops_agent.app_utils.forensics_tools import (
        query_service_audit_logs_window,
        query_service_monitoring_window,
    )

    start_iso = "2026-12-19T13:00:00Z"
    end_iso = "2026-12-19T16:00:00Z"
    expected_start_ts = int(datetime(2026, 12, 19, 13, 0, 0, tzinfo=UTC).timestamp())
    expected_end_ts = int(datetime(2026, 12, 19, 16, 0, 0, tzinfo=UTC).timestamp())

    mock_ts = MagicMock()
    mock_ts.resource.labels = {
        "service": "generativelanguage.googleapis.com",
        "credential_id": "apikey:abc123",
    }
    mock_ts.metric.labels = {
        "method": "GenerateContent",
        "response_code_class": "2xx",
    }
    pt = MagicMock()
    pt.value.int64_value = 45
    mock_ts.points = [pt]

    mock_mon_client = MagicMock()
    mock_mon_client.list_time_series.return_value = [mock_ts]

    mock_log_client = MagicMock()
    mock_log_client.list_entries.return_value = []

    with (
        patch("google.auth.default", return_value=(MagicMock(), "billing-proj")),
        patch("google.cloud.monitoring_v3.MetricServiceClient", return_value=mock_mon_client),
        patch("google.cloud.logging.Client", return_value=mock_log_client),
    ):
        mon_metrics = query_service_monitoring_window(
            service_ids=["generativelanguage.googleapis.com"],
            project_ids=["proj-ai"],
            start_time=start_iso,
            end_time=end_iso,
        )
        req = mock_mon_client.list_time_series.call_args.kwargs["request"]
        assert req["name"] == "projects/proj-ai"
        assert int(req["interval"].start_time.timestamp()) == expected_start_ts
        assert int(req["interval"].end_time.timestamp()) == expected_end_ts
        assert len(mon_metrics) == 1
        assert mon_metrics[0]["credential_id"] == "apikey:abc123"
        assert mon_metrics[0]["method"] == "GenerateContent"
        assert mon_metrics[0]["response_code_class"] == "2xx"
        assert mon_metrics[0]["request_count"] == 45

        audit_res = query_service_audit_logs_window(
            service_ids=["generativelanguage.googleapis.com"],
            project_ids=["proj-ai"],
            start_time=start_iso,
            end_time=end_iso,
        )
        log_kwargs = mock_log_client.list_entries.call_args.kwargs
        assert log_kwargs["resource_names"] == ["projects/proj-ai"]
        assert f'timestamp >= "{start_iso}"' in log_kwargs["filter_"]
        assert f'timestamp <= "{end_iso}"' in log_kwargs["filter_"]
        assert audit_res["raw_entries_seen"] == 0


def test_get_spike_forensics_gemini_ai_dispatches_historical_telemetry_not_cai(mock_context):
    """Verify Gemini/AI spikes compute SKU/label/HoH deltas, dispatch peak-hour telemetry, skip CAI, and cache."""
    from finops_agent.app_utils.forensics_tools import get_spike_forensics

    sku_rows = [
        {
            "project_id": "proj-ai",
            "service_description": "Gemini API",
            "sku_description": "Gemini 4 Neon Output Tokens",
            "usage_unit": "tokens",
            "labels_json": '[{"key":"app","value":"finsavant"},{"key":"env","value":"prod"}]',
            "spike_day_cost": 85.0,
            "prev_day_cost": 10.0,
            "spike_day_usage": 2500000.0,
            "prev_day_usage": 300000.0,
            "currency": "GBP",
        }
    ]
    hourly_rows = [
        {"usage_hour": "2026-12-19T12:00:00+00:00", "hourly_cost": 1.0},
        {"usage_hour": "2026-12-19T13:00:00+00:00", "hourly_cost": 2.0},
        {"usage_hour": "2026-12-19T14:00:00+00:00", "hourly_cost": 60.0},
        {"usage_hour": "2026-12-19T15:00:00+00:00", "hourly_cost": 22.0},
    ]
    seen_sqls: list[str] = []

    def fake_bq(sql, tool_context=None):
        seen_sqls.append(sql)
        if "TIMESTAMP_TRUNC(usage_start_time, HOUR)" in sql:
            return hourly_rows
        return sku_rows

    mock_mon_metrics = [
        {
            "project_id": "proj-ai",
            "service": "generativelanguage.googleapis.com",
            "method": "GenerateContent",
            "response_code_class": "2xx",
            "credential_id": "apikey:xyz",
            "request_count": 310,
        }
    ]
    mock_audit_res = {
        "log_filter": 'protoPayload.serviceName="generativelanguage.googleapis.com"',
        "findings": [],
        "error_count": 0,
        "anomaly_details": [],
        "raw_entries_seen": 0,
        "logging_failed": False,
    }

    with (
        patch(
            "finops_agent.app_utils.forensics_tools.execute_cached_bigquery_sql",
            side_effect=fake_bq,
        ) as mock_bq,
        patch(
            "finops_agent.app_utils.forensics_tools.query_service_monitoring_window",
            return_value=mock_mon_metrics,
        ) as mock_mon,
        patch(
            "finops_agent.app_utils.forensics_tools.query_service_audit_logs_window",
            return_value=mock_audit_res,
        ) as mock_audit,
        patch("finops_agent.app_utils.cai_tools.get_cai_history_for_resource") as mock_cai,
    ):
        res = get_spike_forensics(date_str="2026-12-19", tool_context=mock_context)

        assert len(seen_sqls) == 2
        for sql in seen_sqls:
            assert "export_time < TIMESTAMP_ADD(TIMESTAMP('2026-12-19'), INTERVAL 3 DAY)" in sql
            assert "cost_type NOT IN ('tax', 'adjustment')" in sql
        assert any("TO_JSON_STRING(labels)" in sql for sql in seen_sqls)
        assert any("TIMESTAMP_TRUNC(usage_start_time, HOUR)" in sql for sql in seen_sqls)

        assert res["primary_domain"] == "gemini_ai"
        assert res["top_movers"][0]["labels"] == {"app": "finsavant", "env": "prod"}
        assert res["top_movers"][0]["usage_unit"] == "tokens"
        assert res["peak_hour"]["hour"] == "2026-12-19T14:00:00Z"
        assert res["peak_hour"]["hour_over_hour_delta"] == 58.0

        mock_mon.assert_called_once()
        assert mock_mon.call_args.kwargs["project_ids"] == ["proj-ai"]
        assert mock_mon.call_args.kwargs["start_time"] == "2026-12-19T13:00:00Z"
        assert mock_mon.call_args.kwargs["end_time"] == "2026-12-19T16:00:00Z"

        mock_audit.assert_called_once()
        assert mock_audit.call_args.kwargs["project_ids"] == ["proj-ai"]
        assert mock_audit.call_args.kwargs["start_time"] == "2026-12-19T13:00:00Z"
        assert mock_audit.call_args.kwargs["end_time"] == "2026-12-19T16:00:00Z"

        mock_cai.assert_not_called()
        assert res["telemetry_probes"][0]["data_access_logs_status"] == "no_entries_may_be_disabled"

        # Second call hits session blackboard cache
        cached_res = get_spike_forensics(date_str="2026-12-19", tool_context=mock_context)
        assert cached_res == res
        assert mock_bq.call_count == 2


def test_get_spike_forensics_persistent_infra_dispatches_cai_probe(mock_context):
    """Verify persistent infra spikes dispatch CAI configuration history lookup."""
    from finops_agent.app_utils.forensics_tools import get_spike_forensics

    sku_rows = [
        {
            "project_id": "proj-infra",
            "service_description": "Compute Engine",
            "sku_description": "N2 Instance Core running in Europe",
            "usage_unit": "hour",
            "labels_json": "[]",
            "spike_day_cost": 40.0,
            "prev_day_cost": 5.0,
            "spike_day_usage": 24.0,
            "prev_day_usage": 3.0,
            "currency": "GBP",
        }
    ]
    hourly_rows = [
        {"usage_hour": "2026-12-19T08:00:00Z", "hourly_cost": 1.0},
        {"usage_hour": "2026-12-19T09:00:00Z", "hourly_cost": 20.0},
    ]
    resource_rows = [
        {
            "name": "//compute.googleapis.com/projects/proj-infra/zones/europe-west2-a/instances/vm-1",
            "spike_day_cost": 40.0,
            "prev_day_cost": 5.0,
            "cost_increase": 35.0,
        }
    ]

    def fake_bq(sql, tool_context=None):
        if "TIMESTAMP_TRUNC(usage_start_time, HOUR)" in sql:
            return hourly_rows
        if "resource.name" in sql:
            return resource_rows
        return sku_rows

    with (
        patch(
            "finops_agent.app_utils.forensics_tools.execute_cached_bigquery_sql",
            side_effect=fake_bq,
        ),
        patch(
            "finops_agent.app_utils.cai_tools.get_cai_history_for_resource",
            return_value=[{"window": "resize", "event": "UPDATE"}],
        ) as mock_cai,
    ):
        res = get_spike_forensics(date_str="2026-12-19", tool_context=mock_context)

    assert res["primary_domain"] == "persistent_infra"
    mock_cai.assert_called_once()
    assert res["telemetry_probes"][0]["probe_type"] == "cai_config_history"
    assert res["telemetry_probes"][0]["resources"][0]["cai_history"] == [
        {"window": "resize", "event": "UPDATE"}
    ]


def test_get_spike_forensics_optional_filters_and_net_basis(mock_context):
    """Verify project_id, service, net cost basis filters and SQL-injection rejection."""
    from finops_agent.app_utils.forensics_tools import get_spike_forensics

    seen_sqls: list[str] = []

    def fake_bq(sql, tool_context=None):
        seen_sqls.append(sql)
        return []

    with patch(
        "finops_agent.app_utils.forensics_tools.execute_cached_bigquery_sql",
        side_effect=fake_bq,
    ):
        res = get_spike_forensics(
            date_str="2026-12-19",
            project_id="proj-ai",
            service="Gemini API",
            cost_basis="net",
            tool_context=mock_context,
        )
        assert res["cost_basis"] == "net"
        assert len(seen_sqls) == 2
        for sql in seen_sqls:
            assert "project.id = 'proj-ai'" in sql
            assert "LOWER(service.description) LIKE '%gemini api%'" in sql
            assert "UNNEST(credits)" in sql

        seen_sqls.clear()
        bad_res = get_spike_forensics(
            date_str="2026-12-19",
            project_id="proj-ai'; DROP TABLE x;--",
            tool_context=mock_context,
        )
        assert "error" in bad_res
        assert seen_sqls == []


def test_investigate_service_telemetry_window_fail_closed_and_scoping():
    """Verify empty allowed_projects fails closed and explicit target_projects intersect safely."""
    from finops_agent.app_utils.forensics_tools import investigate_service_telemetry_window

    empty_ctx = MagicMock()
    empty_ctx.user_id = None
    empty_ctx.state = {"allowed_projects": []}

    with (
        patch("finops_agent.app_utils.forensics_tools.query_service_monitoring_window") as mock_mon,
        patch(
            "finops_agent.app_utils.forensics_tools.query_service_audit_logs_window"
        ) as mock_audit,
    ):
        res_empty = investigate_service_telemetry_window(
            target_services=["Gemini API"],
            start_time="2026-12-19T13:00:00Z",
            end_time="2026-12-19T16:00:00Z",
            target_projects=["proj-a"],
            tool_context=empty_ctx,
        )
        assert res_empty["target_projects"] == []
        mock_mon.assert_not_called()
        mock_audit.assert_not_called()

        scoped_ctx = MagicMock()
        scoped_ctx.user_id = None
        scoped_ctx.state = {"allowed_projects": ["proj-a"]}
        mock_mon.return_value = []
        mock_audit.return_value = {
            "log_filter": "",
            "findings": [],
            "error_count": 0,
            "anomaly_details": [],
            "raw_entries_seen": 0,
            "logging_failed": False,
        }
        res_scoped = investigate_service_telemetry_window(
            target_services=["Gemini API"],
            start_time="2026-12-19T13:00:00Z",
            end_time="2026-12-19T16:00:00Z",
            target_projects=["proj-a", "proj-unauthorised"],
            tool_context=scoped_ctx,
        )
        assert res_scoped["target_projects"] == ["proj-a"]
        assert mock_mon.call_args.kwargs["project_ids"] == ["proj-a"]
        assert mock_audit.call_args.kwargs["project_ids"] == ["proj-a"]


def test_root_cause_analyst_registers_batch2_forensic_tools():
    """Verify RootCauseAnalyst registers get_spike_forensics and investigate_service_telemetry_window."""
    from finops_agent.agents.root_cause_analyst_agent import root_cause_analyst

    tool_names = {getattr(t, "__name__", str(t)) for t in root_cause_analyst.tools}
    assert "get_spike_forensics" in tool_names
    assert "investigate_service_telemetry_window" in tool_names


def test_review_regressions_h1_h3_m1_m2_l4(mock_context):
    """Regression tests for H1 (per-project PermissionDenied), H3 (filter injection),
    M1 (5xx folding in get_spike_forensics), M2 (non-AI token SKU), and L4 (probe cap/dedup)."""
    from finops_agent.app_utils.forensics_tools import (
        _sanitise_service_ids,
        classify_spend_domain,
        get_spike_forensics,
        query_service_audit_logs_window,
    )

    # M2: Non-AI token SKUs must not classify as gemini_ai
    assert classify_spend_domain("IAM", "Security Token Service requests") == "external_apis"
    assert classify_spend_domain("reCAPTCHA Enterprise", "Token assessment") == "external_apis"
    assert classify_spend_domain("Vertex AI", "Gemini 4 Neon input token") == "gemini_ai"

    # H3: Malicious service IDs with quotes/backslashes are rejected before filter interpolation
    assert _sanitise_service_ids(
        [
            "generativelanguage.googleapis.com",
            'evil" OR protoPayload.serviceName="other',
            "back\\slash",
        ]
    ) == ["generativelanguage.googleapis.com"]

    # H1: Per-project IAM error sets logging_failed=True and records failed_projects
    mock_log_client = MagicMock()
    mock_log_client.list_entries.side_effect = PermissionError("403 PermissionDenied")
    with (
        patch("google.auth.default", return_value=(MagicMock(), "billing-proj")),
        patch("google.cloud.logging.Client", return_value=mock_log_client),
    ):
        audit_res = query_service_audit_logs_window(
            service_ids=["generativelanguage.googleapis.com"],
            project_ids=["proj-ai"],
            start_time="2026-12-19T13:00:00Z",
            end_time="2026-12-19T16:00:00Z",
        )
    assert audit_res["logging_failed"] is True
    assert audit_res["failed_projects"] == ["proj-ai"]

    # M1 + L4: Monitoring 5xx folded into get_spike_forensics, capped at 2 deduplicated probes
    sku_rows = [
        {
            "project_id": "proj-ai",
            "service_description": "Gemini API",
            "sku_description": "Input Tokens",
            "usage_unit": "tokens",
            "labels_json": "[]",
            "spike_day_cost": 50.0,
            "prev_day_cost": 1.0,
            "spike_day_usage": 100.0,
            "prev_day_usage": 1.0,
            "currency": "GBP",
        },
        {
            "project_id": "proj-ai",
            "service_description": "Gemini API",
            "sku_description": "Output Tokens",
            "usage_unit": "tokens",
            "labels_json": "[]",
            "spike_day_cost": 40.0,
            "prev_day_cost": 1.0,
            "spike_day_usage": 100.0,
            "prev_day_usage": 1.0,
            "currency": "GBP",
        },
        {
            "project_id": "proj-run",
            "service_description": "Cloud Run",
            "sku_description": "CPU",
            "usage_unit": "vcpu-second",
            "labels_json": "[]",
            "spike_day_cost": 30.0,
            "prev_day_cost": 1.0,
            "spike_day_usage": 100.0,
            "prev_day_usage": 1.0,
            "currency": "GBP",
        },
        {
            "project_id": "proj-bq",
            "service_description": "BigQuery",
            "sku_description": "Analysis",
            "usage_unit": "bytes",
            "labels_json": "[]",
            "spike_day_cost": 20.0,
            "prev_day_cost": 1.0,
            "spike_day_usage": 100.0,
            "prev_day_usage": 1.0,
            "currency": "GBP",
        },
    ]

    def fake_bq(sql, tool_context=None):
        if "TIMESTAMP_TRUNC(usage_start_time, HOUR)" in sql:
            return [{"usage_hour": "2026-12-19T14:00:00Z", "hourly_cost": 50.0}]
        return sku_rows

    mon_5xx = [
        {
            "project_id": "proj-ai",
            "service": "generativelanguage.googleapis.com",
            "method": "GenerateContent",
            "response_code_class": "5xx",
            "request_count": 12,
        }
    ]
    clean_audit = {
        "log_filter": "",
        "findings": [],
        "error_count": 0,
        "anomaly_details": [],
        "raw_entries_seen": 0,
        "logging_failed": False,
        "failed_projects": [],
    }
    with (
        patch(
            "finops_agent.app_utils.forensics_tools.execute_cached_bigquery_sql",
            side_effect=fake_bq,
        ),
        patch(
            "finops_agent.app_utils.forensics_tools.query_service_monitoring_window",
            return_value=mon_5xx,
        ),
        patch(
            "finops_agent.app_utils.forensics_tools.query_service_audit_logs_window",
            return_value=clean_audit,
        ),
    ):
        res = get_spike_forensics(date_str="2026-12-19", tool_context=mock_context)

    assert len(res["telemetry_probes"]) == 2
    assert res["telemetry_probes"][0]["error_count"] == 12
    assert any("5xx error spike" in d for d in res["telemetry_probes"][0]["anomaly_details"])


def test_get_spike_forensics_auto_detects_peak_date(mock_context):
    """Verify get_spike_forensics(date_str=None) auto-detects the peak date in a single query."""
    from finops_agent.app_utils.forensics_tools import get_spike_forensics

    executed_sqls: list[str] = []

    def fake_bq(sql, tool_context=None):
        executed_sqls.append(sql)
        if "ORDER BY daily_cost DESC" in sql:
            return [{"usage_date": "2026-11-21", "daily_cost": 14.2}]
        if "TIMESTAMP_TRUNC(usage_start_time, HOUR)" in sql:
            return [{"usage_hour": "2026-11-21T10:00:00Z", "hourly_cost": 8.0}]
        return [
            {
                "project_id": "proj-ai",
                "service_description": "Gemini API",
                "sku_description": "Input Tokens",
                "usage_unit": "tokens",
                "labels_json": "[]",
                "spike_day_cost": 14.2,
                "prev_day_cost": 1.0,
                "spike_day_usage": 1000.0,
                "prev_day_usage": 50.0,
                "currency": "GBP",
            }
        ]

    with (
        patch(
            "finops_agent.app_utils.forensics_tools.execute_cached_bigquery_sql",
            side_effect=fake_bq,
        ),
        patch(
            "finops_agent.app_utils.forensics_tools.query_service_monitoring_window",
            return_value=[],
        ),
        patch(
            "finops_agent.app_utils.forensics_tools.query_service_audit_logs_window",
            return_value={
                "log_filter": "",
                "findings": [],
                "error_count": 0,
                "anomaly_details": [],
                "raw_entries_seen": 0,
                "logging_failed": False,
                "failed_projects": [],
            },
        ),
    ):
        res = get_spike_forensics(date_str=None, tool_context=mock_context)

    assert res["date"] == "2026-11-21"
    assert res["previous_date"] == "2026-11-20"
    assert res["primary_domain"] == "gemini_ai"
    assert any("ORDER BY daily_cost DESC" in sql for sql in executed_sqls)


def test_get_spike_forensics_auto_detect_fails_closed_before_bq():
    """Verify omitted date_str fails closed when allowed_projects is empty without running BQ."""
    from finops_agent.app_utils.forensics_tools import get_spike_forensics

    empty_ctx = MagicMock()
    empty_ctx.state = {"allowed_projects": []}
    empty_ctx.user_id = "unscoped@example.com"

    with patch("finops_agent.app_utils.forensics_tools.execute_cached_bigquery_sql") as mock_bq:
        res = get_spike_forensics(date_str=None, tool_context=empty_ctx)
        res_sentinel = get_spike_forensics(date_str="auto", tool_context=empty_ctx)

    assert res["primary_domain"] == "none"
    assert res["data_access_logs_status"] == "no_permitted_projects"
    assert res["date"] == ""
    assert res["previous_date"] == ""
    assert res_sentinel["primary_domain"] == "none"
    assert res_sentinel["data_access_logs_status"] == "no_permitted_projects"
    assert res_sentinel["date"] == ""
    assert res_sentinel["previous_date"] == ""
    mock_bq.assert_not_called()


def test_get_spike_forensics_auto_detect_handles_empty_bq(mock_context):
    """Verify omitted date_str returns a clean empty payload when no spend exists."""
    from finops_agent.app_utils.forensics_tools import get_spike_forensics

    with patch(
        "finops_agent.app_utils.forensics_tools.execute_cached_bigquery_sql",
        return_value=[],
    ) as mock_bq:
        res = get_spike_forensics(date_str=None, tool_context=mock_context)

    assert res["primary_domain"] == "none"
    assert res["top_movers"] == []
    assert "No billable spend" in res["note"]
    mock_bq.assert_called_once()


@pytest.mark.parametrize("sentinel", ["auto", "AUTO", "latest", "unknown", "none", "null"])
def test_get_spike_forensics_sentinel_dates_trigger_auto_detection(mock_context, sentinel):
    """Verify LLM sentinel strings trigger peak-date auto-detection instead of falling back to yesterday."""
    from finops_agent.app_utils.forensics_tools import get_spike_forensics

    executed_sqls: list[str] = []

    def fake_bq(sql, tool_context=None):
        executed_sqls.append(sql)
        if "ORDER BY daily_cost DESC" in sql:
            return [{"usage_date": "2026-11-21", "daily_cost": 10.0}]
        if "TIMESTAMP_TRUNC(usage_start_time, HOUR)" in sql:
            return [{"usage_hour": "2026-11-21T10:00:00Z", "hourly_cost": 5.0}]
        return []

    with patch(
        "finops_agent.app_utils.forensics_tools.execute_cached_bigquery_sql",
        side_effect=fake_bq,
    ):
        res = get_spike_forensics(date_str=sentinel, tool_context=mock_context)

    assert res["date"] == "2026-11-21"
    assert any("ORDER BY daily_cost DESC" in sql for sql in executed_sqls)


def test_get_spike_forensics_parallel_preserves_context_and_probe_order(mock_context):
    """Verify parallel BQ queries and forensic probes propagate ALLOWED_PROJECTS_VAR and keep order."""
    import time

    from finops_agent.app_utils.context import ALLOWED_PROJECTS_VAR
    from finops_agent.app_utils.forensics_tools import get_spike_forensics

    seen_bq_scopes: list[set[str] | None] = []
    seen_bq_states: list[object] = []
    seen_probe_scopes: list[tuple[str, set[str] | None]] = []
    seen_probe_states: list[object] = []

    def fake_bq(sql, tool_context=None):
        seen_bq_scopes.append(ALLOWED_PROJECTS_VAR.get())
        seen_bq_states.append(tool_context.state)
        if "TIMESTAMP_TRUNC(usage_start_time, HOUR)" in sql:
            return [{"usage_hour": "2026-11-21T10:00:00Z", "hourly_cost": 12.0}]
        return [
            {
                "project_id": "proj-ai",
                "service_description": "Gemini API",
                "sku_description": "Input Tokens",
                "usage_unit": "tokens",
                "labels_json": "[]",
                "spike_day_cost": 50.0,
                "prev_day_cost": 1.0,
                "spike_day_usage": 100.0,
                "prev_day_usage": 1.0,
                "currency": "GBP",
            },
            {
                "project_id": "proj-run",
                "service_description": "Cloud Run",
                "sku_description": "CPU",
                "usage_unit": "vcpu-second",
                "labels_json": "[]",
                "spike_day_cost": 30.0,
                "prev_day_cost": 1.0,
                "spike_day_usage": 100.0,
                "prev_day_usage": 1.0,
                "currency": "GBP",
            },
        ]

    def fake_probe(**kwargs):
        domain = kwargs["domain"]
        # Make the first probe finish slower than the second to prove deterministic ordering
        if domain == "gemini_ai":
            time.sleep(0.05)
        seen_probe_scopes.append((domain, ALLOWED_PROJECTS_VAR.get()))
        seen_probe_states.append(kwargs["tool_context"].state)
        return {"domain": domain, "project_id": kwargs["project_id"]}

    token = ALLOWED_PROJECTS_VAR.set({"proj-ai", "proj-run"})
    try:
        with (
            patch(
                "finops_agent.app_utils.forensics_tools.execute_cached_bigquery_sql",
                side_effect=fake_bq,
            ),
            patch(
                "finops_agent.app_utils.forensics_tools._dispatch_forensic_probe",
                side_effect=fake_probe,
            ),
        ):
            res = get_spike_forensics(date_str="2026-11-21", tool_context=mock_context)
    finally:
        ALLOWED_PROJECTS_VAR.reset(token)

    assert len(seen_bq_scopes) == 2
    assert all(scope == {"proj-ai", "proj-run"} for scope in seen_bq_scopes)
    assert all(st is not mock_context.state for st in seen_bq_states)
    assert seen_bq_states[0] is not seen_bq_states[1]
    assert len(seen_probe_scopes) == 2
    assert all(scope == {"proj-ai", "proj-run"} for _, scope in seen_probe_scopes)
    assert all(st is not mock_context.state for st in seen_probe_states)
    assert seen_probe_states[0] is not seen_probe_states[1]
    assert [p["domain"] for p in res["telemetry_probes"]] == ["gemini_ai", "serverless"]


@pytest.fixture(autouse=True)
def _reset_spike_forensics_global_cache():
    from finops_agent.app_utils.forensics_tools import clear_spike_forensics_cache

    clear_spike_forensics_cache()
    yield
    clear_spike_forensics_cache()


def test_spike_forensics_cross_session_global_cache_is_scope_isolated():
    """Verify spike forensics caches across sessions for matching allowed_projects and isolates differing scopes."""
    from finops_agent.app_utils.forensics_tools import get_spike_forensics

    sample_row = {
        "project_id": "proj-ai",
        "service_description": "Gemini API",
        "sku_description": "Input Tokens",
        "usage_unit": "tokens",
        "labels_json": "[]",
        "spike_day_cost": 10.0,
        "prev_day_cost": 1.0,
        "spike_day_usage": 100.0,
        "prev_day_usage": 10.0,
        "currency": "GBP",
    }

    def fake_bq(sql, tool_context=None):
        if "AS usage_hour" in sql:
            return [{"usage_hour": "2020-01-15T14:00:00Z", "hourly_cost": 10.0}]
        return [sample_row]

    ctx_s1 = MagicMock()
    ctx_s1.state = {"allowed_projects": ["proj-ai"]}
    ctx_s2 = MagicMock()
    ctx_s2.state = {"allowed_projects": ["proj-ai"]}
    ctx_other = MagicMock()
    ctx_other.state = {"allowed_projects": ["proj-other"]}

    with (
        patch(
            "finops_agent.app_utils.forensics_tools.execute_cached_bigquery_sql",
            side_effect=fake_bq,
        ) as mock_bq,
        patch(
            "finops_agent.app_utils.forensics_tools._dispatch_forensic_probe",
            return_value={"domain": "gemini_ai"},
        ),
    ):
        r1 = get_spike_forensics(date_str="2020-01-15", tool_context=ctx_s1)
        assert mock_bq.call_count == 2

        # Separate session with identical scope hits global cache (0 new BQ calls)
        r2 = get_spike_forensics(date_str="2020-01-15", tool_context=ctx_s2)
        assert r2 == r1
        assert mock_bq.call_count == 2

        # Separate session with different allowed_projects scope MUST miss global cache
        get_spike_forensics(date_str="2020-01-15", tool_context=ctx_other)
        assert mock_bq.call_count == 4


def test_spike_forensics_force_refresh_and_live_blackboard_ttl():
    """Verify _force_refresh bypasses both blackboard/global caches and live dates expire in blackboard."""
    import time
    from datetime import UTC, datetime

    from finops_agent.app_utils.forensics_tools import (
        SPIKE_FORENSICS_TTL_LIVE,
        get_spike_forensics,
    )

    sample_row = {
        "project_id": "proj-ai",
        "service_description": "Gemini API",
        "sku_description": "Input Tokens",
        "usage_unit": "tokens",
        "labels_json": "[]",
        "spike_day_cost": 10.0,
        "prev_day_cost": 1.0,
        "spike_day_usage": 100.0,
        "prev_day_usage": 10.0,
        "currency": "GBP",
    }

    def fake_bq(sql, tool_context=None):
        if "AS usage_hour" in sql:
            return [{"usage_hour": "2020-01-15T14:00:00Z", "hourly_cost": 10.0}]
        return [sample_row]

    today_utc = datetime.now(UTC).strftime("%Y-%m-%d")
    ctx = MagicMock()
    ctx.state = {"allowed_projects": ["proj-ai"]}

    with (
        patch(
            "finops_agent.app_utils.forensics_tools.execute_cached_bigquery_sql",
            side_effect=fake_bq,
        ) as mock_bq,
        patch(
            "finops_agent.app_utils.forensics_tools._dispatch_forensic_probe",
            return_value={"domain": "gemini_ai"},
        ),
    ):
        # Historical date: populate, then force_refresh bypasses both blackboard & global cache
        get_spike_forensics(date_str="2020-01-15", tool_context=ctx)
        assert mock_bq.call_count == 2

        ctx.state["_force_refresh"] = True
        get_spike_forensics(date_str="2020-01-15", tool_context=ctx)
        assert mock_bq.call_count == 4

        # Live date: blackboard entry wraps cached_at and expires after SPIKE_FORENSICS_TTL_LIVE
        ctx.state["_force_refresh"] = False
        get_spike_forensics(date_str=today_utc, tool_context=ctx)
        assert mock_bq.call_count == 6
        live_key = f"spike_forensics_{today_utc}_all_all_gross"
        assert isinstance(ctx.state[live_key], dict)
        assert "cached_at" in ctx.state[live_key]

        # Fresh live blackboard hits cache
        get_spike_forensics(date_str=today_utc, tool_context=ctx)
        assert mock_bq.call_count == 6

        # Expired live blackboard misses blackboard (and clear global cache to force BQ re-run)
        from finops_agent.app_utils.forensics_tools import clear_spike_forensics_cache

        clear_spike_forensics_cache()
        ctx.state[live_key]["cached_at"] = time.time() - SPIKE_FORENSICS_TTL_LIVE - 10
        get_spike_forensics(date_str=today_utc, tool_context=ctx)
        assert mock_bq.call_count == 8
