"""
Description: Shared caching utilities for BFF, ADK callbacks, and forensics tools.
Why: Centralises cache TTL classification, tenant-scope hashing, billing settlement cutoff,
     and directive handling so Layers 1-3 enforce identical isolation and refresh semantics.
How: Provides pure standard-library helpers with zero network or framework dependencies.
"""

import hashlib
import re
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta

FORCE_REFRESH_TAG = "[FORCE_REFRESH]"
ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
LIVE_QUERY_KEYWORDS: tuple[str, ...] = (
    "today",
    "right now",
    "intra-day",
    "intraday",
    "live",
    "current",
    "recommender",
    "recommendations",
    "zombie",
    "forecast",
)
_LIVE_QUERY_KEYWORDS_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(kw) for kw in LIVE_QUERY_KEYWORDS) + r")\b",
    re.IGNORECASE,
)


def extract_iso_dates(text: str) -> set[str]:
    """Extracts YYYY-MM-DD date tokens from free-form query text."""
    return set(ISO_DATE_RE.findall(text or ""))


def strip_security_constraint(text: str) -> str:
    """Strips the BFF-appended ``[SECURITY CONSTRAINT: ...]`` suffix before TTL classification."""
    if not text:
        return ""
    marker = "[SECURITY CONSTRAINT:"
    idx = text.find(marker)
    return text[:idx].strip() if idx != -1 else text


def is_settled_billing_date(date_value: str | date) -> bool:
    """Returns True when a UTC billing date is past GCP Billing Export's settlement lag.

    Uses a 2-day cutoff (``date < today_utc - 1 day``) matching the ``+2 DAY`` ``export_time``
    upper buffer used across forensics queries so yesterday's partial rows stay on live TTL.
    """
    if isinstance(date_value, date):
        parsed = date_value
    else:
        try:
            parsed = datetime.strptime(str(date_value).strip(), "%Y-%m-%d").date()
        except ValueError:
            return False
    cutoff = datetime.now(UTC).date() - timedelta(days=1)
    return parsed < cutoff


def compute_project_scope_hash(allowed_projects: Iterable[str] | None) -> str:
    """Computes a deterministic tenant/project-scope hash after authorisation is resolved."""
    if allowed_projects is None:
        return "__ALL__"
    canonical = ",".join(sorted({str(p) for p in allowed_projects}))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def resolve_query_cache_ttl(text: str, *, live_ttl: int = 300, historical_ttl: int = 3600) -> int:
    """Returns ``historical_ttl`` for settled past-date queries and ``live_ttl`` otherwise."""
    cleaned = strip_security_constraint(text or "")
    if _LIVE_QUERY_KEYWORDS_RE.search(cleaned):
        return live_ttl
    raw_dates = extract_iso_dates(cleaned)
    if not raw_dates:
        return live_ttl
    return historical_ttl if all(is_settled_billing_date(d) for d in raw_dates) else live_ttl


def strip_force_refresh_directive(text: str) -> tuple[str, bool]:
    """Strips ``FORCE_REFRESH_TAG`` from query text and reports whether it was present."""
    if not text or FORCE_REFRESH_TAG not in text:
        return text, False
    cleaned = re.sub(rf"(?:\r?\n){{0,2}}{re.escape(FORCE_REFRESH_TAG)}", "", text).strip()
    return cleaned, True
