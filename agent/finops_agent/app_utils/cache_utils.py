"""
Description: Shared caching utilities for BFF, ADK callbacks, and forensics tools.
Why: Centralises cache TTL classification, tenant-scope hashing, and force-refresh directive
     handling so Layers 1-3 enforce identical isolation and refresh semantics.
How: Provides pure standard-library helpers with zero network or framework dependencies.
"""

import hashlib
import re
from collections.abc import Iterable
from datetime import UTC, datetime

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


def extract_iso_dates(text: str) -> set[str]:
    """Extracts YYYY-MM-DD date tokens from free-form query text."""
    return set(ISO_DATE_RE.findall(text or ""))


def compute_project_scope_hash(allowed_projects: Iterable[str] | None) -> str:
    """Computes a deterministic tenant/project-scope hash after authorisation is resolved."""
    if allowed_projects is None:
        return "__ALL__"
    canonical = ",".join(sorted(str(p) for p in allowed_projects))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def resolve_query_cache_ttl(text: str, *, live_ttl: int = 300, historical_ttl: int = 3600) -> int:
    """Returns ``historical_ttl`` for settled past-date queries and ``live_ttl`` otherwise."""
    lower = (text or "").lower()
    if any(kw in lower for kw in LIVE_QUERY_KEYWORDS):
        return live_ttl
    raw_dates = extract_iso_dates(lower)
    if not raw_dates:
        return live_ttl
    today_utc = datetime.now(UTC).date()
    try:
        parsed_dates = [datetime.strptime(d, "%Y-%m-%d").date() for d in raw_dates]
    except ValueError:
        return live_ttl
    return historical_ttl if all(d < today_utc for d in parsed_dates) else live_ttl


def strip_force_refresh_directive(text: str) -> tuple[str, bool]:
    """Strips ``FORCE_REFRESH_TAG`` from query text and reports whether it was present."""
    if not text or FORCE_REFRESH_TAG not in text:
        return text, False
    cleaned = text.replace(FORCE_REFRESH_TAG, "").strip()
    return cleaned, True
