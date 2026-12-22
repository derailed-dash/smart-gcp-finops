"""Unit tests for Cloud Billing Budgets status and breach evaluation."""

from unittest.mock import MagicMock, patch

import pytest
from finops_agent.app_utils.budget_tools import (
    clear_budget_status_cache,
    get_budget_status_and_alerts,
)


@pytest.fixture(autouse=True)
def _reset_budget_cache():
    clear_budget_status_cache()
    yield
    clear_budget_status_cache()


def test_budget_status_fails_closed_for_empty_and_unauthorised_scope():
    """Verify zero-project users and unauthorised project_id values fail closed before API calls."""
    ctx_empty = MagicMock()
    ctx_empty.state = {"allowed_projects": []}
    with patch("finops_agent.app_utils.budget_tools.build_google_api_client") as mock_api:
        res = get_budget_status_and_alerts(tool_context=ctx_empty)
    assert res["status"] == "no_permitted_projects"
    assert res["budgets"] == []
    mock_api.assert_not_called()

    ctx_scoped = MagicMock()
    ctx_scoped.state = {"allowed_projects": ["proj-a"]}
    with patch("finops_agent.app_utils.budget_tools.build_google_api_client") as mock_api:
        res2 = get_budget_status_and_alerts(project_id="proj-secret", tool_context=ctx_scoped)
    assert res2["status"] == "no_permitted_projects"
    mock_api.assert_not_called()


def test_budget_status_evaluates_breaches_credits_scoping_and_cache():
    """Verify threshold breach classification, credit treatment, project isolation, and refresh."""
    budgets_payload = {
        "budgets": [
            {
                "displayName": "proj-a-monthly-net",
                "budgetFilter": {
                    "projects": ["projects/111111"],
                    "creditTypesTreatment": "INCLUDE_ALL_CREDITS",
                },
                "amount": {"specifiedAmount": {"currencyCode": "GBP", "units": "100"}},
                "thresholdRules": [
                    {"thresholdPercent": 0.5, "spendBasis": "CURRENT_SPEND"},
                    {"thresholdPercent": 0.8, "spendBasis": "CURRENT_SPEND"},
                ],
                "notificationsRule": {"pubsubTopic": "projects/proj-a/topics/killswitch"},
            },
            {
                "displayName": "proj-a-ai-gross",
                "budgetFilter": {
                    "projects": ["projects/111111"],
                    "services": ["services/C7E2-9256-1C43"],
                    "creditTypesTreatment": "EXCLUDE_ALL_CREDITS",
                },
                "amount": {"specifiedAmount": {"currencyCode": "GBP", "units": "100"}},
                "thresholdRules": [
                    {"thresholdPercent": 0.5, "spendBasis": "CURRENT_SPEND"},
                    {"thresholdPercent": 0.9, "spendBasis": "FORECASTED_SPEND"},
                ],
            },
            {
                "displayName": "other-tenant-budget",
                "budgetFilter": {"projects": ["projects/999999"]},
                "amount": {"specifiedAmount": {"currencyCode": "GBP", "units": "50"}},
                "thresholdRules": [{"thresholdPercent": 0.5, "spendBasis": "CURRENT_SPEND"}],
            },
            {
                "displayName": "last-period-budget",
                "budgetFilter": {"projects": ["projects/111111"]},
                "amount": {"lastPeriodAmount": {}},
                "thresholdRules": [],
            },
            {
                "displayName": "quarterly-shared-budget",
                "budgetFilter": {
                    "projects": ["projects/111111", "projects/888888"],
                    "calendarPeriod": "QUARTER",
                },
                "amount": {"specifiedAmount": {"currencyCode": "GBP", "units": "300"}},
                "thresholdRules": [{"thresholdPercent": 0.5, "spendBasis": "CURRENT_SPEND"}],
            },
        ]
    }

    mock_budgets_api = MagicMock()
    mock_budgets_api.billingAccounts().budgets().list.return_value.execute.return_value = (
        budgets_payload
    )

    mock_crm_api = MagicMock()
    mock_crm_api.projects().get.return_value.execute.return_value = {"projectNumber": "111111"}

    def fake_build_api(service, version, creds):
        return mock_budgets_api if service == "billingbudgets" else mock_crm_api

    bq_rows = [
        {
            "project_id": "proj-a",
            "service_id": "C7E2-9256-1C43",
            "currency": "GBP",
            "gross_mtd": 85.0,
            "credit_amount": 0.0,
            "credit_type": None,
        },
        {
            "project_id": "proj-a",
            "service_id": "C7E2-9256-1C43",
            "currency": "GBP",
            "gross_mtd": 0.0,
            "credit_amount": -45.0,
            "credit_type": "PROMOTION",
        },
        {
            "project_id": "proj-other",
            "service_id": "C7E2-9256-1C43",
            "currency": "GBP",
            "gross_mtd": 500.0,
            "credit_amount": 0.0,
            "credit_type": None,
        },
    ]

    ctx = MagicMock()
    ctx.state = {"allowed_projects": ["proj-a"]}

    with (
        patch("finops_agent.app_utils.budget_tools.settings") as mock_settings,
        patch(
            "finops_agent.app_utils.budget_tools.google.auth.default",
            return_value=(MagicMock(), "proj-a"),
        ),
        patch(
            "finops_agent.app_utils.budget_tools.build_google_api_client",
            side_effect=fake_build_api,
        ),
        patch(
            "finops_agent.app_utils.budget_tools.execute_cached_bigquery_sql",
            return_value=bq_rows,
        ) as mock_bq,
    ):
        mock_settings.google_cloud_billing_account = "012345-6789AB-CDEF01"
        res = get_budget_status_and_alerts(tool_context=ctx)

        assert res["status"] == "ok"
        assert res["budgets_checked"] == 4  # other-tenant-budget excluded
        by_name = {b["display_name"]: b for b in res["budgets"]}
        assert "other-tenant-budget" not in by_name

        # Non-monthly & partial multi-project disclosures (clean grammar)
        q_b = by_name["quarterly-shared-budget"]
        assert "QUARTER" in q_b["scope_note"]
        assert "Spans 2 projects" in q_b["scope_note"]
        assert "Budget is spans" not in q_b["scope_note"]

        # Gross service-filtered budget: 85 / 100 = 85% -> BREACHED (>=50% actual)
        gross_b = by_name["proj-a-ai-gross"]
        assert gross_b["status"] == "BREACHED"
        assert gross_b["actual_mtd_spend"] == 85.0
        assert gross_b["pct_consumed"] == 85.0
        assert "Filtered to service(s): C7E2-9256-1C43" in gross_b["scope_note"]
        assert gross_b["days_to_100_pct"] is not None

        # Net budget: 40 / 100 = 40% (below 50% actual)
        net_b = by_name["proj-a-monthly-net"]
        assert net_b["actual_mtd_spend"] == 40.0
        assert net_b["has_pubsub_hook"] is True

        # Last-period budget handled cleanly
        assert by_name["last-period-budget"]["status"] == "LAST_PERIOD_AMOUNT"
        assert "history_note" in res
        assert mock_bq.call_count == 1

        # Second call hits cache (0 extra BQ calls)
        res_cached = get_budget_status_and_alerts(tool_context=ctx)
        assert res_cached == res
        assert mock_bq.call_count == 1

        # _force_refresh bypasses cache
        ctx.state["_force_refresh"] = True
        get_budget_status_and_alerts(tool_context=ctx)
        assert mock_bq.call_count == 2


def test_budget_status_handles_api_error_gracefully():
    """Verify Billing Budgets API errors return status='unavailable' with actionable note."""
    ctx = MagicMock()
    ctx.state = {"allowed_projects": ["proj-a"]}
    with (
        patch("finops_agent.app_utils.budget_tools.settings") as mock_settings,
        patch(
            "finops_agent.app_utils.budget_tools.google.auth.default",
            return_value=(MagicMock(), "proj-a"),
        ),
        patch(
            "finops_agent.app_utils.budget_tools.build_google_api_client",
            side_effect=RuntimeError("403 Forbidden"),
        ),
    ):
        mock_settings.google_cloud_billing_account = "012345-6789AB-CDEF01"
        res = get_budget_status_and_alerts(tool_context=ctx)

    assert res["status"] == "unavailable"
    assert res["budgets"] == []
    assert any("403 Forbidden" in n for n in res["api_notes"])


def test_budget_status_resolves_project_number_from_bigquery_without_crm():
    """Verify BigQuery project_number skips Cloud Resource Manager projects().get() calls."""
    budgets_payload = {
        "budgets": [
            {
                "displayName": "org-proj-budget",
                "budgetFilter": {
                    "projects": ["projects/222222"],
                    "creditTypesTreatment": "EXCLUDE_ALL_CREDITS",
                },
                "amount": {"specifiedAmount": {"currencyCode": "GBP", "units": "100"}},
                "thresholdRules": [{"thresholdPercent": 0.5, "spendBasis": "CURRENT_SPEND"}],
            },
        ]
    }
    mock_budgets_api = MagicMock()
    mock_budgets_api.billingAccounts().budgets().list.return_value.execute.return_value = (
        budgets_payload
    )

    built_services: list[str] = []

    def fake_build_api(service, version, creds):
        built_services.append(service)
        if service == "billingbudgets":
            return mock_budgets_api
        raise AssertionError(f"Unexpected API call: {service}")

    bq_rows = [
        {
            "project_id": "org-proj-a",
            "project_number": "222222",
            "service_id": "C7E2-9256-1C43",
            "currency": "GBP",
            "gross_mtd": 60.0,
            "credit_amount": 0.0,
            "credit_type": None,
        },
    ]

    ctx = MagicMock()
    ctx.state = {"allowed_projects": ["org-proj-a"]}

    with (
        patch("finops_agent.app_utils.budget_tools.settings") as mock_settings,
        patch(
            "finops_agent.app_utils.budget_tools.google.auth.default",
            return_value=(MagicMock(), "org-proj-a"),
        ),
        patch(
            "finops_agent.app_utils.budget_tools.build_google_api_client",
            side_effect=fake_build_api,
        ),
        patch(
            "finops_agent.app_utils.budget_tools.execute_cached_bigquery_sql",
            return_value=bq_rows,
        ),
    ):
        mock_settings.google_cloud_billing_account = "012345-6789AB-CDEF01"
        res = get_budget_status_and_alerts(tool_context=ctx)

    assert res["status"] == "ok"
    assert res["budgets_checked"] == 1
    assert res["budgets"][0]["display_name"] == "org-proj-budget"
    assert res["budgets"][0]["projects"] == ["org-proj-a"]
    assert res["budgets"][0]["status"] == "BREACHED"
    assert built_services == ["billingbudgets"]
    assert res["api_notes"] == []


def test_budget_status_currency_fallback_malformed_rules_and_bq_refresh_bucket():
    """Verify default_currency fallback, malformed thresholdPercent guards, and BQ cache buckets."""
    budgets_payload = {
        "budgets": [
            {
                "displayName": "usd-last-period",
                "budgetFilter": {"projects": ["projects/333333"]},
                "amount": {"lastPeriodAmount": {}},
                "thresholdRules": [],
            },
            {
                "displayName": "malformed-thresholds-zero-spend",
                "budgetFilter": {
                    "projects": ["projects/333333"],
                    "creditTypesTreatment": "EXCLUDE_ALL_CREDITS",
                },
                "amount": {"specifiedAmount": {"units": "100"}},
                "thresholdRules": [
                    "not-a-dict",
                    {},
                    {"thresholdPercent": None},
                    {"thresholdPercent": True},
                    {"thresholdPercent": 0},
                    {"thresholdPercent": -0.5},
                    {"thresholdPercent": 0.5, "spendBasis": "CURRENT_SPEND"},
                ],
            },
        ]
    }
    mock_budgets_api = MagicMock()
    mock_budgets_api.billingAccounts().budgets().list.return_value.execute.return_value = (
        budgets_payload
    )

    bq_rows = [
        {
            "project_id": "proj-usd",
            "project_number": "333333",
            "service_id": "C7E2-9256-1C43",
            "currency": "USD",
            "gross_mtd": 0.0,
            "credit_amount": 0.0,
            "credit_type": None,
        },
    ]

    ctx = MagicMock()
    ctx.state = {"allowed_projects": ["proj-usd"]}
    ctx.session = MagicMock(id="sess-42")
    ctx.user_id = "user-42"

    with (
        patch("finops_agent.app_utils.budget_tools.settings") as mock_settings,
        patch(
            "finops_agent.app_utils.budget_tools.google.auth.default",
            return_value=(MagicMock(), "proj-usd"),
        ),
        patch(
            "finops_agent.app_utils.budget_tools.build_google_api_client",
            return_value=mock_budgets_api,
        ),
        patch(
            "finops_agent.app_utils.budget_tools.execute_cached_bigquery_sql",
            return_value=bq_rows,
        ) as mock_bq,
    ):
        mock_settings.google_cloud_billing_account = "012345-6789AB-CDEF01"
        res = get_budget_status_and_alerts(tool_context=ctx)

        assert res["status"] == "ok"
        by_name = {b["display_name"]: b for b in res["budgets"]}
        assert by_name["usd-last-period"]["currency"] == "USD"
        malformed_b = by_name["malformed-thresholds-zero-spend"]
        assert malformed_b["currency"] == "USD"
        assert malformed_b["status"] == "OK"
        assert malformed_b["breached_thresholds"] == []

        first_session_id = mock_bq.call_args.kwargs["tool_context"].session.id
        assert first_session_id.startswith("sess-42-budget-t")
        assert "-r" not in first_session_id

        ctx.state["_force_refresh"] = True
        get_budget_status_and_alerts(tool_context=ctx)
        second_session_id = mock_bq.call_args.kwargs["tool_context"].session.id
        assert second_session_id.startswith("sess-42-budget-t")
        assert "-r" in second_session_id
        assert second_session_id != first_session_id


def test_budget_status_filters_services_and_specified_credits_accurately():
    """Verify service.id filtering and INCLUDE_SPECIFIED_CREDITS (excluding PROMOTION credits)."""
    budgets_payload = {
        "budgets": [
            {
                "displayName": "gemini-api-only",
                "budgetFilter": {
                    "projects": ["projects/990382"],
                    "services": ["services/AEFD-7695-64FA"],
                    "creditTypesTreatment": "EXCLUDE_ALL_CREDITS",
                },
                "amount": {"specifiedAmount": {"currencyCode": "GBP", "units": "20"}},
                "thresholdRules": [{"thresholdPercent": 0.5, "spendBasis": "CURRENT_SPEND"}],
            },
            {
                "displayName": "portfolio-specified-credits",
                "budgetFilter": {
                    "projects": ["projects/965324"],
                    "creditTypesTreatment": "INCLUDE_SPECIFIED_CREDITS",
                    "creditTypes": ["DISCOUNT", "FREE_TIER"],
                },
                "amount": {"specifiedAmount": {"currencyCode": "GBP", "units": "10"}},
                "thresholdRules": [{"thresholdPercent": 0.5, "spendBasis": "CURRENT_SPEND"}],
            },
            {
                "displayName": "labels-approx-budget",
                "budgetFilter": {
                    "projects": ["projects/965324"],
                    "labels": {"env": ["prod"]},
                    "creditTypesTreatment": "EXCLUDE_ALL_CREDITS",
                },
                "amount": {"specifiedAmount": {"currencyCode": "GBP", "units": "25"}},
                "thresholdRules": [{"thresholdPercent": 0.5, "spendBasis": "CURRENT_SPEND"}],
            },
            {
                "displayName": "specified-empty-fallback-and-unspecified-credit",
                "budgetFilter": {
                    "projects": ["projects/990382"],
                    "creditTypesTreatment": "INCLUDE_SPECIFIED_CREDITS",
                    "creditTypes": [],
                },
                "amount": {"specifiedAmount": {"currencyCode": "GBP", "units": "20"}},
                "thresholdRules": [{"thresholdPercent": 0.5, "spendBasis": "CURRENT_SPEND"}],
            },
        ]
    }
    mock_budgets_api = MagicMock()
    mock_budgets_api.billingAccounts().budgets().list.return_value.execute.return_value = (
        budgets_payload
    )

    bq_rows = [
        # dazbo-github-automation: £16.24 on Vertex AI (C7E2), £0 on Gemini API (AEFD)
        # Plus a £2.00 credit with credit_type=None (bucketed as UNSPECIFIED)
        {
            "project_id": "dazbo-github-automation",
            "project_number": "990382",
            "service_id": "C7E2-9256-1C43",
            "currency": "GBP",
            "gross_mtd": 16.24,
            "credit_amount": 0.0,
            "credit_type": None,
        },
        {
            "project_id": "dazbo-github-automation",
            "project_number": "990382",
            "service_id": "C7E2-9256-1C43",
            "currency": "GBP",
            "gross_mtd": 0.0,
            "credit_amount": -2.0,
            "credit_type": None,
        },
        # dazbo-portfolio: £9.36 gross, -£3.74 DISCOUNT, -£5.62 PROMOTION -> £5.62 with specified
        {
            "project_id": "dazbo-portfolio",
            "project_number": "965324",
            "service_id": "152E-C115-5142",
            "currency": "GBP",
            "gross_mtd": 9.36,
            "credit_amount": 0.0,
            "credit_type": None,
        },
        {
            "project_id": "dazbo-portfolio",
            "project_number": "965324",
            "service_id": "152E-C115-5142",
            "currency": "GBP",
            "gross_mtd": 0.0,
            "credit_amount": -3.74,
            "credit_type": "DISCOUNT",
        },
        {
            "project_id": "dazbo-portfolio",
            "project_number": "965324",
            "service_id": "152E-C115-5142",
            "currency": "GBP",
            "gross_mtd": 0.0,
            "credit_amount": -5.62,
            "credit_type": "PROMOTION",
        },
    ]

    ctx = MagicMock()
    ctx.state = {"allowed_projects": ["dazbo-github-automation", "dazbo-portfolio"]}

    with (
        patch("finops_agent.app_utils.budget_tools.settings") as mock_settings,
        patch(
            "finops_agent.app_utils.budget_tools.google.auth.default",
            return_value=(MagicMock(), "dazbo-github-automation"),
        ),
        patch(
            "finops_agent.app_utils.budget_tools.build_google_api_client",
            return_value=mock_budgets_api,
        ),
        patch(
            "finops_agent.app_utils.budget_tools.execute_cached_bigquery_sql",
            return_value=bq_rows,
        ) as mock_bq,
    ):
        mock_settings.google_cloud_billing_account = "012345-6789AB-CDEF01"
        res = get_budget_status_and_alerts(tool_context=ctx)

    executed_sql = mock_bq.call_args.kwargs["sql"]
    assert "UNION ALL" in executed_sql
    assert "UNNEST(b.credits)" in executed_sql

    by_name = {b["display_name"]: b for b in res["budgets"]}
    assert by_name["gemini-api-only"]["actual_mtd_spend"] == 0.0
    assert by_name["gemini-api-only"]["status"] == "OK"
    assert by_name["portfolio-specified-credits"]["actual_mtd_spend"] == 5.62
    assert by_name["portfolio-specified-credits"]["status"] == "BREACHED"
    assert "PROMOTION" not in by_name["portfolio-specified-credits"]["scope_note"]
    assert "verify exact Cloud Billing scope" in by_name["labels-approx-budget"]["scope_note"]
    fallback_b = by_name["specified-empty-fallback-and-unspecified-credit"]
    assert fallback_b["actual_mtd_spend"] == 14.24
    assert "treated as all credits" in fallback_b["scope_note"]
