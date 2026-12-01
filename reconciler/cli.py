"""CLI.

  python -m reconciler.cli migrate
  python -m reconciler.cli reconcile --since 2026-11-01 --until 2026-12-01 \
      [--livemode] [--out-dir reports]
  AUDIT_LEDGER_URL=postgresql://... python -m reconciler.cli audit \
      --since 2026-11-01 --until 2026-12-01 [--livemode] [--mapping mapping.toml] \
      [--out-dir reports]

`reconcile` checks this service's own orders table; `audit` checks a client's Postgres/Supabase
orders table, read-only, through a column mapping (see examples/supabase-orders.toml).

Exit codes for `reconcile` and `audit`: 0 = clean, 1 = configuration or access error,
2 = findings present (usable as a cron/n8n alert trigger).
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from reconciler.config import AuditSettings, ConfigError, Settings

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_FINDINGS = 2

if TYPE_CHECKING:
    from reconciler.services.reconciliation import ReconciliationReport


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
    from reconciler.services.reconciliation import (
        ReconciliationService,
        TransactionLedgerSource,
    )

    if not settings.stripe_api_key:
        print("STRIPE_API_KEY is required for reconcile", file=sys.stderr)
        return EXIT_CONFIG

    client = StripeReadClient(settings.stripe_api_key, settings.stripe_api_version)
    pool = create_pool(settings.database_url, max_size=2)
    try:
        service = ReconciliationService(
            TransactionLedgerSource(PostgresTransactionFactory(pool)),
            client.payments,
            business_name=settings.report_business_name,
        )
        livemode = args.livemode or settings.reconcile_livemode
        report = service.run(args.since, args.until, livemode)
    finally:
        pool.close()

    return _write_and_summarize(report, Path(args.out_dir), "reconciliation")


def _write_and_summarize(report: ReconciliationReport, out_dir: Path, prefix: str) -> int:
    from reconciler.reporting import render_html, render_json

    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = report.generated_at.strftime("%Y%m%dT%H%M%SZ")
    json_path = out_dir / f"{prefix}-{stamp}.json"
    html_path = out_dir / f"{prefix}-{stamp}.html"
    json_path.write_text(render_json(report), encoding="utf-8")
    html_path.write_text(render_html(report), encoding="utf-8")

    print(f"Payments checked: {report.stripe_payments_checked}")
    print(f"Orders checked:   {report.ledger_orders_checked}")
    print(f"Findings:         {len(report.findings)} {report.counts()}")
    print(f"At risk:          {report.at_risk_total() or 'nothing'}")
    print(f"Report:           {json_path}  {html_path}")
    return EXIT_OK if report.ok else EXIT_FINDINGS


def _cmd_audit(args: argparse.Namespace) -> int:
    from reconciler.adapters.foreign_ledger import ForeignLedgerSource, LedgerAccessError
    from reconciler.adapters.stripe_api import StripeApiError, StripeReadClient
    from reconciler.ledger_mapping import LedgerDataError, MappingError, load_mapping
    from reconciler.services.reconciliation import DEFAULT_MARGIN_SECONDS, ReconciliationService

    try:
        settings = AuditSettings.from_env()
        settings.check_mode(args.livemode)
        mapping = load_mapping(args.mapping)
    except (ConfigError, MappingError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    dsn = args.ledger_url or settings.ledger_url
    if not dsn:
        print(
            "Configuration error: set AUDIT_LEDGER_URL (preferred, keeps the password out of "
            "shell history) or pass --ledger-url",
            file=sys.stderr,
        )
        return EXIT_CONFIG
    warning = settings.key_warning()
    if warning:
        print(f"Warning: {warning}", file=sys.stderr)

    ledger = ForeignLedgerSource(dsn, mapping)
    if args.ledger_url and ledger.masked_dsn != args.ledger_url:
        print(
            "Note: the password in --ledger-url stays in your shell history; "
            "prefer AUDIT_LEDGER_URL.",
            file=sys.stderr,
        )
    print(f"Ledger:           {ledger.masked_dsn} ({mapping.schema}.{mapping.table}, read-only)")

    client = StripeReadClient(settings.stripe_api_key, settings.stripe_api_version)
    service = ReconciliationService(
        ledger,
        client.payments,
        business_name=settings.report_business_name,
        ledger_margin_seconds=DEFAULT_MARGIN_SECONDS,
    )
    try:
        ledger.check()  # wrong table/column/permission fails before the slow Stripe read
        report = service.run(args.since, args.until, args.livemode)
    except (LedgerAccessError, LedgerDataError, StripeApiError) as exc:
        print(f"Audit failed: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if report.ledger_orders_checked == 0 and report.stripe_payments_checked > 0:
        print(
            "Warning: the ledger returned no orders for this window. If the table uses row "
            "level security, the audit role needs a SELECT policy, otherwise every payment is "
            "reported as 'Paid but no order'.",
            file=sys.stderr,
        )
    return _write_and_summarize(report, Path(args.out_dir), "audit")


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
    audit = sub.add_parser(
        "audit", help="Compare Stripe payments with a client's Postgres/Supabase orders (read-only)"
    )
    audit.add_argument(
        "--ledger-url",
        help="Postgres DSN of the client database; defaults to AUDIT_LEDGER_URL (preferred)",
    )
    audit.add_argument(
        "--mapping", help="TOML column mapping; default fits a typical Supabase orders table"
    )
    audit.add_argument("--since", required=True, type=_utc, help="ISO 8601, UTC if no offset")
    audit.add_argument("--until", required=True, type=_utc, help="ISO 8601, UTC if no offset")
    audit.add_argument("--livemode", action="store_true")
    audit.add_argument("--out-dir", default="reports")
    args = parser.parse_args(argv)

    if args.command == "audit":
        return _cmd_audit(args)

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
