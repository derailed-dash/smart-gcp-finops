"""Shared billing SQL constants, cost-basis helpers, and service/date resolvers.

What:
    Provides dependency-free FinOps constants and pure helper functions shared across
    ``tools.py``, ``dashboard_data.py``, ``telemetry_probes.py``, and ``forensics_tools.py``.

Why:
    Keeps the ``app_utils`` dependency graph strictly acyclic
    (``billing_common -> telemetry_probes -> tools -> ai_forensics/serverless_forensics -> forensics_tools/guardrails/fast_burn_monitor``)
    and avoids duplicating accounting hygiene expressions or date-parsing logic.
"""

import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

# Shared SQL accounting hygiene & Gross/Net cost expressions.
# Direct-discount CUDs already reflect discounted rates inside `cost`; legacy credit-offset
# discounts appear in `credits` (negative amounts), so adding SUM(c.amount) yields Net cost.
NON_USAGE_COST_TYPE_FILTER = "(cost_type IS NULL OR cost_type NOT IN ('tax', 'adjustment'))"
NET_COST_SQL_EXPR = "(cost + IFNULL((SELECT SUM(c.amount) FROM UNNEST(credits) AS c), 0))"

# Canonical mapping of GCP display / SKU service names to Google Cloud Audit Log service IDs
GCP_SERVICE_MAP: dict[str, str] = {
    "Vertex AI / Gemini API": "aiplatform.googleapis.com",
    "Vertex AI": "aiplatform.googleapis.com",
    "Gemini API": "generativelanguage.googleapis.com",
    "BigQuery": "bigquery.googleapis.com",
    "Cloud Run Functions": "cloudfunctions.googleapis.com",
    "Cloud Run": "run.googleapis.com",
    "Compute Engine": "compute.googleapis.com",
    "Cloud Storage": "storage.googleapis.com",
    "Secret Manager": "secretmanager.googleapis.com",
    "Cloud Functions": "cloudfunctions.googleapis.com",
    "Cloud SQL": "cloudsql.googleapis.com",
    "Kubernetes Engine": "container.googleapis.com",
    "GKE": "container.googleapis.com",
    "Artifact Registry": "artifactregistry.googleapis.com",
    "Cloud Logging": "logging.googleapis.com",
    "Cloud Monitoring": "monitoring.googleapis.com",
    "Pub/Sub": "pubsub.googleapis.com",
    "Maps Platform": "maps.googleapis.com",
}


def normalise_cost_basis(cost_basis: str | None) -> str:
    """Normalises cost_basis to 'gross' or 'net' (defaulting to 'gross')."""
    if isinstance(cost_basis, str) and cost_basis.strip().lower() == "net":
        return "net"
    return "gross"


def get_cost_sql_expr(cost_basis: str = "gross") -> str:
    """Returns the BigQuery SQL expression for gross or net (after credits) cost."""
    return NET_COST_SQL_EXPR if normalise_cost_basis(cost_basis) == "net" else "cost"


def numeric_or_default(value: Any, default: float) -> float:
    """Returns float(value) if numeric, avoiding MagicMock coercion in unit tests."""
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return float(value)
    return default


def resolve_audit_log_service_id(service_name: str) -> str:
    """Resolves a friendly GCP service name or SKU description to its canonical audit log service ID."""
    if service_name in GCP_SERVICE_MAP:
        return GCP_SERVICE_MAP[service_name]
    for friendly, service_id in GCP_SERVICE_MAP.items():
        if friendly.lower() in service_name.lower() or service_name.lower() in friendly.lower():
            return service_id
    if "." in service_name and service_name.endswith(".googleapis.com"):
        return service_name
    return service_name


def parse_billing_labels(labels_json: Any) -> dict[str, str]:
    """Parses BigQuery ``TO_JSON_STRING(labels)`` output into a flat ``{key: value}`` dictionary."""
    if isinstance(labels_json, dict):
        return {str(k): str(v) for k, v in labels_json.items() if k is not None}
    if not labels_json or not isinstance(labels_json, str):
        return {}
    try:
        parsed = json.loads(labels_json)
    except (ValueError, TypeError):
        return {}
    if isinstance(parsed, dict):
        return {str(k): str(v) for k, v in parsed.items() if k is not None}
    if isinstance(parsed, list):
        out: dict[str, str] = {}
        for item in parsed:
            if isinstance(item, dict) and item.get("key") is not None:
                val = item.get("value")
                out[str(item["key"])] = "" if val is None else str(val)
        return out
    return {}


def resolve_spike_dates(date_str: str, recent_spikes: Any = None) -> tuple[str, str]:
    """Resolves target spike date and preceding baseline date in ``YYYY-MM-DD`` format."""
    target_date_str = date_str
    if not target_date_str or target_date_str.lower() in (
        "latest",
        "auto",
        "unknown",
        "today",
        "none",
        "null",
    ):
        if recent_spikes and isinstance(recent_spikes, list) and len(recent_spikes) > 0:
            peak_item = max(
                recent_spikes,
                key=lambda item: sum(
                    v for k, v in item.items() if k != "date" and isinstance(v, (int, float))
                ),
            )
            target_date_str = peak_item.get("date", "")

    try:
        if "-" in target_date_str:
            dt = datetime.strptime(target_date_str.split("T")[0], "%Y-%m-%d").date()
        elif "/" in target_date_str:
            parsed_dt = datetime.strptime(target_date_str, "%m/%d")
            dt = parsed_dt.replace(year=date.today().year).date()
        else:
            dt = datetime.strptime(target_date_str, "%Y-%m-%d").date()
    except Exception:
        dt = date.today() - timedelta(days=1)

    prev_dt = dt - timedelta(days=1)
    return dt.strftime("%Y-%m-%d"), prev_dt.strftime("%Y-%m-%d")
