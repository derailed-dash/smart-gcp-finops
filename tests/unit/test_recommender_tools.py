"""Unit tests for the GA Cloud Recommender API v1 tool (`recommender_tools.py`)."""

import time
from unittest.mock import MagicMock, patch

import pytest
from finops_agent.app_utils.recommender_tools import (
    _cost_dict_to_monthly_savings,
    _normalise_locations,
    get_cloud_recommendations,
)
from googleapiclient.errors import HttpError


def _make_ctx(allowed_projects: list[str] | None, state: dict | None = None) -> MagicMock:
    ctx = MagicMock()
    s = {} if state is None else state
    if allowed_projects is not None:
        s["allowed_projects"] = list(allowed_projects)
    ctx.state = s
    ctx.user_id = "user@example.com"
    return ctx


def _http_error(status: int, reason: str = "Forbidden") -> HttpError:
    resp = MagicMock()
    resp.status = status
    resp.reason = reason
    return HttpError(resp=resp, content=reason.encode())


def test_cost_dict_to_monthly_savings_handles_negative_units_and_nanos():
    """Verify Recommender negative cost deltas convert cleanly to positive monthly savings."""
    assert _cost_dict_to_monthly_savings(
        {"currencyCode": "GBP", "units": "-12", "nanos": -500_000_000}
    ) == (12.5, "GBP")
    assert _cost_dict_to_monthly_savings({"currencyCode": "USD", "units": "5", "nanos": 0}) == (
        -5.0,
        "USD",
    )
    assert _cost_dict_to_monthly_savings(None) == (0.0, "USD")


def test_get_cloud_recommendations_fails_closed_for_zero_and_disallowed_projects():
    """Verify zero allowed projects and out-of-scope project_ids never call the Recommender API."""
    empty_ctx = _make_ctx([])
    with patch("finops_agent.app_utils.recommender_tools.build_google_api_client") as mock_build:
        res_empty = get_cloud_recommendations(tool_context=empty_ctx)
        assert res_empty["status"] == "no_permitted_projects"
        assert res_empty["recommendations"] == []

        scoped_ctx = _make_ctx(["proj-allowed"])
        res_denied = get_cloud_recommendations(project_ids=["proj-secret"], tool_context=scoped_ctx)
        assert res_denied["status"] == "no_permitted_projects"
        assert any("outside allowed scope" in n for n in res_denied["api_notes"])
        mock_build.assert_not_called()


def test_get_cloud_recommendations_rejects_invalid_project_and_location():
    """Verify malformed project_ids and locations are rejected before API calls."""
    ctx = _make_ctx(["proj-a"])
    with patch("finops_agent.app_utils.recommender_tools.build_google_api_client") as mock_build:
        res_bad_proj = get_cloud_recommendations(project_ids=["bad;proj!"], tool_context=ctx)
        assert res_bad_proj["status"] == "no_permitted_projects"
        assert any("Ignored invalid project_id" in n for n in res_bad_proj["api_notes"])

        res_bad_loc = get_cloud_recommendations(
            project_ids=["proj-a"], locations=["../evil"], tool_context=ctx
        )
        assert res_bad_loc["status"] == "invalid_locations"
        assert any("Ignored invalid location" in n for n in res_bad_loc["api_notes"])
        mock_build.assert_not_called()


def test_get_cloud_recommendations_parses_paginates_and_sorts():
    """Verify pagination, savings conversion, target resource extraction, and sorting."""
    ctx = _make_ctx(["proj-a"])
    mock_service = MagicMock()
    list_mock = mock_service.projects.return_value.locations.return_value.recommenders.return_value.recommendations.return_value.list

    page1 = {
        "recommendations": [
            {
                "recommenderSubtype": "CHANGE_CPU_ALLOCATION",
                "priority": "P2",
                "description": "Switch Cloud Run service to CPU throttled",
                "lastRefreshTime": "2026-12-21T08:00:00Z",
                "primaryImpact": {
                    "category": "COST",
                    "costProjection": {
                        "cost": {"currencyCode": "USD", "units": "-10", "nanos": -250_000_000}
                    },
                },
                "content": {
                    "operationGroups": [
                        {
                            "operations": [
                                {"resource": "//run.googleapis.com/projects/proj-a/services/svc-1"}
                            ]
                        }
                    ]
                },
            }
        ],
        "nextPageToken": "tok-2",
    }
    page2 = {
        "recommendations": [
            {
                "recommenderSubtype": "IDLE_SQL",
                "priority": "P1",
                "description": "Idle Cloud SQL instance",
                "lastRefreshTime": "2026-12-21T08:00:00Z",
                "primaryImpact": {
                    "category": "COST",
                    "costProjection": {"cost": {"currencyCode": "USD", "units": "-45", "nanos": 0}},
                },
                "content": {
                    "operationGroups": [
                        {
                            "operations": [
                                {
                                    "resource": "//sqladmin.googleapis.com/projects/proj-a/instances/db1"
                                }
                            ]
                        }
                    ]
                },
            }
        ]
    }

    def fake_list(**kwargs):
        req = MagicMock()
        parent = kwargs["parent"]
        if parent.endswith("google.run.service.CostRecommender"):
            req.execute.return_value = page2 if kwargs.get("pageToken") == "tok-2" else page1
        else:
            req.execute.return_value = {"recommendations": []}
        return req

    list_mock.side_effect = fake_list

    with (
        patch("finops_agent.app_utils.recommender_tools.get_credentials", return_value=MagicMock()),
        patch(
            "finops_agent.app_utils.recommender_tools.build_google_api_client",
            return_value=mock_service,
        ),
    ):
        res = get_cloud_recommendations(
            project_ids=["proj-a"], locations=["europe-west1"], tool_context=ctx
        )

    assert res["status"] == "ok"
    assert res["source"] == "cloud_recommender_v1"
    assert res["recommendations_count"] == 2
    # Highest estimated_monthly_savings first
    assert res["recommendations"][0]["estimated_monthly_savings"] == 45.0
    assert res["recommendations"][0]["priority"] == "P1"
    assert res["recommendations"][0]["target_resources"] == [
        "//sqladmin.googleapis.com/projects/proj-a/instances/db1"
    ]
    assert res["recommendations"][1]["estimated_monthly_savings"] == 10.25


def test_get_cloud_recommendations_handles_http_errors_and_caches():
    """Verify 403/404 HttpErrors become api_notes without crashing and 120s cache reuses results."""
    ctx = _make_ctx(["proj-a"])
    mock_service = MagicMock()
    list_mock = mock_service.projects.return_value.locations.return_value.recommenders.return_value.recommendations.return_value.list

    def fake_list(**kwargs):
        req = MagicMock()
        parent = kwargs["parent"]
        if parent.endswith("google.run.service.CostRecommender"):
            req.execute.side_effect = _http_error(404, "Not Found")
        elif parent.endswith("google.bigquery.capacityCommitments.Recommender"):
            req.execute.side_effect = _http_error(403, "Forbidden")
        else:
            req.execute.return_value = {"recommendations": []}
        return req

    list_mock.side_effect = fake_list

    with (
        patch("finops_agent.app_utils.recommender_tools.get_credentials", return_value=MagicMock()),
        patch(
            "finops_agent.app_utils.recommender_tools.build_google_api_client",
            return_value=mock_service,
        ) as mock_build,
    ):
        res1 = get_cloud_recommendations(
            project_ids=["proj-a"], locations=["europe-west1"], tool_context=ctx
        )
        assert res1["status"] == "ok"
        assert any("HTTP 403" in n for n in res1["api_notes"])
        assert any("HTTP 404" in n for n in res1["api_notes"])
        assert mock_build.call_count == 1

        # Second call within 120s hits session cache (returns fresh copy with matching fields)
        res2 = get_cloud_recommendations(
            project_ids=["proj-a"], locations=["europe-west1"], tool_context=ctx
        )
        assert res2["recommendations"] == res1["recommendations"]
        assert res2["api_notes"] == res1["api_notes"]
        assert mock_build.call_count == 1

        # Expire cache and verify re-query happens
        cache_keys = [k for k in ctx.state if k.startswith("cloud_recommendations_")]
        assert len(cache_keys) == 1
        ctx.state[cache_keys[0]]["cached_at"] = time.time() - 200
        get_cloud_recommendations(
            project_ids=["proj-a"], locations=["europe-west1"], tool_context=ctx
        )
        assert mock_build.call_count == 2


def test_cloud_advisor_registers_get_cloud_recommendations():
    """Verify CloudAdvisor registers get_cloud_recommendations alongside Cloud Assist MCP."""
    from finops_agent.agents.cloud_advisor_agent import cloud_advisor

    tool_names = {getattr(t, "__name__", str(t)) for t in cloud_advisor.tools}
    assert "get_cloud_recommendations" in tool_names


@pytest.mark.parametrize("bad_role", ["roles/owner"])
def test_recommender_tool_docstring_mentions_least_privilege(bad_role):
    """Sanity check that recommender_tools docstrings reference roles/recommender.viewer."""
    import finops_agent.app_utils.recommender_tools as mod

    assert "roles/recommender.viewer" in (mod.__doc__ or "")
    assert bad_role not in (mod.__doc__ or "")


def test_cost_dict_to_monthly_savings_normalises_duration():
    """Verify non-30-day costProjection.duration scales proportionally to 30 days."""
    # 7 days saving $7 -> ~$30/30d
    assert _cost_dict_to_monthly_savings(
        {"currencyCode": "USD", "units": "-7", "nanos": 0},
        duration="604800s",
    ) == (30.0, "USD")
    # Standard 30-day projection stays unchanged
    assert _cost_dict_to_monthly_savings(
        {"currencyCode": "GBP", "units": "-20", "nanos": 0},
        duration="2592000s",
    ) == (20.0, "GBP")


def test_get_cloud_recommendations_fails_closed_when_allowed_projects_is_none():
    """Verify explicit project_ids still fail closed when allowed_projects is None."""
    ctx = _make_ctx(allowed_projects=None)
    with (
        patch(
            "finops_agent.app_utils.recommender_tools._resolve_allowed_projects",
            return_value=None,
        ),
        patch("finops_agent.app_utils.recommender_tools.build_google_api_client") as mock_build,
    ):
        res = get_cloud_recommendations(project_ids=["proj-a"], tool_context=ctx)
    assert res["status"] == "no_permitted_projects"
    assert res["recommendations"] == []
    mock_build.assert_not_called()


def test_get_cloud_recommendations_circuit_breaks_only_on_service_disabled():
    """Verify SERVICE_DISABLED 403 short-circuits the project, while recommender-specific 403 does not."""
    ctx_disabled = _make_ctx(["proj-a"])
    mock_service = MagicMock()
    list_mock = mock_service.projects.return_value.locations.return_value.recommenders.return_value.recommendations.return_value.list
    list_mock.return_value.execute.side_effect = _http_error(403, "SERVICE_DISABLED: API off")

    with (
        patch("finops_agent.app_utils.recommender_tools.get_credentials", return_value=MagicMock()),
        patch(
            "finops_agent.app_utils.recommender_tools.build_google_api_client",
            return_value=mock_service,
        ),
    ):
        res = get_cloud_recommendations(
            project_ids=["proj-a"], locations=["europe-west1"], tool_context=ctx_disabled
        )

    assert res["status"] == "ok"
    assert list_mock.call_count == 1
    assert any("short-circuiting" in n for n in res["api_notes"])

    # Scoped permission 403 (no SERVICE_DISABLED) must still check remaining recommenders
    ctx_scoped = _make_ctx(["proj-b"])
    mock_service2 = MagicMock()
    list_mock2 = mock_service2.projects.return_value.locations.return_value.recommenders.return_value.recommendations.return_value.list
    list_mock2.return_value.execute.side_effect = _http_error(403, "PERMISSION_DENIED")

    with (
        patch("finops_agent.app_utils.recommender_tools.get_credentials", return_value=MagicMock()),
        patch(
            "finops_agent.app_utils.recommender_tools.build_google_api_client",
            return_value=mock_service2,
        ),
    ):
        res2 = get_cloud_recommendations(
            project_ids=["proj-b"], locations=["europe-west1"], tool_context=ctx_scoped
        )

    assert res2["status"] == "ok"
    assert list_mock2.call_count > 1
    assert not any("short-circuiting" in n for n in res2["api_notes"])


def test_get_cloud_recommendations_parallel_partial_failure_isolation():
    """Verify one failing worker project does not crash or discard another project's results."""
    ctx = _make_ctx(["proj-good", "proj-bad"])
    mock_good_service = MagicMock()
    good_list = mock_good_service.projects.return_value.locations.return_value.recommenders.return_value.recommendations.return_value.list

    def fake_good_list(**kwargs):
        req = MagicMock()
        if kwargs["parent"].endswith("google.run.service.CostRecommender"):
            req.execute.return_value = {
                "recommendations": [
                    {
                        "priority": "P2",
                        "description": "Rightsize good service",
                        "primaryImpact": {
                            "category": "COST",
                            "costProjection": {
                                "cost": {"currencyCode": "USD", "units": "-15", "nanos": 0},
                                "duration": "2592000s",
                            },
                        },
                    }
                ]
            }
        else:
            req.execute.return_value = {"recommendations": []}
        return req

    good_list.side_effect = fake_good_list
    call_idx = {"n": 0}

    def fake_build(service_name, version, creds):
        call_idx["n"] += 1
        if call_idx["n"] == 2:
            raise RuntimeError("discovery fetch failed")
        return mock_good_service

    with (
        patch("finops_agent.app_utils.recommender_tools.get_credentials", return_value=MagicMock()),
        patch(
            "finops_agent.app_utils.recommender_tools.build_google_api_client",
            side_effect=fake_build,
        ),
    ):
        res = get_cloud_recommendations(
            project_ids=["proj-good", "proj-bad"],
            locations=["europe-west1"],
            tool_context=ctx,
        )

    assert res["status"] == "ok"
    assert res["recommendations_count"] == 1
    assert res["recommendations"][0]["estimated_monthly_savings"] == 15.0
    assert any("failed to initialise" in n for n in res["api_notes"])


def test_get_cloud_recommendations_auto_discovers_projects_and_handles_cred_error():
    """Verify project_ids=None uses top-spend projects (with sorted fallback) and handles credential errors."""
    ctx = _make_ctx(["proj-b", "proj-a"])
    mock_service = MagicMock()
    mock_service.projects.return_value.locations.return_value.recommenders.return_value.recommendations.return_value.list.return_value.execute.return_value = {
        "recommendations": []
    }

    with (
        patch(
            "finops_agent.app_utils.recommender_tools._get_recent_top_spend_projects",
            return_value=["proj-b"],
        ) as mock_top,
        patch("finops_agent.app_utils.recommender_tools.get_credentials", return_value=MagicMock()),
        patch(
            "finops_agent.app_utils.recommender_tools.build_google_api_client",
            return_value=mock_service,
        ),
    ):
        res_top = get_cloud_recommendations(locations=["europe-west1"], tool_context=ctx)
    assert res_top["checked_projects"] == ["proj-b"]
    mock_top.assert_called_once()

    # Fallback when recent top spend is empty
    ctx_fallback = _make_ctx(["proj-b", "proj-a"])
    with (
        patch(
            "finops_agent.app_utils.recommender_tools._get_recent_top_spend_projects",
            return_value=[],
        ),
        patch(
            "finops_agent.app_utils.recommender_tools.get_credentials",
            side_effect=RuntimeError("ADC unavailable"),
        ),
    ):
        res_cred = get_cloud_recommendations(locations=["europe-west1"], tool_context=ctx_fallback)
    assert res_cred["status"] == "credentials_error"
    assert res_cred["checked_projects"] == ["proj-a", "proj-b"]
    assert any("ADC unavailable" in n for n in res_cred["api_notes"])


def test_get_cloud_recommendations_isolates_input_notes_from_cache():
    """Verify caller-specific input_notes never bleed into or vanish across cache hits."""
    ctx = _make_ctx(["proj-a"])
    mock_service = MagicMock()
    mock_service.projects.return_value.locations.return_value.recommenders.return_value.recommendations.return_value.list.return_value.execute.return_value = {
        "recommendations": []
    }

    with (
        patch("finops_agent.app_utils.recommender_tools.get_credentials", return_value=MagicMock()),
        patch(
            "finops_agent.app_utils.recommender_tools.build_google_api_client",
            return_value=mock_service,
        ) as mock_build,
    ):
        res1 = get_cloud_recommendations(
            project_ids=["proj-a", "proj-secret"],
            locations=["europe-west1"],
            tool_context=ctx,
        )
        assert any("proj-secret" in n for n in res1["api_notes"])

        # Clean follow-up call hits cache and MUST NOT see 'proj-secret'
        res2 = get_cloud_recommendations(
            project_ids=["proj-a"],
            locations=["europe-west1"],
            tool_context=ctx,
        )
        assert mock_build.call_count == 1
        assert not any("proj-secret" in n for n in res2["api_notes"])

        # Cache-hitting call with a new out-of-scope project keeps its own note
        res3 = get_cloud_recommendations(
            project_ids=["proj-a", "proj-other-secret"],
            locations=["europe-west1"],
            tool_context=ctx,
        )
        assert mock_build.call_count == 1
        assert any("proj-other-secret" in n for n in res3["api_notes"])
        assert not any("proj-secret" in n for n in res3["api_notes"])


def test_get_cloud_recommendations_excludes_bq_multiregions_and_notes_truncation_and_currencies():
    """Verify eu/us skip regional recommenders, caps emit notes, and mixed currencies are flagged."""
    allowed = ["p1", "p2", "p3", "p4", "p5", "p6"]
    ctx = _make_ctx(allowed)
    mock_service = MagicMock()
    list_mock = mock_service.projects.return_value.locations.return_value.recommenders.return_value.recommendations.return_value.list
    seen_parents: list[str] = []

    def fake_list(**kwargs):
        parent = kwargs["parent"]
        seen_parents.append(parent)
        req = MagicMock()
        if (
            "projects/p1/locations/europe-west1/recommenders/google.run.service.CostRecommender"
            in parent
        ):
            req.execute.return_value = {
                "recommendations": [
                    {
                        "priority": "P2",
                        "description": "USD saving",
                        "primaryImpact": {
                            "category": "COST",
                            "costProjection": {"cost": {"currencyCode": "USD", "units": "-10"}},
                        },
                    }
                ]
            }
        elif (
            "projects/p2/locations/europe-west1/recommenders/google.run.service.CostRecommender"
            in parent
        ):
            req.execute.return_value = {
                "recommendations": [
                    {
                        "priority": "P2",
                        "description": "GBP saving",
                        "primaryImpact": {
                            "category": "COST",
                            "costProjection": {"cost": {"currencyCode": "GBP", "units": "-20"}},
                        },
                    }
                ]
            }
        else:
            req.execute.return_value = {"recommendations": []}
        return req

    list_mock.side_effect = fake_list

    with (
        patch("finops_agent.app_utils.recommender_tools.get_credentials", return_value=MagicMock()),
        patch(
            "finops_agent.app_utils.recommender_tools.build_google_api_client",
            return_value=mock_service,
        ),
    ):
        res = get_cloud_recommendations(
            project_ids=allowed,
            locations=[
                "eu",
                "us",
                "europe-west1",
                "us-central1",
                "asia-east1",
                "europe-west2",
                "europe-west4",
            ],
            tool_context=ctx,
        )

    assert res["mixed_currencies"] is True
    assert any("multiple currencies" in n for n in res["api_notes"])
    assert any("first 5 of 6" in n for n in res["api_notes"])
    assert any("first 4 of 5" in n for n in res["api_notes"])
    assert any("first 3 of 7" in n for n in res["api_notes"])
    assert not any(
        ("/locations/eu/" in p or "/locations/us/" in p) and "google.run." in p
        for p in seen_parents
    )


def test_normalise_locations_prioritises_bq_multiregions():
    """Verify eu/us multi-regions are prioritised ahead of regional locations for BigQuery."""
    regional, bq, invalid, trunc_notes = _normalise_locations(
        ["europe-west1", "europe-west2", "us-central1", "eu", "us"]
    )
    assert regional == ["europe-west1", "europe-west2", "us-central1"]
    assert bq == ["eu", "us", "europe-west1"]
    assert invalid == []
    assert any(
        "Capped BigQuery recommender locations to first 3 of 5: eu, us, europe-west1." in n
        for n in trunc_notes
    )


def test_get_cloud_recommendations_does_not_cache_timed_out_scan():
    """Verify timed-out scans are never written to session state cache."""
    ctx = _make_ctx(["proj-a"])
    mock_future = MagicMock()
    mock_future.result.side_effect = TimeoutError("timed out")
    mock_executor = MagicMock()
    mock_executor.submit.return_value = mock_future

    with (
        patch("finops_agent.app_utils.recommender_tools.get_credentials", return_value=MagicMock()),
        patch(
            "finops_agent.app_utils.recommender_tools.ThreadPoolExecutor",
            return_value=mock_executor,
        ),
    ):
        res = get_cloud_recommendations(
            project_ids=["proj-a"],
            locations=["europe-west1"],
            tool_context=ctx,
        )

    assert any("deadline" in n for n in res["api_notes"])
    assert not any(k.startswith("cloud_recommendations_") for k in ctx.state)
    mock_executor.shutdown.assert_called_once_with(wait=False, cancel_futures=True)
