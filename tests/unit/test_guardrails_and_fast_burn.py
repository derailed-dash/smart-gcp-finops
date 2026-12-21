"""Unit tests for Batch 5 cost-guardrail audits and proactive fast-burn alerting."""

import json
from unittest.mock import MagicMock, patch

import pytest
from finops_agent.app_utils.fast_burn_monitor import (
    dispatch_webhook_alert,
    evaluate_fast_burn,
    format_fast_burn_digest,
)
from finops_agent.app_utils.guardrails import audit_cost_guardrails


def _make_tool_context(allowed_projects=None, state=None):
    ctx = MagicMock()
    st = dict(state or {})
    if allowed_projects is not None:
        st["allowed_projects"] = allowed_projects
    ctx.state = st
    ctx.session = MagicMock(id="sess-1")
    return ctx


def test_audit_cost_guardrails_checks_budgets_run_bq_and_api_keys():
    build_calls: list[tuple[str, str]] = []

    def fake_build(service_name, version, credentials=None, http=None, cache_discovery=False):
        build_calls.append((service_name, version))
        api = MagicMock()

        if service_name == "billingbudgets":
            p1 = MagicMock()
            p1.execute.return_value = {
                "nextPageToken": "tok-2",
                "budgets": [
                    {
                        "name": "billingAccounts/000000-111111-222222/budgets/b1",
                        "displayName": "Proj A Budget",
                        "budgetFilter": {"projects": ["projects/100001"]},
                        "thresholdRules": [{"thresholdPercent": 1.0}],
                        "notificationsRule": {},  # missing Pub/Sub hook
                    }
                ],
            }
            p2 = MagicMock()
            p2.execute.return_value = {"budgets": []}
            budgets_res = api.billingAccounts.return_value.budgets.return_value
            budgets_res.list.return_value = p1
            budgets_res.list_next.return_value = p2

        elif service_name == "cloudresourcemanager":

            def fake_get_proj(projectId):
                req = MagicMock()
                num = "100001" if projectId == "proj-a-dev" else "100002"
                req.execute.return_value = {"projectId": projectId, "projectNumber": num}
                return req

            api.projects.return_value.get.side_effect = fake_get_proj

        elif service_name == "run":

            def fake_run_list(parent):
                req = MagicMock()
                if "proj-a-dev" in parent:
                    req.execute.return_value = {
                        "nextPageToken": "run-tok-2",
                        "services": [
                            {
                                "name": "projects/proj-a-dev/locations/europe-west2/services/svc-unbounded",
                                "template": {
                                    "scaling": {"minInstanceCount": 1},
                                    "timeout": "600s",
                                    "containers": [{"resources": {"cpuIdle": False}}],
                                },
                            }
                        ],
                    }
                else:
                    req.execute.return_value = {
                        "services": [
                            {
                                "name": "projects/proj-b-prd/locations/europe-west2/services/svc-high-max",
                                "template": {
                                    "scaling": {"maxInstanceCount": 150},
                                    "timeout": "120s",
                                    "containers": [{"resources": {"cpuIdle": True}}],
                                },
                            }
                        ]
                    }
                return req

            p_next = MagicMock()
            p_next.execute.return_value = {"services": []}
            svc_res = api.projects.return_value.locations.return_value.services.return_value
            svc_res.list.side_effect = fake_run_list
            svc_res.list_next.return_value = p_next

        elif service_name == "serviceusage":
            req = MagicMock()
            req.execute.return_value = {
                "metrics": [
                    {
                        "metric": "bigquery.googleapis.com/quota/query/usage",
                        "displayName": "Query usage per day",
                        "consumerQuotaLimits": [
                            {
                                "name": "projects/proj-a-dev/services/bigquery.googleapis.com/consumerQuotaMetrics/bigquery.googleapis.com%2Fquota%2Fquery%2Fusage/limits/%2Fd%2Fproject",
                                "quotaBuckets": [
                                    {"defaultLimit": "-1"}  # unlimited, no override
                                ],
                            }
                        ],
                    }
                ]
            }
            api.services.return_value.consumerQuotaMetrics.return_value.list.return_value = req

        elif service_name == "apikeys":
            p1 = MagicMock()
            p1.execute.return_value = {
                "nextPageToken": "key-tok-2",
                "keys": [
                    {
                        "name": "projects/proj-a-dev/locations/global/keys/key-1",
                        "uid": "uid-1",
                        "displayName": "Unrestricted Test Key",
                        "createTime": "2026-06-01T00:00:00Z",
                        "keyString": "AIzaSySUPERSECRETKEYVALUE123",
                        "restrictions": {},
                    }
                ],
            }
            p2 = MagicMock()
            p2.execute.return_value = {"keys": []}
            keys_res = api.projects.return_value.locations.return_value.keys.return_value
            keys_res.list.return_value = p1
            keys_res.list_next.return_value = p2

        return api

    mock_bq_rows = [
        {
            "project_id": "proj-a-dev",
            "job_id": "job-huge-1",
            "user_email": "analyst@example.com",
            "total_bytes_billed": 150 * (1024**3),  # 150 GiB
            "creation_time": "2026-12-19T12:00:00+00:00",
        }
    ]

    ctx = _make_tool_context(allowed_projects=["proj-a-dev", "proj-b-prd"])
    with (
        patch("google.auth.default", return_value=(MagicMock(), "proj-a-dev")),
        patch("googleapiclient.discovery.build", side_effect=fake_build),
        patch(
            "finops_agent.app_utils.guardrails._get_recent_top_spend_projects",
            return_value=["proj-a-dev", "proj-b-prd"],
        ),
        patch(
            "finops_agent.app_utils.guardrails.execute_cached_bigquery_sql",
            return_value=mock_bq_rows,
        ),
        patch("finops_agent.app_utils.guardrails.settings") as mock_settings,
    ):
        mock_settings.google_cloud_billing_account = "000000-111111-222222"
        mock_settings.google_cloud_billing_location = "US"
        mock_settings.google_cloud_billing_project = "proj-a-dev"
        res = audit_cost_guardrails(limit_projects=5, tool_context=ctx)

    assert res["status"] == "ok"
    assert res["target_projects"] == ["proj-a-dev", "proj-b-prd"]
    assert res["budgets_checked"] == 1

    # Isolated discovery client built per project/service (never shared across threads)
    assert build_calls.count(("run", "v2")) == 2
    assert build_calls.count(("apikeys", "v2")) == 2
    assert build_calls.count(("serviceusage", "v1beta1")) == 2

    serialised = json.dumps(res)
    assert "AIzaSySUPERSECRETKEYVALUE123" not in serialised
    assert "keyString" not in serialised

    categories = {f["category"] for f in res["findings"]}
    assert {"billing_budget", "cloud_run", "bigquery_quota", "api_key"}.issubset(categories)

    issues_text = " | ".join(f["issue"] for f in res["findings"])
    # Uncovered project proj-b-prd budget
    assert any(
        f["category"] == "billing_budget"
        and f["project_id"] == "proj-b-prd"
        and f["severity"] == "HIGH"
        for f in res["findings"]
    )
    # Missing Pub/Sub notification hook on b1
    assert "Pub/Sub" in issues_text
    # Cloud Run checks
    assert "maxInstanceCount" in issues_text
    assert "timeout" in issues_text.lower()
    assert "minInstanceCount=1" in issues_text
    assert "cpuIdle=False" in issues_text
    # BigQuery quota + 150 GiB scan
    assert "150" in issues_text
    # API key unrestricted
    assert any(f["category"] == "api_key" and f["severity"] == "HIGH" for f in res["findings"])
    # Sorted HIGH -> MEDIUM -> LOW
    sev_rank = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
    ranks = [sev_rank[f["severity"]] for f in res["findings"]]
    assert ranks == sorted(ranks)


def test_audit_cost_guardrails_fail_closed_scoping_and_cache():
    empty_ctx = _make_tool_context(allowed_projects=[])
    res_empty = audit_cost_guardrails(tool_context=empty_ctx)
    assert res_empty["status"] == "no_permitted_projects"
    assert res_empty["target_projects"] == []

    poisoned = {"cost_guardrails_proj-secret_5": {"status": "ok", "secret": True}}
    unauth_ctx = _make_tool_context(allowed_projects=["proj-a"], state=poisoned)
    res_unauth = audit_cost_guardrails(project_id="proj-secret", tool_context=unauth_ctx)
    assert res_unauth["status"] == "no_permitted_projects"
    assert "secret" not in res_unauth

    bad_ctx = _make_tool_context(allowed_projects=["proj-a"])
    res_bad = audit_cost_guardrails(project_id="proj; DROP TABLE", tool_context=bad_ctx)
    assert "error" in res_bad

    # Graceful 403 / API disabled handling + cache hit
    def failing_build(service_name, version, credentials=None, http=None, cache_discovery=False):
        raise RuntimeError(f"403 Permission denied for {service_name}")

    ctx = _make_tool_context(allowed_projects=["proj-a"])
    with (
        patch("google.auth.default", return_value=(MagicMock(), "proj-a")),
        patch("googleapiclient.discovery.build", side_effect=failing_build) as mock_build,
        patch(
            "finops_agent.app_utils.guardrails.execute_cached_bigquery_sql",
            side_effect=RuntimeError("403 bigquery.jobs.listAll"),
        ),
        patch("finops_agent.app_utils.guardrails.settings") as mock_settings,
    ):
        mock_settings.google_cloud_billing_account = "000000-111111-222222"
        mock_settings.google_cloud_billing_location = "US"
        mock_settings.google_cloud_billing_project = "proj-a"
        first = audit_cost_guardrails(project_id="proj-a", tool_context=ctx)
        call_count_after_first = mock_build.call_count
        second = audit_cost_guardrails(project_id="proj-a", tool_context=ctx)

    assert first["status"] == "ok"
    assert len(first["audit_notes"]) >= 1
    assert second == first
    assert mock_build.call_count == call_count_after_first


def test_infrastructure_auditor_registers_audit_cost_guardrails():
    from finops_agent.agent import root_agent
    from finops_agent.agents.infrastructure_auditor_agent import infrastructure_auditor

    tool_names = {getattr(t, "__name__", str(t)) for t in infrastructure_auditor.tools}
    assert "audit_cost_guardrails" in tool_names
    root_tool_names = {getattr(t, "name", getattr(t, "__name__", str(t))) for t in root_agent.tools}
    assert "audit_cost_guardrails" not in root_tool_names
    assert root_tool_names == {
        "billing_explorer",
        "infrastructure_auditor",
        "cloud_advisor",
        "knowledge_assistant",
        "root_cause_analyst",
    }


def test_evaluate_fast_burn_flags_api_error_and_bq_spikes():
    current_mon = [
        {
            "project_id": "proj-a",
            "service": "generativelanguage.googleapis.com",
            "method": "GenerateContent",
            "response_code_class": "2xx",
            "response_code": "200",
            "request_count": 1200,
        },
        {
            "project_id": "proj-a",
            "service": "run.googleapis.com",
            "method": "Invoke",
            "response_code_class": "5xx",
            "response_code": "503",
            "request_count": 40,
        },
        {
            "project_id": "proj-a",
            "service": "run.googleapis.com",
            "method": "Invoke",
            "response_code_class": "2xx",
            "response_code": "200",
            "request_count": 60,
        },
    ]
    baseline_mon = [
        {
            "project_id": "proj-a",
            "service": "generativelanguage.googleapis.com",
            "method": "GenerateContent",
            "response_code_class": "2xx",
            "response_code": "200",
            "request_count": 2300,  # ~100/hr across 23 baseline hours -> 12x spike
        },
    ]
    bq_res = {
        "status": "ok",
        "total_estimated_cost_usd": 12.5,
        "total_tb_billed": 2.0,
        "jobs": [
            {
                "project_id": "proj-a",
                "job_id": "job-burn-1",
                "user_email": "bot@example.com",
                "estimated_cost_usd": 12.5,
                "tb_billed": 2.0,
            }
        ],
    }

    call_idx = {"n": 0}

    def fake_mon(**kwargs):
        call_idx["n"] += 1
        return current_mon if call_idx["n"] == 1 else baseline_mon

    with (
        patch(
            "finops_agent.app_utils.fast_burn_monitor.query_service_monitoring_window",
            side_effect=fake_mon,
        ),
        patch(
            "finops_agent.app_utils.fast_burn_monitor.get_top_bigquery_cost_jobs",
            return_value=bq_res,
        ) as mock_bq_jobs,
    ):
        report = evaluate_fast_burn(
            project_ids=["proj-a"],
            lookback_hours=1,
            baseline_hours=24,
            bq_usd_threshold=5.0,
            api_req_multiplier=3.0,
            min_api_reqs=500,
            error_rate_threshold_pct=15.0,
            finsavant_url="https://finsavant.example.com",
        )

    assert mock_bq_jobs.call_args.kwargs["project_ids"] == ["proj-a"]

    alert_types = {a["alert_type"] for a in report["alerts"]}
    assert "api_volume_spike" in alert_types
    assert "error_rate_spike" in alert_types
    assert "bigquery_hourly_burn" in alert_types
    assert all("?prompt=" in a["deep_link"] for a in report["alerts"])

    digest = format_fast_burn_digest(report)
    assert "markdown" in digest and "api_volume_spike" in digest["markdown"]
    assert "slack_payload" in digest and "blocks" in digest["slack_payload"]
    assert "finsavant.example.com/?prompt=" in digest["markdown"]

    # Dry-run sends no HTTP request
    dry = dispatch_webhook_alert(digest, "https://hooks.example.com/abc", dry_run=True)
    assert dry == {"sent": False, "dry_run": True}

    # Non-HTTPS webhook rejected
    with pytest.raises(ValueError, match="https"):
        dispatch_webhook_alert(digest, "http://insecure.example.com/abc", dry_run=False)

    # Live POST with timeout
    fake_resp = MagicMock()
    fake_resp.status = 200
    fake_resp.__enter__.return_value = fake_resp
    with patch("urllib.request.urlopen", return_value=fake_resp) as mock_open:
        sent = dispatch_webhook_alert(digest, "https://hooks.example.com/abc", dry_run=False)
    assert sent["sent"] is True
    assert sent["status_code"] == 200
    assert mock_open.call_args.kwargs.get("timeout") == 10


def test_batch5_review_regressions():
    # 1. Failed projectNumber lookup must NOT emit false-positive HIGH uncovered-budget finding
    # 2. Missing/invalid thresholdPercent must NOT be coerced to 0.0 (must flag missing early warning)
    # 3. Service Usage pagination + overrideValue="-1" must NOT count as a custom cap
    def fake_build(service_name, version, credentials=None, http=None, cache_discovery=False):
        api = MagicMock()
        if service_name == "billingbudgets":
            req = MagicMock()
            req.execute.return_value = {
                "budgets": [
                    {
                        "displayName": "Bad Threshold Budget",
                        "budgetFilter": {"projects": ["projects/999999"]},
                        "thresholdRules": [{}],  # missing thresholdPercent
                        "notificationsRule": {"pubsubTopic": "projects/p/topics/t"},
                    },
                    {
                        "displayName": "Spend Cap Budget",
                        "budgetFilter": {"projects": ["projects/999999"]},
                        "spendCap": {"currencyCode": "GBP", "units": "100"},
                        "thresholdRules": [{"thresholdPercent": 0.5}],
                        "notificationsRule": {},  # pubsubTopic forbidden when spendCap is set
                    },
                ]
            }
            api.billingAccounts.return_value.budgets.return_value.list.return_value = req
        elif service_name == "cloudresourcemanager":
            api.projects.return_value.get.side_effect = RuntimeError("403 CRM denied")
        elif service_name == "run":
            req = MagicMock()
            req.execute.return_value = {"services": []}
            api.projects.return_value.locations.return_value.services.return_value.list.return_value = req
        elif service_name == "serviceusage":
            p1 = MagicMock()
            p1.execute.return_value = {"nextPageToken": "p2", "metrics": []}
            p2 = MagicMock()
            p2.execute.return_value = {
                "metrics": [
                    {
                        "displayName": "QueryUsagePerDay",
                        "consumerQuotaLimits": [
                            {"quotaBuckets": [{"consumerOverride": {"overrideValue": "-1"}}]}
                        ],
                    }
                ]
            }
            m_res = api.services.return_value.consumerQuotaMetrics.return_value
            m_res.list.return_value = p1
            m_res.list_next.return_value = p2
        elif service_name == "apikeys":
            req = MagicMock()
            req.execute.return_value = {"keys": []}
            api.projects.return_value.locations.return_value.keys.return_value.list.return_value = (
                req
            )
        return api

    ctx = _make_tool_context(allowed_projects=["proj-unresolvable"])
    with (
        patch("google.auth.default", return_value=(MagicMock(), "proj-unresolvable")),
        patch("googleapiclient.discovery.build", side_effect=fake_build),
        patch("finops_agent.app_utils.guardrails.execute_cached_bigquery_sql", return_value=[]),
        patch("finops_agent.app_utils.guardrails.settings") as mock_settings,
    ):
        mock_settings.google_cloud_billing_account = "000000-111111-222222"
        mock_settings.google_cloud_billing_location = "US"
        mock_settings.google_cloud_billing_project = "proj-unresolvable"
        res = audit_cost_guardrails(project_id="proj-unresolvable", tool_context=ctx)

    # No false-positive HIGH uncovered-budget finding when CRM lookup failed
    assert not any(
        f["category"] == "billing_budget"
        and f["project_id"] == "proj-unresolvable"
        and f["severity"] == "HIGH"
        for f in res["findings"]
    )
    # Missing thresholdPercent flagged
    assert any("below 100%" in f["issue"] for f in res["findings"])
    # Spend Cap budget must NOT be flagged for missing Pub/Sub notification hook
    assert not any(
        f["resource"] == "Spend Cap Budget" and "Pub/Sub" in f["issue"] for f in res["findings"]
    )
    # Paginated serviceusage + -1 override still flagged as no custom cap
    assert any(f["category"] == "bigquery_quota" for f in res["findings"])

    # 4. fast_burn_monitor handles total_tb_billed=None and escapes Slack mrkdwn
    digest = format_fast_burn_digest(
        {
            "checked_at": "2026-12-20T15:00:00Z",
            "target_projects": ["proj-a"],
            "alerts": [
                {
                    "alert_type": "api_volume_spike",
                    "severity": "HIGH",
                    "summary": "A & B <tag>",
                    "deep_link": "https://finsavant.example.com/?prompt=hi",
                }
            ],
        }
    )
    slack_text = digest["slack_payload"]["blocks"][1]["text"]["text"]
    assert "A &amp; B &lt;tag&gt;" in slack_text
    assert "<https://finsavant.example.com/?prompt=hi|Investigate in FinSavant>" in slack_text

    # Relative deep link must not be wrapped in Slack angle-bracket mrkdwn hyperlink
    rel_digest = format_fast_burn_digest(
        {
            "checked_at": "2026-12-20T15:00:00Z",
            "target_projects": ["proj-a"],
            "alerts": [
                {
                    "alert_type": "api_volume_spike",
                    "severity": "HIGH",
                    "summary": "Local check",
                    "deep_link": "/?prompt=hi",
                }
            ],
        }
    )
    rel_slack = rel_digest["slack_payload"]["blocks"][1]["text"]["text"]
    assert "</?prompt=hi|" not in rel_slack
    assert "Investigate in FinSavant" not in rel_slack

    with (
        patch(
            "finops_agent.app_utils.fast_burn_monitor.query_service_monitoring_window",
            return_value=[],
        ),
        patch(
            "finops_agent.app_utils.fast_burn_monitor.get_top_bigquery_cost_jobs",
            return_value={"total_estimated_cost_usd": 10.0, "total_tb_billed": None, "jobs": []},
        ),
    ):
        report = evaluate_fast_burn(project_ids=["proj-a"], bq_usd_threshold=5.0)
    assert "0.00 TiB" in report["alerts"][0]["summary"]

    # 5. get_top_bigquery_cost_jobs(project_ids=...) queries explicitly without billing-export discovery
    from finops_agent.app_utils.serverless_forensics import get_top_bigquery_cost_jobs

    multi_ctx = _make_tool_context(allowed_projects=["proj-a", "proj-b"])
    with (
        patch(
            "finops_agent.app_utils.serverless_forensics._get_recent_top_spend_projects",
            side_effect=AssertionError("should not invoke billing-export discovery"),
        ),
        patch(
            "finops_agent.app_utils.serverless_forensics.execute_cached_bigquery_sql",
            return_value=[],
        ) as mock_bq,
    ):
        multi_res = get_top_bigquery_cost_jobs(
            hours=1, project_ids=["proj-a", "proj-b"], tool_context=multi_ctx
        )
    assert multi_res["status"] == "ok"
    assert multi_res["target_projects"] == ["proj-a", "proj-b"]
    assert mock_bq.call_count == 2

    # 6. fast_burn_monitor surfaces BQ project_errors even when alerts == []
    with (
        patch(
            "finops_agent.app_utils.fast_burn_monitor.query_service_monitoring_window",
            return_value=[],
        ),
        patch(
            "finops_agent.app_utils.fast_burn_monitor.get_top_bigquery_cost_jobs",
            return_value={
                "total_estimated_cost_usd": 0.0,
                "total_tb_billed": 0.0,
                "jobs": [],
                "project_errors": ["proj-a (region-us): 403 bigquery.jobs.listAll"],
            },
        ),
    ):
        err_report = evaluate_fast_burn(project_ids=["proj-a"], bq_usd_threshold=5.0)
    assert err_report["alerts"] == []
    assert err_report["bigquery_summary"]["project_errors"] == [
        "proj-a (region-us): 403 bigquery.jobs.listAll"
    ]
    err_digest = format_fast_burn_digest(err_report)
    assert "Audit / Permission Warnings" in err_digest["markdown"]
    assert "bigquery.jobs.listAll" in err_digest["markdown"]
    assert "1 warning(s)" in err_digest["slack_payload"]["text"]
    assert "###" not in err_digest["slack_payload"]["blocks"][0]["text"]["text"]
    assert (
        "*FinSavant Fast-Burn Alert Digest"
        in err_digest["slack_payload"]["blocks"][0]["text"]["text"]
    )

    # 7. get_top_bigquery_cost_jobs cache expires after 120s TTL bucket flips
    ttl_ctx = _make_tool_context(allowed_projects=["proj-a"])
    with (
        patch("finops_agent.app_utils.serverless_forensics.time.time", return_value=1000.0),
        patch(
            "finops_agent.app_utils.serverless_forensics.execute_cached_bigquery_sql",
            return_value=[],
        ) as mock_ttl_bq,
    ):
        get_top_bigquery_cost_jobs(hours=24, project_id="proj-a", tool_context=ttl_ctx)
        get_top_bigquery_cost_jobs(hours=24, project_id="proj-a", tool_context=ttl_ctx)
        assert mock_ttl_bq.call_count == 1
    with (
        patch("finops_agent.app_utils.serverless_forensics.time.time", return_value=1200.0),
        patch(
            "finops_agent.app_utils.serverless_forensics.execute_cached_bigquery_sql",
            return_value=[],
        ) as mock_ttl_bq2,
    ):
        get_top_bigquery_cost_jobs(hours=24, project_id="proj-a", tool_context=ttl_ctx)
        assert mock_ttl_bq2.call_count == 1
    # Stable state key overwrites in place rather than leaking expired TTL-bucket keys
    bq_state_keys = [k for k in ttl_ctx.state if k.startswith("top_bq_jobs_")]
    assert len(bq_state_keys) == 1

    # 8. Service-scoped budget (empty projects, non-empty services) must NOT count as account-wide
    #    and consumerOverride with overrideValue=None must NOT count as a custom cap.
    def fake_build_scoped(
        service_name, version, credentials=None, http=None, cache_discovery=False
    ):
        api = MagicMock()
        if service_name == "billingbudgets":
            req = MagicMock()
            req.execute.return_value = {
                "budgets": [
                    {
                        "displayName": "Gemini Only Budget",
                        "budgetFilter": {
                            "projects": ["projects/424242"],
                            "services": ["services/A1E8-BE35-7EBC"],
                        },
                        "thresholdRules": [{"thresholdPercent": 0.5}],
                        "notificationsRule": {"pubsubTopic": "projects/p/topics/t"},
                    },
                    {
                        "displayName": "Label Scoped Budget",
                        "budgetFilter": {
                            "labels": {"env": ["sandbox"]},
                        },
                        "thresholdRules": [{"thresholdPercent": 0.5}],
                        "notificationsRule": {"pubsubTopic": "projects/p/topics/t"},
                    },
                ]
            }
            api.billingAccounts.return_value.budgets.return_value.list.return_value = req
        elif service_name == "cloudresourcemanager":
            req = MagicMock()
            req.execute.return_value = {"projectId": "proj-scoped", "projectNumber": "424242"}
            api.projects.return_value.get.return_value = req
        elif service_name == "run":
            req = MagicMock()
            req.execute.return_value = {"services": []}
            api.projects.return_value.locations.return_value.services.return_value.list.return_value = req
        elif service_name == "serviceusage":
            req = MagicMock()
            req.execute.return_value = {
                "metrics": [
                    {
                        "metric": "bigquery.googleapis.com/quota/query/usage",
                        "displayName": "Query usage per day",
                        "consumerQuotaLimits": [
                            {"quotaBuckets": [{"consumerOverride": {"overrideValue": None}}]}
                        ],
                    }
                ]
            }
            api.services.return_value.consumerQuotaMetrics.return_value.list.return_value = req
        elif service_name == "apikeys":
            req = MagicMock()
            req.execute.return_value = {"keys": []}
            api.projects.return_value.locations.return_value.keys.return_value.list.return_value = (
                req
            )
        return api

    scoped_ctx = _make_tool_context(allowed_projects=["proj-scoped"])
    with (
        patch("google.auth.default", return_value=(MagicMock(), "proj-scoped")),
        patch("googleapiclient.discovery.build", side_effect=fake_build_scoped),
        patch("finops_agent.app_utils.guardrails.execute_cached_bigquery_sql", return_value=[]),
        patch("finops_agent.app_utils.guardrails.settings") as mock_settings,
    ):
        mock_settings.google_cloud_billing_account = "000000-111111-222222"
        mock_settings.google_cloud_billing_location = "US"
        mock_settings.google_cloud_billing_project = "proj-scoped"
        scoped_res = audit_cost_guardrails(project_id="proj-scoped", tool_context=scoped_ctx)

    assert any(
        f["category"] == "billing_budget"
        and f["project_id"] == "proj-scoped"
        and f["severity"] == "HIGH"
        for f in scoped_res["findings"]
    )
    assert any(f["category"] == "bigquery_quota" for f in scoped_res["findings"])
