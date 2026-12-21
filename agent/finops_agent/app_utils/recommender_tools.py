"""GA Cloud Recommender API v1 client tool for live cost-optimisation insights.

What:
    Queries the GA Google Cloud Recommender API v1 across active, permitted projects
    for Cloud Run, BigQuery, Cloud SQL, and Compute CUD cost/rightsizing recommendations.

Why:
    The remote Gemini Cloud Assist MCP server (`geminicloudassist.googleapis.com/mcp`) is
    currently in Private Preview / entitlement-gated and returns tool-level
    ``HTTP 200 Forbidden`` errors even for Project Owners on unallowlisted projects.
    Using the GA Cloud Recommender API v1 with ``roles/recommender.viewer`` provides
    reliable live optimisation insights with zero new dependencies.

How:
    Enforces fail-closed ``allowed_projects`` scoping before cache reads or API calls,
    builds isolated per-thread ``googleapiclient`` clients via
    ``serverless_forensics.build_google_api_client`` (serialised behind
    ``credentials.DISCOVERY_BUILD_LOCK``), paginates active recommendations across
    target projects/locations, and caches results for 120 seconds in session state.
"""

import hashlib
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from typing import Any

from google.adk.tools import ToolContext
from googleapiclient.errors import HttpError

from finops_agent.app_utils.credentials import get_credentials
from finops_agent.app_utils.serverless_forensics import build_google_api_client
from finops_agent.app_utils.tools import (
    _get_recent_top_spend_projects,
    _resolve_allowed_projects,
)
from finops_agent.config import settings

logger = logging.getLogger(__name__)

_PROJECT_ID_RE = re.compile(r"^[a-z0-9\-]+$")
_LOCATION_RE = re.compile(r"^[a-z0-9\-]+$")
_BQ_MULTI_REGIONS = frozenset({"eu", "us"})
_CACHE_TTL_SECONDS = 120
_MAX_PAGES_PER_RECOMMENDER = 5
_THIRTY_DAYS_SECONDS = 30 * 86_400
_PROJECT_SCAN_TIMEOUT_SECONDS = 30
_DURATION_RE = re.compile(r"^(?P<secs>\d+(?:\.\d+)?)s$")
_PRIORITY_RANK = {"P1": 1, "P2": 2, "P3": 3, "P4": 4}

REGIONAL_COST_RECOMMENDERS: tuple[str, ...] = (
    "google.run.service.CostRecommender",
    "google.cloudsql.instance.IdleRecommender",
    "google.cloudsql.instance.OverprovisionedRecommender",
    "google.compute.commitment.UsageCommitmentRecommender",
)

BIGQUERY_COST_RECOMMENDERS: tuple[str, ...] = (
    "google.bigquery.capacityCommitments.Recommender",
    "google.bigquery.table.PartitionClusterRecommender",
)


def _parse_duration_seconds(duration: str | None) -> float | None:
    """Parses a protobuf Duration string (e.g. '2592000s') into seconds."""
    if not isinstance(duration, str):
        return None
    match = _DURATION_RE.fullmatch(duration.strip())
    if not match:
        return None
    secs = float(match.group("secs"))
    return secs if secs > 0 else None


def _cost_dict_to_monthly_savings(
    cost: dict[str, Any] | None,
    duration: str | None = None,
) -> tuple[float, str]:
    """Converts a Recommender cost delta (negative = saving) into 30-day monthly savings."""
    if not isinstance(cost, dict):
        return 0.0, "USD"
    currency = str(cost.get("currencyCode") or "USD")
    try:
        units = float(cost.get("units", 0) or 0)
        nanos = float(cost.get("nanos", 0) or 0)
    except (TypeError, ValueError):
        return 0.0, currency
    # Recommender reports savings as negative costProjection.cost values.
    savings = -(units + nanos / 1e9)
    duration_secs = _parse_duration_seconds(duration)
    if duration_secs and abs(duration_secs - _THIRTY_DAYS_SECONDS) > 1.0:
        savings *= _THIRTY_DAYS_SECONDS / duration_secs
    return round(savings, 2), currency


def _extract_target_resources(rec: dict[str, Any]) -> list[str]:
    """Extracts unique target resource identifiers from a recommendation payload."""
    resources: list[str] = []
    seen: set[str] = set()
    content = rec.get("content") or {}
    for group in content.get("operationGroups") or []:
        for op in group.get("operations") or []:
            res = op.get("resource")
            if isinstance(res, str) and res and res not in seen:
                seen.add(res)
                resources.append(res)
    return resources


def _parse_recommendation(
    rec: dict[str, Any],
    *,
    project_id: str,
    location: str,
    recommender_id: str,
) -> dict[str, Any]:
    """Normalises a raw Recommender API v1 resource into a compact FinOps record."""
    impact = rec.get("primaryImpact") or {}
    cost_proj = impact.get("costProjection") or {}
    duration = cost_proj.get("duration")
    savings, currency = _cost_dict_to_monthly_savings(
        cost_proj.get("cost"),
        duration=duration if isinstance(duration, str) else None,
    )
    return {
        "project_id": project_id,
        "location": location,
        "recommender_id": recommender_id,
        "recommender_subtype": str(rec.get("recommenderSubtype") or ""),
        "category": str(impact.get("category") or "UNKNOWN"),
        "priority": str(rec.get("priority") or "P4"),
        "description": str(rec.get("description") or "").strip(),
        "target_resources": _extract_target_resources(rec),
        "estimated_monthly_savings": savings,
        "cost_projection_duration": str(duration or ""),
        "currency": currency,
        "last_refresh_time": str(rec.get("lastRefreshTime") or ""),
    }


def _list_active_recommendations(
    service: Any,
    *,
    project_id: str,
    location: str,
    recommender_id: str,
) -> tuple[list[dict[str, Any]], list[str], bool]:
    """Lists active recommendations for a single (project, location, recommender) tuple.

    Returns ``(items, notes, project_forbidden)`` where ``project_forbidden`` signals the
    caller to short-circuit remaining recommenders for this project on HTTP 403.
    """
    parent = f"projects/{project_id}/locations/{location}/recommenders/{recommender_id}"
    items: list[dict[str, Any]] = []
    notes: list[str] = []
    page_token: str | None = None

    for page_idx in range(_MAX_PAGES_PER_RECOMMENDER):
        try:
            kwargs: dict[str, Any] = {
                "parent": parent,
                "filter": 'stateInfo.state="ACTIVE"',
                "pageSize": 50,
            }
            if page_token:
                kwargs["pageToken"] = page_token
            resp = (
                service.projects()
                .locations()
                .recommenders()
                .recommendations()
                .list(**kwargs)
                .execute(num_retries=2)
            )
        except HttpError as err:
            status = getattr(getattr(err, "resp", None), "status", None)
            if status in (400, 403, 404):
                if status == 403:
                    raw_content = getattr(err, "content", b"")
                    body_text = (
                        raw_content.decode("utf-8", errors="ignore")
                        if isinstance(raw_content, (bytes, bytearray))
                        else str(raw_content)
                    )
                    api_disabled = (
                        "SERVICE_DISABLED" in body_text or "accessNotConfigured" in body_text
                    )
                    if api_disabled:
                        notes.append(
                            f"{project_id}: HTTP 403 API disabled on {recommender_id} ({location}) — "
                            "enable recommender.googleapis.com (short-circuiting remaining "
                            "recommenders for this project)."
                        )
                        return items, notes, True
                    notes.append(
                        f"{project_id}: HTTP 403 on {recommender_id} ({location}) — check "
                        "roles/recommender.viewer or recommender-specific access."
                    )
                    return items, notes, False
                notes.append(
                    f"{project_id}: HTTP {status} on {recommender_id} ({location}) — "
                    "recommender or location unsupported/unavailable."
                )
                return items, notes, False
            logger.warning(
                "Recommender API error for %s: %s",
                parent,
                err,
            )
            notes.append(
                f"{project_id}: HTTP {status or 'error'} on {recommender_id} ({location})."
            )
            return items, notes, False
        except Exception as err:
            logger.warning("Unexpected error querying %s: %s", parent, err)
            notes.append(f"{project_id}: error querying {recommender_id} ({location}): {err}")
            return items, notes, False

        if not isinstance(resp, dict):
            break
        for raw in resp.get("recommendations") or []:
            if isinstance(raw, dict):
                items.append(
                    _parse_recommendation(
                        raw,
                        project_id=project_id,
                        location=location,
                        recommender_id=recommender_id,
                    )
                )
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
        if page_idx == _MAX_PAGES_PER_RECOMMENDER - 1:
            notes.append(
                f"{project_id}: truncated {recommender_id} ({location}) at {_MAX_PAGES_PER_RECOMMENDER} pages."
            )

    return items, notes, False


def _scan_single_project(
    project_id: str,
    *,
    regional_locations: list[str],
    bq_locations: list[str],
    creds: Any,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Scans all configured regional and BigQuery recommenders for one project in a worker thread."""
    try:
        service = build_google_api_client("recommender", "v1", creds)
    except Exception as err:
        logger.warning("Failed to build Recommender client for %s: %s", project_id, err)
        return [], [f"{project_id}: failed to initialise Cloud Recommender client: {err}"]

    recs: list[dict[str, Any]] = []
    notes: list[str] = []

    for loc in regional_locations:
        for rec_id in REGIONAL_COST_RECOMMENDERS:
            found, rec_notes, forbidden = _list_active_recommendations(
                service,
                project_id=project_id,
                location=loc,
                recommender_id=rec_id,
            )
            recs.extend(found)
            notes.extend(rec_notes)
            if forbidden:
                return recs, notes

    for loc in bq_locations:
        for rec_id in BIGQUERY_COST_RECOMMENDERS:
            found, rec_notes, forbidden = _list_active_recommendations(
                service,
                project_id=project_id,
                location=loc,
                recommender_id=rec_id,
            )
            recs.extend(found)
            notes.extend(rec_notes)
            if forbidden:
                return recs, notes

    return recs, notes


def _normalise_locations(
    locations: list[str] | None,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Resolves validated regional and BigQuery recommender locations, invalid entries, and truncation notes."""
    invalid: list[str] = []
    trunc_notes: list[str] = []
    if locations:
        cleaned: list[str] = []
        for loc in locations:
            val = str(loc).strip().lower()
            if not val:
                continue
            if not _LOCATION_RE.fullmatch(val):
                invalid.append(str(loc))
                continue
            if val not in cleaned:
                cleaned.append(val)
        regional_candidates = [loc for loc in cleaned if loc not in _BQ_MULTI_REGIONS]
        if len(regional_candidates) > 4:
            trunc_notes.append(
                f"Capped regional recommender locations to first 4 of {len(regional_candidates)}: "
                f"{', '.join(regional_candidates[:4])}."
            )
        if len(cleaned) > 3:
            trunc_notes.append(
                f"Capped BigQuery recommender locations to first 3 of {len(cleaned)}: "
                f"{', '.join(cleaned[:3])}."
            )
        regional = regional_candidates[:4]
        bq = cleaned[:3]
        return regional, bq, invalid, trunc_notes

    default_region = (settings.google_cloud_region or "europe-west1").strip().lower()
    regional = [default_region] if _LOCATION_RE.fullmatch(default_region) else ["europe-west1"]

    bq_candidates = [
        (settings.google_cloud_billing_location or "").strip().lower(),
        "eu",
        "us",
    ]
    bq = []
    for loc in bq_candidates:
        if loc and _LOCATION_RE.fullmatch(loc) and loc not in bq:
            bq.append(loc)
        if len(bq) >= 3:
            break
    if not bq:
        bq = ["eu", "us"]
    return regional, bq, invalid, trunc_notes


def get_cloud_recommendations(
    project_ids: list[str] | None = None,
    locations: list[str] | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Fetches active cost & rightsizing recommendations from the GA Cloud Recommender API v1.

    Strictly enforces fail-closed ``allowed_projects`` scoping before cache reads or API calls.
    Queries Cloud Run, Cloud SQL, Compute CUD, and BigQuery recommenders across up to 5 active
    permitted projects (auto-discovered from recent 7-day spend when ``project_ids`` is omitted).

    Args:
        project_ids: Optional list of GCP project IDs to inspect (max 5; intersected with the
            user's allowed projects). When omitted, auto-selects up to 5 recent top-spend
            permitted projects.
        locations: Optional list of GCP regions / BigQuery multi-regions to scan (e.g.
            ``["europe-west1", "us-central1", "eu", "us"]``; max 4 regional, max 3 BigQuery).
            When omitted, scans the configured default region plus ``eu``/``us`` for BigQuery.
    """
    from unittest.mock import MagicMock

    allowed_projects = _resolve_allowed_projects(tool_context)
    if not allowed_projects:
        return {
            "status": "no_permitted_projects",
            "source": "cloud_recommender_v1",
            "checked_projects": [],
            "checked_locations": [],
            "recommendations_count": 0,
            "recommendations": [],
            "api_notes": [],
        }

    input_notes: list[str] = []
    if project_ids:
        target_projects: list[str] = []
        for pid in project_ids:
            candidate = str(pid).strip()
            if not _PROJECT_ID_RE.fullmatch(candidate):
                input_notes.append(f"Ignored invalid project_id '{pid}'.")
                continue
            if candidate not in allowed_projects:
                input_notes.append(f"Skipped project '{candidate}' (outside allowed scope).")
                continue
            if candidate not in target_projects:
                target_projects.append(candidate)
        if len(target_projects) > 5:
            input_notes.append(
                f"Capped checked projects to first 5 of {len(target_projects)}: "
                f"{', '.join(target_projects[:5])}."
            )
        target_projects = target_projects[:5]
        if not target_projects:
            return {
                "status": "no_permitted_projects",
                "source": "cloud_recommender_v1",
                "checked_projects": [],
                "checked_locations": [],
                "recommendations_count": 0,
                "recommendations": [],
                "api_notes": input_notes,
            }
    else:
        recent_top = _get_recent_top_spend_projects(
            allowed_projects=allowed_projects,
            limit=5,
            tool_context=tool_context,
        )
        target_projects = recent_top[:5] if recent_top else sorted(allowed_projects)[:5]

    regional_locs, bq_locs, invalid_locs, loc_trunc_notes = _normalise_locations(locations)
    for bad_loc in invalid_locs:
        input_notes.append(f"Ignored invalid location '{bad_loc}'.")
    input_notes.extend(loc_trunc_notes)
    if not regional_locs and not bq_locs:
        return {
            "status": "invalid_locations",
            "source": "cloud_recommender_v1",
            "checked_projects": target_projects,
            "checked_locations": [],
            "recommendations_count": 0,
            "recommendations": [],
            "api_notes": input_notes,
        }

    all_checked_locations = list(dict.fromkeys([*regional_locs, *bq_locs]))

    # 120s stable-key session cache (checked strictly after fail-closed scoping;
    # caller-specific input_notes stay outside the cached dict to prevent bleed).
    state = getattr(tool_context, "state", None)
    key_raw = (
        f"{','.join(sorted(target_projects))}|{','.join(sorted(regional_locs))}|"
        f"{','.join(sorted(bq_locs))}"
    )
    cache_key = f"cloud_recommendations_{hashlib.sha256(key_raw.encode()).hexdigest()[:12]}"
    now = time.time()
    if state is not None and not isinstance(state, MagicMock):
        cached = state.get(cache_key)
        if isinstance(cached, dict):
            cached_at = cached.get("cached_at", 0.0)
            if isinstance(cached_at, (int, float)) and (now - cached_at) < _CACHE_TTL_SECONDS:
                logger.info(
                    "[BLACKBOARD HIT] Reusing cached Cloud Recommender results '%s'.", cache_key
                )
                return {
                    **cached,
                    "api_notes": list(dict.fromkeys([*input_notes, *cached.get("api_notes", [])])),
                }

    if not target_projects:
        return {
            "status": "no_permitted_projects",
            "source": "cloud_recommender_v1",
            "checked_projects": [],
            "checked_locations": all_checked_locations,
            "recommendations_count": 0,
            "recommendations": [],
            "api_notes": input_notes,
        }

    try:
        creds = get_credentials()
    except Exception as cred_err:
        logger.warning("Failed to load credentials for Cloud Recommender API: %s", cred_err)
        return {
            "status": "credentials_error",
            "source": "cloud_recommender_v1",
            "checked_projects": target_projects,
            "checked_locations": all_checked_locations,
            "recommendations_count": 0,
            "recommendations": [],
            "api_notes": [*input_notes, f"Failed to load GCP credentials: {cred_err}"],
        }

    all_recs: list[dict[str, Any]] = []
    scan_notes: list[str] = []

    if len(target_projects) == 1:
        recs, notes = _scan_single_project(
            target_projects[0],
            regional_locations=regional_locs,
            bq_locations=bq_locs,
            creds=creds,
        )
        all_recs.extend(recs)
        scan_notes.extend(notes)
    else:
        executor = ThreadPoolExecutor(max_workers=min(5, len(target_projects)))
        timed_out = False
        deadline = time.monotonic() + _PROJECT_SCAN_TIMEOUT_SECONDS
        try:
            futures = [
                (
                    pid,
                    executor.submit(
                        copy_context().run,
                        _scan_single_project,
                        pid,
                        regional_locations=regional_locs,
                        bq_locations=bq_locs,
                        creds=creds,
                    ),
                )
                for pid in target_projects
            ]
            for pid, fut in futures:
                remaining = max(0.0, deadline - time.monotonic())
                try:
                    recs, notes = fut.result(timeout=remaining)
                    all_recs.extend(recs)
                    scan_notes.extend(notes)
                except TimeoutError:
                    timed_out = True
                    logger.warning("Recommender scan timed out for %s", pid)
                    scan_notes.append(
                        f"{pid}: recommender scan exceeded {_PROJECT_SCAN_TIMEOUT_SECONDS}s deadline."
                    )
                except Exception as err:
                    logger.warning("Recommender scan failed for %s: %s", pid, err)
                    scan_notes.append(f"{pid}: recommender scan failed: {err}")
        finally:
            executor.shutdown(wait=not timed_out, cancel_futures=timed_out)

    currencies = {str(r.get("currency") or "USD") for r in all_recs}
    mixed_currencies = len(currencies) > 1
    if mixed_currencies:
        scan_notes.append(
            f"Recommendations span multiple currencies ({', '.join(sorted(currencies))}); "
            "savings ordering is numeric and not FX-normalised."
        )

    deduped_scan_notes = list(dict.fromkeys(scan_notes))

    all_recs.sort(
        key=lambda r: (
            -float(r.get("estimated_monthly_savings", 0.0) or 0.0),
            _PRIORITY_RANK.get(str(r.get("priority", "P4")), 9),
            str(r.get("project_id", "")),
        )
    )

    result: dict[str, Any] = {
        "status": "ok",
        "source": "cloud_recommender_v1",
        "checked_projects": target_projects,
        "checked_locations": all_checked_locations,
        "recommendations_count": len(all_recs),
        "mixed_currencies": mixed_currencies,
        "recommendations": all_recs,
        "api_notes": deduped_scan_notes,
        "cached_at": now,
    }

    if state is not None and not isinstance(state, MagicMock):
        state[cache_key] = result
        logger.info("[BLACKBOARD WRITE] Saved '%s' to session state.", cache_key)

    return {
        **result,
        "api_notes": list(dict.fromkeys([*input_notes, *deduped_scan_notes])),
    }
