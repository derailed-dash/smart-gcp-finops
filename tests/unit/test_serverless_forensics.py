"""Unit tests for Batch 4 Serverless (Cloud Run), BigQuery job, and unit-economics forensics."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from finops_agent.app_utils import forensics_tools
from finops_agent.app_utils.serverless_forensics import (
    _resolve_bq_region,
    compute_unit_economics,
    get_cloud_run_forensics,
    get_top_bigquery_cost_jobs,
    investigate_cloud_run_forensics,
    is_non_prod_name,
)


def _make_tool_context(allowed_projects=None, state=None):
    ctx = MagicMock()
    st = dict(state or {})
    if allowed_projects is not None:
        st["allowed_projects"] = allowed_projects
    ctx.state = st
    return ctx


def _make_ts(
    metric_type: str,
    service_name: str,
    revision_name: str,
    value: float,
    *,
    is_double: bool = False,
    is_distribution: bool = False,
    response_code_class: str = "",
):
    ts = MagicMock()
    ts.metric.type = metric_type
    ts.resource.labels = {
        "service_name": service_name,
        "revision_name": revision_name,
    }
    ts.metric.labels = {"response_code_class": response_code_class} if response_code_class else {}
    point = MagicMock()
    if is_distribution:
        point.value.distribution_value.mean = value
    elif is_double:
        point.value.double_value = value
    else:
        point.value.int64_value = int(value)
    ts.points = [point]
    return ts


def test_is_non_prod_name_boundary_matching():
    assert is_non_prod_name("my-app-dev") is True
    assert is_non_prod_name("staging-api") is True
    assert is_non_prod_name("finops_sandbox_01") is True
    assert is_non_prod_name("my-app-prd") is False
    assert is_non_prod_name("prod-api") is False
    assert is_non_prod_name("device-service") is False
    assert is_non_prod_name("contest-runner") is False


def test_investigate_cloud_run_forensics_metrics_deploys_and_nonprod_flags():
    def fake_list_ts(request):
        flt = request["filter"]
        proj = request["name"].split("/")[-1]
        svc = "api-dev" if proj == "proj-dev" else "api-prod"
        rev = f"{svc}-00007"
        if "billable_instance_time" in flt:
            return [
                _make_ts(
                    "run.googleapis.com/container/billable_instance_time",
                    svc,
                    rev,
                    3600.0 if proj == "proj-dev" else 1800.0,
                    is_double=True,
                )
            ]
        if "request_count" in flt:
            return [
                _make_ts(
                    "run.googleapis.com/request_count",
                    svc,
                    rev,
                    120,
                    response_code_class="2xx",
                ),
                _make_ts(
                    "run.googleapis.com/request_count",
                    svc,
                    rev,
                    15,
                    response_code_class="5xx",
                ),
            ]
        if "cpu/utilizations" in flt:
            return [
                _make_ts(
                    "run.googleapis.com/container/cpu/utilizations",
                    svc,
                    rev,
                    0.18,
                    is_distribution=True,
                )
            ]
        if "memory/utilizations" in flt:
            return [
                _make_ts(
                    "run.googleapis.com/container/memory/utilizations",
                    svc,
                    rev,
                    0.42,
                    is_distribution=True,
                )
            ]
        return []

    mock_mon_client = MagicMock()
    mock_mon_client.list_time_series.side_effect = fake_list_ts

    mock_log_entry = MagicMock()
    mock_log_entry.payload = {
        "serviceName": "run.googleapis.com",
        "methodName": "google.cloud.run.v2.Services.ReplaceService",
        "authenticationInfo": {"principalEmail": "deployer@example.com"},
        "resourceName": "projects/proj-dev/locations/europe-west2/services/api-dev",
        "response": {
            "latestCreatedRevision": "projects/proj-dev/locations/europe-west2/services/api-dev/revisions/api-dev-00007"
        },
    }
    mock_log_entry.timestamp = datetime(2026, 6, 19, 10, 15, 0, tzinfo=UTC)

    mock_log_client = MagicMock()
    mock_log_client.list_entries.return_value = [mock_log_entry]

    def fake_run_services_list(parent):
        req = MagicMock()
        if parent == "projects/proj-dev/locations/-":
            req.execute.return_value = {
                "services": [
                    {
                        "name": "projects/proj-dev/locations/europe-west2/services/api-dev",
                        "scaling": {"minInstanceCount": 2, "maxInstanceCount": 10},
                        "template": {
                            "scaling": {"minInstanceCount": 2, "maxInstanceCount": 10},
                            "timeout": "300s",
                            "containers": [{"resources": {"cpuIdle": False}}],
                        },
                    }
                ]
            }
        else:
            req.execute.return_value = {
                "services": [
                    {
                        "name": "projects/proj-prod/locations/europe-west2/services/api-prod",
                        "scaling": {"minInstanceCount": 2, "maxInstanceCount": 20},
                        "template": {
                            "scaling": {"minInstanceCount": 2, "maxInstanceCount": 20},
                            "timeout": "60s",
                            "containers": [{"resources": {"cpuIdle": False}}],
                        },
                    }
                ]
            }
        return req

    mock_run_service = MagicMock()
    mock_run_service.projects.return_value.locations.return_value.services.return_value.list.side_effect = fake_run_services_list

    with (
        patch("google.auth.default", return_value=(MagicMock(), "proj-dev")),
        patch("google.cloud.monitoring_v3.MetricServiceClient", return_value=mock_mon_client),
        patch("google.cloud.logging.Client", return_value=mock_log_client),
        patch("googleapiclient.discovery.build", return_value=mock_run_service) as mock_build,
    ):
        res = investigate_cloud_run_forensics(
            project_ids=["proj-dev", "proj-prod"],
            start_time="2026-06-19T00:00:00Z",
            end_time="2026-06-19T23:59:59Z",
        )

    assert mock_build.call_count == 2  # Isolated non-thread-safe discovery client per project
    assert all(
        'resource.type = "cloud_run_revision"' in call.kwargs["request"]["filter"]
        for call in mock_mon_client.list_time_series.call_args_list
    )
    assert mock_log_client.list_entries.call_args.kwargs.get("order_by") == "timestamp desc"
    assert res["target_projects"] == ["proj-dev", "proj-prod"]
    assert len(res["revision_metrics"]) == 2
    dev_rev = next(r for r in res["revision_metrics"] if r["project_id"] == "proj-dev")
    assert dev_rev["revision_name"] == "api-dev-00007"
    assert dev_rev["billable_instance_seconds"] == 3600.0
    assert dev_rev["request_count"] == 135
    assert dev_rev["error_5xx_count"] == 15
    assert dev_rev["error_5xx_rate_pct"] == 11.11
    assert dev_rev["avg_cpu_utilisation"] == 0.18
    assert dev_rev["avg_memory_utilisation"] == 0.42

    assert len(res["recent_deployments"]) >= 1
    assert res["recent_deployments"][0]["principal"] == "deployer@example.com"
    assert "ReplaceService" in res["recent_deployments"][0]["method"]

    # Non-prod waste flags must flag proj-dev, NOT proj-prod
    flagged_projects = {f["project_id"] for f in res["non_prod_waste_flags"]}
    assert "proj-dev" in flagged_projects
    assert "proj-prod" not in flagged_projects
    dev_flag = next(f for f in res["non_prod_waste_flags"] if f["project_id"] == "proj-dev")
    assert dev_flag["min_instances"] == 2
    assert dev_flag["always_allocated_cpu"] is True


def test_get_cloud_run_forensics_fail_closed_and_scoping():
    empty_ctx = _make_tool_context(allowed_projects=[])
    res_empty = get_cloud_run_forensics(days=7, tool_context=empty_ctx)
    assert res_empty["status"] == "no_permitted_projects"
    assert res_empty["target_projects"] == []

    scoped_ctx = _make_tool_context(allowed_projects=["proj-a"])
    res_unauth = get_cloud_run_forensics(days=7, project_id="proj-secret", tool_context=scoped_ctx)
    assert res_unauth["status"] == "no_permitted_projects"
    assert res_unauth["target_projects"] == []

    res_bad = get_cloud_run_forensics(
        days=7, project_id="proj; DROP TABLE x", tool_context=scoped_ctx
    )
    assert "error" in res_bad


def test_get_cloud_run_forensics_clamps_window_and_caches():
    ctx = _make_tool_context(allowed_projects=["proj-a"])
    fake_probe = {
        "start_time": "2026-06-12T00:00:00Z",
        "end_time": "2026-06-19T00:00:00Z",
        "target_projects": ["proj-a"],
        "service_filter": None,
        "revision_metrics": [],
        "recent_deployments": [],
        "service_configs": [],
        "non_prod_waste_flags": [],
        "config_audit_notes": [],
        "monitoring_notes": [],
        "deploy_audit_notes": [],
    }
    with patch(
        "finops_agent.app_utils.serverless_forensics.investigate_cloud_run_forensics",
        return_value=fake_probe,
    ) as mock_probe:
        first = get_cloud_run_forensics(days=30, project_id="proj-a", tool_context=ctx)
        second = get_cloud_run_forensics(days=30, project_id="proj-a", tool_context=ctx)

    assert first["telemetry_window_capped_days"] == 7
    assert first["days"] == 30
    assert second == first
    assert mock_probe.call_count == 1


def test_get_top_bigquery_cost_jobs_scoping_truncation_and_cost():
    empty_ctx = _make_tool_context(allowed_projects=[])
    res_empty = get_top_bigquery_cost_jobs(hours=24, tool_context=empty_ctx)
    assert res_empty["status"] == "no_permitted_projects"
    assert res_empty["jobs"] == []

    scoped_ctx = _make_tool_context(allowed_projects=["proj-a"])
    res_unauth = get_top_bigquery_cost_jobs(
        hours=24, project_id="proj-other", tool_context=scoped_ctx
    )
    assert res_unauth["status"] == "no_permitted_projects"
    assert res_unauth["jobs"] == []

    long_sql = "SELECT * FROM my_table WHERE " + ("x = 1 AND " * 60)
    mock_rows = [
        {
            "project_id": "proj-a",
            "job_id": "bquxjob_123",
            "user_email": "analyst@example.com",
            "job_type": "QUERY",
            "statement_type": "SELECT",
            "creation_time": "2026-06-19T12:00:00+00:00",
            "total_bytes_billed": 2 * (1024**4),
            "total_slot_ms": 95000,
            "cache_hit": False,
            "referenced_tables_json": '[{"project_id":"proj-a","dataset_id":"ds","table_id":"events"}]',
            "labels_json": '[{"key":"team","value":"analytics"}]',
            "query_text": long_sql,
        }
    ]
    with patch(
        "finops_agent.app_utils.serverless_forensics.execute_cached_bigquery_sql",
        return_value=mock_rows,
    ) as mock_bq:
        res1 = get_top_bigquery_cost_jobs(
            hours=500, limit=100, project_id="proj-a", location="EU", tool_context=scoped_ctx
        )
        res2 = get_top_bigquery_cost_jobs(
            hours=500, limit=100, project_id="proj-a", location="EU", tool_context=scoped_ctx
        )

    assert res1["hours"] == 168
    assert res1["limit"] == 25
    assert res1["bq_region"] == "region-eu"
    assert res1["unit_cost_per_tb_usd"] == 6.25
    assert len(res1["jobs"]) == 1
    job = res1["jobs"][0]
    assert job["estimated_cost_usd"] == 12.5
    assert job["tb_billed"] == 2.0
    assert job["labels"] == {"team": "analytics"}
    assert job["referenced_tables"] == ["proj-a.ds.events"]
    assert len(job["query_snippet"]) <= 303
    assert res2 == res1
    assert mock_bq.call_count == 1
    sql_sent = mock_bq.call_args.kwargs["sql"]
    assert "`proj-a`.`region-eu`.INFORMATION_SCHEMA.JOBS_BY_PROJECT" in sql_sent
    assert "statement_type != 'SCRIPT'" in sql_sent


def test_compute_unit_economics_volume_vs_efficiency():
    movers = [
        {
            "project_id": "proj-a",
            "service": "Cloud Run",
            "sku": "Request Count",
            "usage_unit": "requests",
            "spike_day_cost": 20.0,
            "prev_day_cost": 10.0,
            "spike_day_usage": 200000.0,
            "prev_day_usage": 100000.0,
        },
        {
            "project_id": "proj-a",
            "service": "Gemini API",
            "sku": "Output Tokens",
            "usage_unit": "tokens",
            "spike_day_cost": 30.0,
            "prev_day_cost": 10.0,
            "spike_day_usage": 1000000.0,
            "prev_day_usage": 1000000.0,
        },
        {
            "project_id": "proj-a",
            "service": "BigQuery",
            "sku": "Analysis",
            "usage_unit": "tebibytes",
            "spike_day_cost": 25.0,
            "prev_day_cost": 12.5,
            "spike_day_usage": 4.0,
            "prev_day_usage": 2.0,
        },
    ]
    econ = compute_unit_economics(movers)
    assert len(econ) == 3

    api_row = next(e for e in econ if e["service"] == "Cloud Run")
    assert api_row["driver"] == "volume_growth"
    assert api_row["unit_label"] == "1k requests"
    assert api_row["spike_unit_cost"] == 0.1
    assert api_row["prev_unit_cost"] == 0.1

    ai_row = next(e for e in econ if e["service"] == "Gemini API")
    assert ai_row["driver"] == "efficiency_regression"
    assert ai_row["unit_label"] == "1M tokens"
    assert ai_row["spike_unit_cost"] == 30.0
    assert ai_row["prev_unit_cost"] == 10.0

    bq_row = next(e for e in econ if e["service"] == "BigQuery")
    assert bq_row["driver"] == "volume_growth"
    assert bq_row["unit_label"] == "TB"
    assert bq_row["spike_unit_cost"] == 6.25


def test_get_spike_forensics_enriches_cloud_run_bigquery_and_unit_economics():
    ctx = _make_tool_context(allowed_projects=["proj-a"])
    yesterday = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
    sku_rows = [
        {
            "project_id": "proj-a",
            "service_description": "Cloud Run",
            "sku_description": "CPU Allocation Time",
            "usage_unit": "seconds",
            "labels_json": "[]",
            "system_labels_json": "[]",
            "currency": "GBP",
            "spike_day_cost": 12.0,
            "prev_day_cost": 4.0,
            "spike_day_usage": 36000.0,
            "prev_day_usage": 12000.0,
        },
        {
            "project_id": "proj-a",
            "service_description": "BigQuery",
            "sku_description": "Analysis",
            "usage_unit": "tebibytes",
            "labels_json": "[]",
            "system_labels_json": "[]",
            "currency": "GBP",
            "spike_day_cost": 18.75,
            "prev_day_cost": 6.25,
            "spike_day_usage": 3.0,
            "prev_day_usage": 1.0,
        },
    ]
    hourly_rows = [
        {"usage_hour": f"{yesterday}T11:00:00+00:00", "hourly_cost": 1.0},
        {"usage_hour": f"{yesterday}T12:00:00+00:00", "hourly_cost": 8.0},
    ]

    def fake_bq(sql, tool_context=None):
        return hourly_rows if "TIMESTAMP_TRUNC" in sql else sku_rows

    fake_cr = {
        "target_projects": ["proj-a"],
        "revision_metrics": [{"revision_name": "svc-00001"}],
        "recent_deployments": [],
        "non_prod_waste_flags": [],
    }
    fake_jobs = {
        "bq_region": "region-us",
        "jobs": [{"job_id": "job-1", "estimated_cost_usd": 12.5}],
    }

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
            },
        ),
        patch(
            "finops_agent.app_utils.forensics_tools.investigate_cloud_run_forensics",
            return_value=fake_cr,
        ) as mock_cr,
        patch(
            "finops_agent.app_utils.forensics_tools.get_top_bigquery_cost_jobs",
            return_value=fake_jobs,
        ) as mock_jobs,
    ):
        res = forensics_tools.get_spike_forensics(date_str=yesterday, tool_context=ctx)

    assert "unit_economics" in res
    assert len(res["unit_economics"]) == 2
    assert mock_cr.call_count == 1
    assert mock_jobs.call_count == 1
    cr_probe = next(p for p in res["telemetry_probes"] if p["domain"] == "serverless")
    bq_probe = next(p for p in res["telemetry_probes"] if p["domain"] == "bigquery")
    assert cr_probe["cloud_run_forensics"] == fake_cr
    assert bq_probe["top_bq_jobs"] == fake_jobs


def test_batch4_review_regressions():
    # Region preservation (single regions must not collapse to multi-regions)
    assert _resolve_bq_region("EU") == "region-eu"
    assert _resolve_bq_region("europe-west2") == "region-europe-west2"
    assert _resolve_bq_region("us-central1") == "region-us-central1"
    assert _resolve_bq_region("us") == "region-us"

    # Time-weighted storage units must not be relabelled as flat TB
    econ = compute_unit_economics(
        [
            {
                "project_id": "proj-a",
                "service": "BigQuery",
                "sku": "Active Logical Storage",
                "usage_unit": "gibibyte-months",
                "spike_day_cost": 1.0,
                "prev_day_cost": 0.5,
                "spike_day_usage": 50.0,
                "prev_day_usage": 25.0,
            }
        ]
    )
    assert econ[0]["unit_label"] == "gibibyte-months"

    # Invalid service_name rejected rather than widened to None
    scoped_ctx = _make_tool_context(allowed_projects=["proj-a"])
    bad_svc = get_cloud_run_forensics(
        days=7, project_id="proj-a", service_name='svc" OR 1=1', tool_context=scoped_ctx
    )
    assert "error" in bad_svc

    # get_spike_forensics must fail closed BEFORE reading session cache (B2)
    poisoned_cache = {"spike_forensics_2026-06-19_proj-secret_all_gross": {"secret": True}}
    unauth_ctx = _make_tool_context(allowed_projects=["proj-a"], state=poisoned_cache)
    blocked = forensics_tools.get_spike_forensics(
        date_str="2026-06-19", project_id="proj-secret", tool_context=unauth_ctx
    )
    assert blocked["data_access_logs_status"] == "no_permitted_projects"
    assert "secret" not in blocked

    # Pagination + sidecar cpuIdle=False in Cloud Run Admin v2
    page1 = MagicMock()
    page1.execute.return_value = {
        "nextPageToken": "tok-2",
        "services": [
            {
                "name": "projects/proj-dev/locations/europe-west2/services/svc-1",
                "template": {"containers": [{"resources": {"cpuIdle": True}}]},
            }
        ],
    }
    page2 = MagicMock()
    page2.execute.return_value = {
        "services": [
            {
                "name": "projects/proj-dev/locations/europe-west2/services/svc-2",
                "template": {
                    "containers": [
                        {"resources": {"cpuIdle": True}},
                        {"resources": {"cpuIdle": False}},
                    ]
                },
            }
        ],
    }
    mock_svcs = MagicMock()
    mock_svcs.list.return_value = page1
    mock_svcs.list_next.return_value = page2
    mock_run_api = MagicMock()
    mock_run_api.projects.return_value.locations.return_value.services.return_value = mock_svcs

    with (
        patch("google.auth.default", return_value=(MagicMock(), "proj-dev")),
        patch("googleapiclient.discovery.build", return_value=mock_run_api),
        patch("google.cloud.monitoring_v3.MetricServiceClient"),
        patch("google.cloud.logging.Client"),
    ):
        res = investigate_cloud_run_forensics(
            project_ids=["proj-dev"],
            start_time="2026-06-19T00:00:00Z",
            end_time="2026-06-19T23:59:59Z",
        )
    assert {c["service_name"] for c in res["service_configs"]} == {"svc-1", "svc-2"}
    assert [f["service_name"] for f in res["non_prod_waste_flags"]] == ["svc-2"]

    # Proto3 omitted cpuIdle when resources.limits is present means always-allocated CPU
    page_proto3 = MagicMock()
    page_proto3.execute.return_value = {
        "services": [
            {
                "name": "projects/proj-dev/locations/europe-west2/services/svc-omitted-cpu-idle",
                "template": {
                    "containers": [{"resources": {"limits": {"cpu": "1", "memory": "512Mi"}}}]
                },
            }
        ]
    }
    mock_svcs.list.return_value = page_proto3
    mock_svcs.list_next.return_value = None
    with (
        patch("google.auth.default", return_value=(MagicMock(), "proj-dev")),
        patch("googleapiclient.discovery.build", return_value=mock_run_api),
        patch("google.cloud.monitoring_v3.MetricServiceClient"),
        patch("google.cloud.logging.Client"),
    ):
        res_proto3 = investigate_cloud_run_forensics(
            project_ids=["proj-dev"],
            start_time="2026-06-19T00:00:00Z",
            end_time="2026-06-19T23:59:59Z",
        )
    assert res_proto3["non_prod_waste_flags"][0]["always_allocated_cpu"] is True


def test_root_cause_analyst_registers_batch4_tools():
    from finops_agent.agents.root_cause_analyst_agent import root_cause_analyst

    tool_names = {getattr(t, "__name__", str(t)) for t in root_cause_analyst.tools}
    assert "get_cloud_run_forensics" in tool_names
    assert "get_top_bigquery_cost_jobs" in tool_names


def test_build_google_api_client_sets_httplib2_socket_timeout():
    """Verify build_google_api_client wraps httplib2.Http with an explicit socket timeout."""
    import google_auth_httplib2
    from finops_agent.app_utils.serverless_forensics import build_google_api_client

    with patch("googleapiclient.discovery.build") as mock_build:
        build_google_api_client("recommender", "v1", MagicMock())
        build_google_api_client("recommender", "v1", MagicMock(), timeout_seconds=7)

    assert mock_build.call_count == 2
    first_http = mock_build.call_args_list[0].kwargs["http"]
    second_http = mock_build.call_args_list[1].kwargs["http"]
    assert isinstance(first_http, google_auth_httplib2.AuthorizedHttp)
    assert first_http.http.timeout == 15
    assert isinstance(second_http, google_auth_httplib2.AuthorizedHttp)
    assert second_http.http.timeout == 7
