"""CLI.

  python -m reconciler.cli migrate
  python -m reconciler.cli reconcile --since 2026-11-01 --until 2026-12-01 \
      [--livemode] [--out-dir reports]

Exit codes for `reconcile`: 0 = clean, 2 = findings present (usable as a cron/n8n alert trigger).
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from reconciler.config import ConfigError, Settings

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_FINDINGS = 2


def _utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _cmd_migrate(settings: Settings) -> int:
    from reconciler.adapters.postgres import apply_migrations

    applied = apply_migrations(settings.database_url)
    print("Applied: " + (", ".join(applied) if applied else "nothing (up to date)"))
    return EXIT_OK


def _cmd_reconcile(settings: Settings, args: argparse.Namespace) -> int:
    from reconciler.adapters.postgres import PostgresTransactionFactory, create_pool
    from reconciler.adapters.stripe_api import StripeReadClient
    from reconciler.reporting import render_html, render_json
    from reconciler.services.reconciliation import ReconciliationService

    if not settings.stripe_api_key:
        print("STRIPE_API_KEY is required for reconcile", file=sys.stderr)
        return EXIT_CONFIG

    client = StripeReadClient(settings.stripe_api_key, settings.stripe_api_version)
    pool = create_pool(settings.database_url, max_size=2)
    try:
        service = ReconciliationService(
            PostgresTransactionFactory(pool),
            client.payments,
            business_name=settings.report_business_name,
        )
        livemode = args.livemode or settings.reconcile_livemode
        report = service.run(args.since, args.until, livemode)
    finally:
        pool.close()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = report.generated_at.strftime("%Y%m%dT%H%M%SZ")
    json_path = out_dir / f"reconciliation-{stamp}.json"
    html_path = out_dir / f"reconciliation-{stamp}.html"
    json_path.write_text(render_json(report), encoding="utf-8")
    html_path.write_text(render_html(report), encoding="utf-8")

    print(f"Payments checked: {report.stripe_payments_checked}")
    print(f"Orders checked:   {report.ledger_orders_checked}")
    print(f"Findings:         {len(report.findings)} {report.counts()}")
    print(f"At risk:          {report.at_risk_total() or 'nothing'}")
    print(f"Report:           {json_path}  {html_path}")
    return EXIT_OK if report.ok else EXIT_FINDINGS


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="reconciler")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate", help="Apply database migrations")
    rec = sub.add_parser("reconcile", help="Compare Stripe payments with orders")
    rec.add_argument("--since", required=True, type=_utc, help="ISO 8601, UTC if no offset")
    rec.add_argument("--until", required=True, type=_utc, help="ISO 8601, UTC if no offset")
    rec.add_argument("--livemode", action="store_true")
    rec.add_argument("--out-dir", default="reports")
    args = parser.parse_args(argv)

    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    if args.command == "migrate":
        return _cmd_migrate(settings)
    return _cmd_reconcile(settings, args)


if __name__ == "__main__":
    raise SystemExit(main())
