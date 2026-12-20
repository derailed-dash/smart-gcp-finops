"""CLI entrypoint for scheduled hourly FinSavant fast-burn anomaly checks.

Designed to run inside a Cloud Run Job (triggered by Cloud Scheduler) or locally in dry-run
mode. Prints a Markdown or JSON digest and only posts to a webhook when ``--send`` is passed.
"""

import argparse
import json
import os
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT / "agent"))

from finops_agent.app_utils.fast_burn_monitor import (  # noqa: E402
    dispatch_webhook_alert,
    evaluate_fast_burn,
    format_fast_burn_digest,
)
from finops_agent.config import settings  # noqa: E402


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parses CLI options for the fast-burn anomaly monitor."""
    parser = argparse.ArgumentParser(
        description="Check hourly API/error/BigQuery fast-burn anomalies and emit a FinSavant digest."
    )
    parser.add_argument(
        "--projects",
        default=os.getenv("FAST_BURN_PROJECTS", ""),
        help="Comma-separated GCP project IDs to monitor (defaults to GOOGLE_CLOUD_BILLING_PROJECT).",
    )
    parser.add_argument("--lookback-hours", type=int, default=1, help="Recent window in hours.")
    parser.add_argument(
        "--baseline-hours", type=int, default=24, help="Trailing baseline window in hours."
    )
    parser.add_argument(
        "--bq-usd-threshold",
        type=float,
        default=5.0,
        help="Hourly BigQuery estimated USD threshold to trigger an alert.",
    )
    parser.add_argument(
        "--finsavant-url",
        default=os.getenv("FINSAVANT_URL", ""),
        help="Base URL of the FinSavant web UI for investigation deep links.",
    )
    parser.add_argument(
        "--webhook-url",
        default=os.getenv("FAST_BURN_WEBHOOK_URL", ""),
        help="HTTPS Slack/webhook URL for alert delivery.",
    )
    parser.add_argument(
        "--location",
        default=os.getenv("GOOGLE_CLOUD_BILLING_LOCATION", ""),
        help="BigQuery location for INFORMATION_SCHEMA.JOBS_BY_PROJECT queries.",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Output format written to stdout.",
    )
    parser.add_argument(
        "--send",
        action="store_true",
        help="Actually POST alerts to --webhook-url (default is safe dry-run).",
    )
    parser.add_argument(
        "--alert-on-errors",
        action="store_true",
        help="Also POST to --webhook-url when BigQuery permission/query warnings occur with zero alerts.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Runs the fast-burn evaluation, prints digest, and optionally delivers webhook alert."""
    args = parse_args(argv)
    projects = [p.strip() for p in args.projects.split(",") if p.strip()]
    if not projects and settings.google_cloud_billing_project:
        projects = [settings.google_cloud_billing_project]

    report = evaluate_fast_burn(
        project_ids=projects,
        lookback_hours=args.lookback_hours,
        baseline_hours=args.baseline_hours,
        bq_usd_threshold=args.bq_usd_threshold,
        location=args.location or None,
        finsavant_url=args.finsavant_url,
    )
    digest = format_fast_burn_digest(report)

    delivery = {"sent": False, "dry_run": not args.send}
    bq_errors = list((report.get("bigquery_summary") or {}).get("project_errors") or [])
    should_notify = bool(report["alerts"] or (args.alert_on_errors and bq_errors))
    if args.send and not args.webhook_url:
        print(
            "Warning: --send specified without --webhook-url; skipping webhook delivery.",
            file=sys.stderr,
        )
    elif should_notify and args.webhook_url:
        delivery = dispatch_webhook_alert(digest, args.webhook_url, dry_run=not args.send)

    if args.format == "json":
        print(json.dumps({"report": report, "digest": digest, "delivery": delivery}, indent=2))
    else:
        print(digest["markdown"])
        if args.send:
            print(f"\nWebhook delivery: {delivery}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
