"""
Description: Unit tests for Batch 3 Gemini & Agentic AI spend forensics.
Why: Validates AI SKU token-category parsing, multiplier detection (cache hit ratio,
     output/thinking ratio, >200k long-context cliff, model-tier drift), dark AI spend
     label hygiene, API-key/caller attribution with 429/5xx retry-storm detection,
     fail-closed scoping, spike enrichment, and RootCauseAnalyst tool registration.
"""

from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def mock_context():
    ctx = MagicMock()
    ctx.user_id = None
    ctx.state = {"allowed_projects": ["proj-ai", "proj-other"]}
    return ctx


def test_parse_ai_sku_categories_context_and_model_tiers():
    """Verify AI SKU parsing classifies cached, thinking, output, input, grounding, media, context, and tier accurately."""
    from finops_agent.app_utils.ai_forensics import parse_ai_sku

    cached = parse_ai_sku("Gemini 4 Neon Cached Input Tokens")
    assert cached["category"] == "cached"
    assert cached["model_tier"] == "frontier_pro"
    assert cached["context_tier"] == "standard"

    thinking = parse_ai_sku("Gemini 4 Neon Thinking Tokens (>200k context)")
    assert thinking["category"] == "thinking"
    assert thinking["context_tier"] == "long_context_gt_200k"
    assert thinking["model_tier"] == "frontier_pro"

    output = parse_ai_sku("Gemini Helium Output Tokens")
    assert output["category"] == "output"
    assert output["model_tier"] == "fast_flash"

    inp = parse_ai_sku("Gemini Helium Input Tokens")
    assert inp["category"] == "input"
    assert inp["model_tier"] == "fast_flash"

    grounding = parse_ai_sku("Grounding with Google Search")
    assert grounding["category"] == "grounding"

    veo = parse_ai_sku("Veo 3 Video Generation")
    assert veo["category"] == "media"
    assert veo["model_tier"] == "media_gen"

    imagen = parse_ai_sku("Imagen 4 Image Generation")
    assert imagen["category"] == "media"
    assert imagen["model_tier"] == "media_gen"


def test_analyse_ai_sku_economics_multipliers_and_dark_spend():
    """Verify category shares, cache hit ratio, output/thinking ratios, >200k cliff, tier drift, and dark AI spend."""
    from finops_agent.app_utils.ai_forensics import analyse_ai_sku_economics

    rows = [
        {
            "sku_description": "Gemini 4 Neon Input Tokens",
            "cost": 10.0,
            "prev_cost": 1.0,
            "usage_amount": 800_000.0,
            "prev_usage_amount": 100_000.0,
            "labels_json": '[{"key":"app","value":"finsavant"},{"key":"env","value":"prod"}]',
            "system_labels_json": '[{"key":"goog-vertex-ai-model","value":"gemini-4-neon"}]',
        },
        {
            "sku_description": "Gemini 4 Neon Cached Input Tokens",
            "cost": 2.0,
            "prev_cost": 0.5,
            "usage_amount": 200_000.0,
            "prev_usage_amount": 50_000.0,
            "labels_json": '[{"key":"app","value":"finsavant"},{"key":"env","value":"prod"}]',
            "system_labels_json": '[{"key":"goog-vertex-ai-model","value":"gemini-4-neon"}]',
        },
        {
            "sku_description": "Gemini 4 Neon Thinking Tokens (>200k context)",
            "cost": 50.0,
            "prev_cost": 1.0,
            "usage_amount": 1_000_000.0,
            "prev_usage_amount": 20_000.0,
            "labels_json": "[]",
            "system_labels_json": "[]",
        },
        {
            "sku_description": "Gemini Helium Output Tokens",
            "cost": 8.0,
            "prev_cost": 20.0,
            "usage_amount": 500_000.0,
            "prev_usage_amount": 1_200_000.0,
            "labels_json": "[]",
            "system_labels_json": "[]",
        },
    ]

    result = analyse_ai_sku_economics(rows)
    assert result["total_cost"] == 70.0
    assert result["category_breakdown"]["input"]["cost"] == 10.0
    assert result["category_breakdown"]["cached"]["cost"] == 2.0
    assert result["category_breakdown"]["thinking"]["cost"] == 50.0
    assert result["category_breakdown"]["output"]["cost"] == 8.0

    mult = result["multipliers"]
    # 200k cached / (800k input + 200k cached) = 0.2 (20%)
    assert mult["effective_cache_hit_ratio"] == pytest.approx(0.2, abs=1e-4)
    # Output (8) + Thinking (50) = 58 vs Input (10) => 5.8x
    assert mult["output_to_input_cost_ratio"] == pytest.approx(5.8, abs=1e-3)
    assert mult["thinking_cost_share_pct"] == pytest.approx((50.0 / 70.0) * 100.0, abs=0.1)
    assert mult["runaway_output_or_thinking"] is True

    assert mult["long_context_exposure"]["cost"] == 50.0
    assert mult["long_context_exposure"]["share_pct"] == pytest.approx(
        (50.0 / 70.0) * 100.0, abs=0.1
    )
    assert mult["long_context_exposure"]["flagged"] is True

    assert mult["model_tier_drift"]["frontier_pro_share_delta_pp"] >= 10.0
    assert mult["model_tier_drift"]["flagged"] is True

    dark = result["dark_ai_spend"]
    assert dark["unlabelled_cost"] == 58.0
    assert dark["unlabelled_pct"] == pytest.approx((58.0 / 70.0) * 100.0, abs=0.1)
    assert result["label_breakdown"]["app=finsavant"] == 12.0
    assert result["system_label_breakdown"]["goog-vertex-ai-model=gemini-4-neon"] == 12.0


def test_analyse_ai_caller_attribution_and_retry_storm():
    """Verify credential/principal attribution and 429/5xx retry-storm detection."""
    from finops_agent.app_utils.ai_forensics import analyse_ai_caller_attribution

    monitoring_metrics = [
        {
            "project_id": "proj-ai",
            "service": "generativelanguage.googleapis.com",
            "method": "GenerateContent",
            "response_code_class": "4xx",
            "response_code": "429",
            "credential_id": "apikey:key-1",
            "request_count": 40,
        },
        {
            "project_id": "proj-ai",
            "service": "generativelanguage.googleapis.com",
            "method": "GenerateContent",
            "response_code_class": "2xx",
            "response_code": "200",
            "credential_id": "apikey:key-1",
            "request_count": 60,
        },
    ]
    audit_findings = [
        {
            "project_id": "proj-ai",
            "service": "aiplatform.googleapis.com",
            "method": "GenerateContent",
            "principal": "bot@proj.iam.gserviceaccount.com",
            "call_count": 15,
            "error_count": 3,
        }
    ]

    attr = analyse_ai_caller_attribution(monitoring_metrics, audit_findings)
    assert attr["credential_attribution"][0]["credential_id"] == "apikey:key-1"
    assert attr["credential_attribution"][0]["request_count"] == 100
    assert attr["principal_attribution"][0]["principal"] == "bot@proj.iam.gserviceaccount.com"
    assert attr["retry_storm"]["detected"] is True
    assert attr["retry_storm"]["error_rate_pct"] == pytest.approx(40.0, abs=0.1)
    assert attr["retry_storm"]["rate_limit_429_count"] == 40


def test_get_ai_spend_forensics_sql_scoping_and_caching(mock_context):
    """Verify SQL hygiene, labels/system_labels, net basis, injection rejection, caching, and fail-closed scoping."""
    from finops_agent.app_utils.ai_forensics import get_ai_spend_forensics

    seen_sqls: list[str] = []

    def fake_bq(sql, tool_context=None):
        seen_sqls.append(sql)
        return [
            {
                "project_id": "proj-ai",
                "service_description": "Gemini API",
                "sku_description": "Gemini 4 Neon Output Tokens",
                "cost": 25.0,
                "prev_cost": 5.0,
                "usage_amount": 500_000.0,
                "prev_usage_amount": 100_000.0,
                "labels_json": "[]",
                "system_labels_json": "[]",
                "currency": "GBP",
            }
        ]

    mock_audit = {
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
            "finops_agent.app_utils.ai_forensics.execute_cached_bigquery_sql", side_effect=fake_bq
        ) as mock_bq,
        patch(
            "finops_agent.app_utils.ai_forensics.query_service_monitoring_window", return_value=[]
        ),
        patch(
            "finops_agent.app_utils.ai_forensics.query_service_audit_logs_window",
            return_value=mock_audit,
        ),
    ):
        res = get_ai_spend_forensics(
            days=7,
            project_id="proj-ai",
            cost_basis="net",
            tool_context=mock_context,
        )
        assert len(seen_sqls) == 1
        sql = seen_sqls[0]
        assert "export_time >=" in sql
        assert "cost_type NOT IN ('tax', 'adjustment')" in sql
        assert "TO_JSON_STRING(labels)" in sql
        assert "TO_JSON_STRING(system_labels)" in sql
        assert "UNNEST(credits)" in sql
        assert "project.id = 'proj-ai'" in sql
        assert "ORDER BY GREATEST(cost, prev_cost) DESC" in sql
        assert "DATE(usage_start_time) > DATE_SUB(CURRENT_DATE(), INTERVAL 7 DAY)" in sql
        assert "DATE(usage_start_time) <= DATE_SUB(CURRENT_DATE(), INTERVAL 7 DAY)" in sql
        assert res["cost_basis"] == "net"
        assert res["rows_truncated"] is False
        assert res["includes_partial_today"] is True
        assert res["ai_sku_economics"]["total_cost"] == 25.0
        assert res["data_access_logs_status"] == "no_entries_may_be_disabled"

        # Second call hits cache
        cached = get_ai_spend_forensics(
            days=7,
            project_id="proj-ai",
            cost_basis="net",
            tool_context=mock_context,
        )
        assert cached == res
        assert mock_bq.call_count == 1

        # Reject invalid project_id
        bad = get_ai_spend_forensics(project_id="bad'; DROP TABLE x;--", tool_context=mock_context)
        assert "error" in bad

    # Fail-closed when allowed_projects is empty
    empty_ctx = MagicMock()
    empty_ctx.user_id = None
    empty_ctx.state = {"allowed_projects": []}
    with patch("finops_agent.app_utils.ai_forensics.execute_cached_bigquery_sql") as mock_bq_empty:
        empty_res = get_ai_spend_forensics(days=7, tool_context=empty_ctx)
        assert empty_res["target_projects"] == []
        mock_bq_empty.assert_not_called()


def test_get_spike_forensics_enriches_gemini_ai_spikes(mock_context):
    """Verify get_spike_forensics attaches ai_sku_economics and probe caller_attribution for gemini_ai spikes."""
    from finops_agent.app_utils.forensics_tools import get_spike_forensics

    sku_rows = [
        {
            "project_id": "proj-ai",
            "service_description": "Gemini API",
            "sku_description": "Gemini 4 Neon Output Tokens",
            "usage_unit": "tokens",
            "labels_json": "[]",
            "spike_day_cost": 40.0,
            "prev_day_cost": 5.0,
            "spike_day_usage": 1_000_000.0,
            "prev_day_usage": 100_000.0,
            "currency": "GBP",
        }
    ]
    hourly_rows = [{"usage_hour": "2026-12-19T14:00:00Z", "hourly_cost": 40.0}]

    def fake_bq(sql, tool_context=None):
        if "TIMESTAMP_TRUNC(usage_start_time, HOUR)" in sql:
            return hourly_rows
        return sku_rows

    mon_metrics = [
        {
            "project_id": "proj-ai",
            "service": "generativelanguage.googleapis.com",
            "method": "GenerateContent",
            "response_code_class": "4xx",
            "response_code": "429",
            "credential_id": "apikey:spike-key",
            "request_count": 25,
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
            return_value=mon_metrics,
        ),
        patch(
            "finops_agent.app_utils.forensics_tools.query_service_audit_logs_window",
            return_value=clean_audit,
        ),
    ):
        res = get_spike_forensics(date_str="2026-12-19", tool_context=mock_context)

    assert res["primary_domain"] == "gemini_ai"
    assert "ai_sku_economics" in res
    assert res["ai_sku_economics"]["category_breakdown"]["output"]["cost"] == 40.0
    assert "caller_attribution" in res["telemetry_probes"][0]
    assert (
        res["telemetry_probes"][0]["caller_attribution"]["retry_storm"]["rate_limit_429_count"]
        == 25
    )


def test_root_cause_analyst_registers_get_ai_spend_forensics():
    """Verify RootCauseAnalyst and BFF TOOL_FRIENDLY_NAMES register get_ai_spend_forensics."""
    from finops_agent.agents.root_cause_analyst_agent import root_cause_analyst

    from bff.fast_api_app import TOOL_FRIENDLY_NAMES

    tool_names = {getattr(t, "__name__", str(t)) for t in root_cause_analyst.tools}
    assert "get_ai_spend_forensics" in tool_names
    assert "get_ai_spend_forensics" in TOOL_FRIENDLY_NAMES


def test_ai_forensics_review_regressions(mock_context):
    """Regressions for Critical #1 (scoped SQL filter pushdown contradiction), High #2 (word boundaries
    and audio token category), High #3 (non-429 4xx excluded from retry storms), Medium #5/#6, and null labels."""
    from finops_agent.app_utils.ai_forensics import (
        analyse_ai_caller_attribution,
        analyse_ai_sku_economics,
        get_ai_spend_forensics,
        parse_ai_sku,
    )
    from finops_agent.app_utils.billing_common import parse_billing_labels

    # High #2: "Prompt" must NOT match frontier_pro; "Audio Input" stays input; cache storage separated
    flash_prompt = parse_ai_sku("Gemini Helium Prompt Input")
    assert flash_prompt["model_tier"] == "fast_flash"
    assert flash_prompt["category"] == "input"
    audio_input = parse_ai_sku("Gemini Audio Input Tokens")
    assert audio_input["category"] == "input"
    cache_storage = parse_ai_sku("Gemini Context Caching Storage GB-Hour")
    assert cache_storage["category"] == "cache_storage"

    # Low #9: JSON null label value becomes "" rather than literal "None"
    assert parse_billing_labels('[{"key":"owner","value":null}]') == {"owner": ""}

    # High #3: Non-429 4xx (400/404) must NOT trigger a retry storm
    client_4xx = analyse_ai_caller_attribution(
        [
            {
                "project_id": "proj-ai",
                "service": "generativelanguage.googleapis.com",
                "method": "GenerateContent",
                "response_code_class": "4xx",
                "response_code": "400",
                "credential_id": "apikey:k1",
                "request_count": 30,
            },
            {
                "project_id": "proj-ai",
                "service": "generativelanguage.googleapis.com",
                "method": "GenerateContent",
                "response_code_class": "2xx",
                "response_code": "200",
                "credential_id": "apikey:k1",
                "request_count": 70,
            },
        ],
        [],
    )
    assert client_4xx["retry_storm"]["detected"] is False
    assert client_4xx["retry_storm"]["client_4xx_count"] == 30

    # Medium #5: Tiny baseline doesn't trigger false tier drift; output with zero input returns None ratio
    econ = analyse_ai_sku_economics(
        [
            {"sku_description": "Gemini 4 Neon Output Tokens", "cost": 0.02, "prev_cost": 0.0},
        ]
    )
    assert econ["multipliers"]["model_tier_drift"]["flagged"] is False
    assert econ["multipliers"]["output_to_input_cost_ratio"] is None

    # Medium #6: Unauthorised explicit project_id returns no_permitted_projects before running BQ
    with patch("finops_agent.app_utils.ai_forensics.execute_cached_bigquery_sql") as mock_bq:
        denied = get_ai_spend_forensics(project_id="proj-forbidden", tool_context=mock_context)
        assert denied["data_access_logs_status"] == "no_permitted_projects"
        assert denied["target_projects"] == []
        mock_bq.assert_not_called()

    # Critical #1: Real execute_cached_bigquery_sql scoping MUST NOT push contradictory CASE WHEN filters into WHERE
    mock_client = MagicMock()
    mock_client.query.return_value.result.return_value = []
    with (
        patch("finops_agent.app_utils.tools._get_bq_client", return_value=mock_client),
        patch(
            "finops_agent.app_utils.ai_forensics.query_service_monitoring_window", return_value=[]
        ),
        patch(
            "finops_agent.app_utils.ai_forensics.query_service_audit_logs_window",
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
        get_ai_spend_forensics(days=7, tool_context=mock_context)
    scoped_sql = mock_client.query.call_args_list[0][0][0]
    assert "usage_start_time < TIMESTAMP(DATE_SUB" not in scoped_sql
    assert "DATE(usage_start_time) > DATE_SUB" in scoped_sql
    assert "DATE(usage_start_time) <= DATE_SUB" in scoped_sql


@pytest.fixture(autouse=True)
def _reset_ai_forensics_global_cache():
    from finops_agent.app_utils.ai_forensics import clear_ai_forensics_cache

    clear_ai_forensics_cache()
    yield
    clear_ai_forensics_cache()


def test_ai_forensics_cross_session_global_cache_is_scope_isolated():
    """Verify AI forensics shares cross-session cache only within identical allowed_projects scope."""
    from finops_agent.app_utils.ai_forensics import get_ai_spend_forensics

    ctx_s1 = MagicMock()
    ctx_s1.state = {"allowed_projects": ["proj-ai"]}
    ctx_s2 = MagicMock()
    ctx_s2.state = {"allowed_projects": ["proj-ai"]}
    ctx_other = MagicMock()
    ctx_other.state = {"allowed_projects": ["proj-other"]}

    mock_audit = {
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
            "finops_agent.app_utils.ai_forensics.execute_cached_bigquery_sql", return_value=[]
        ) as mock_bq,
        patch(
            "finops_agent.app_utils.ai_forensics.query_service_monitoring_window", return_value=[]
        ),
        patch(
            "finops_agent.app_utils.ai_forensics.query_service_audit_logs_window",
            return_value=mock_audit,
        ),
    ):
        r1 = get_ai_spend_forensics(date_str="2020-01-15", tool_context=ctx_s1)
        assert mock_bq.call_count == 1

        # Fresh session with identical allowed_projects hits global cache
        r2 = get_ai_spend_forensics(date_str="2020-01-15", tool_context=ctx_s2)
        assert r2 == r1
        assert mock_bq.call_count == 1

        # Fresh session with different allowed_projects MUST miss global cache
        get_ai_spend_forensics(date_str="2020-01-15", tool_context=ctx_other)
        assert mock_bq.call_count == 2


def test_ai_forensics_force_refresh_bypasses_blackboard_and_global_cache():
    """Verify _force_refresh bypasses both blackboard and cross-session AI forensics caches."""
    from finops_agent.app_utils.ai_forensics import get_ai_spend_forensics

    ctx = MagicMock()
    ctx.state = {"allowed_projects": ["proj-ai"]}

    mock_audit = {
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
            "finops_agent.app_utils.ai_forensics.execute_cached_bigquery_sql", return_value=[]
        ) as mock_bq,
        patch(
            "finops_agent.app_utils.ai_forensics.query_service_monitoring_window", return_value=[]
        ),
        patch(
            "finops_agent.app_utils.ai_forensics.query_service_audit_logs_window",
            return_value=mock_audit,
        ),
    ):
        get_ai_spend_forensics(date_str="2020-01-15", tool_context=ctx)
        assert mock_bq.call_count == 1

        # Normal repeat hits blackboard
        get_ai_spend_forensics(date_str="2020-01-15", tool_context=ctx)
        assert mock_bq.call_count == 1

        # _force_refresh bypasses both blackboard and global cache
        ctx.state["_force_refresh"] = True
        get_ai_spend_forensics(date_str="2020-01-15", tool_context=ctx)
        assert mock_bq.call_count == 2


def test_ai_forensics_live_date_blackboard_expires_and_uses_resolved_date_key():
    """Verify live-date AI forensics blackboard entries wrap cached_at and expire after live TTL."""
    import time
    from datetime import UTC, datetime

    from finops_agent.app_utils.ai_forensics import (
        AI_FORENSICS_TTL_LIVE,
        clear_ai_forensics_cache,
        get_ai_spend_forensics,
    )

    today_utc = datetime.now(UTC).strftime("%Y-%m-%d")
    ctx = MagicMock()
    ctx.state = {"allowed_projects": ["proj-ai"]}
    mock_audit = {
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
            "finops_agent.app_utils.ai_forensics.execute_cached_bigquery_sql", return_value=[]
        ) as mock_bq,
        patch(
            "finops_agent.app_utils.ai_forensics.query_service_monitoring_window", return_value=[]
        ),
        patch(
            "finops_agent.app_utils.ai_forensics.query_service_audit_logs_window",
            return_value=mock_audit,
        ),
    ):
        get_ai_spend_forensics(date_str=today_utc, tool_context=ctx)
        assert mock_bq.call_count == 1
        live_key = f"ai_spend_forensics_7d_{today_utc}_all_gross"
        assert isinstance(ctx.state[live_key], dict)
        assert "cached_at" in ctx.state[live_key]

        # Fresh live blackboard hits cache
        get_ai_spend_forensics(date_str=today_utc, tool_context=ctx)
        assert mock_bq.call_count == 1

        # Expired live blackboard refreshes after global cache clears
        clear_ai_forensics_cache()
        ctx.state[live_key]["cached_at"] = time.time() - AI_FORENSICS_TTL_LIVE - 10
        get_ai_spend_forensics(date_str=today_utc, tool_context=ctx)
        assert mock_bq.call_count == 2
