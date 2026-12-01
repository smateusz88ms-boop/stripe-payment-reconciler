"""`reconciler audit` without a database: window margin, settings, DSN masking, CLI errors."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from reconciler import cli
from reconciler.adapters.foreign_ledger import build_query, mask_dsn, redact
from reconciler.config import AuditSettings, ConfigError, Settings
from reconciler.domain.reconcile import FindingKind, LedgerOrder, StripePayment
from reconciler.ledger_mapping import parse_mapping
from reconciler.services.reconciliation import DEFAULT_MARGIN_SECONDS, ReconciliationService

START = datetime(2026, 11, 1, tzinfo=UTC)
END = datetime(2026, 11, 2, tzinfo=UTC)
S, E = int(START.timestamp()), int(END.timestamp())
MINUTE, HOUR = 60, 3600


def pay(cs: str, created: int, amount: int = 5000) -> StripePayment:
    return StripePayment(cs, f"pi_{cs}", True, created, amount, 0, True, "usd")


def order(oid: str, cs: str | None, created: int, claims_paid: bool = True) -> LedgerOrder:
    return LedgerOrder(oid, cs, None, True, 5000, claims_paid, False, "usd", created)


def run_with(
    payments: list[StripePayment], orders: list[LedgerOrder], ledger_margin: int
) -> tuple[object, list[tuple[int, int]]]:
    asked: list[tuple[int, int]] = []

    def ledger(created_from: int, created_to: int, livemode: bool) -> list[LedgerOrder]:
        asked.append((created_from, created_to))
        return [o for o in orders if created_from <= (o.created or 0) <= created_to]

    service = ReconciliationService(
        ledger,
        lambda a, b: [p for p in payments if a <= p.created <= b],
        clock=lambda: END,
        ledger_margin_seconds=ledger_margin,
    )
    return service.run(START, END, livemode=True), asked


def test_ledger_margin_avoids_false_findings_at_window_edges() -> None:
    """A client's `created_at` is not Stripe's `created`: the order for a session opened at
    23:50 may be written at 00:10 the next day, after the customer paid."""
    payments = [
        pay("cs_edge", E - 10 * MINUTE),  # session in window, order written after the window
        pay("cs_inside", S + HOUR),
        pay("cs_next_day", E + 2 * HOUR),  # next window's business
    ]
    orders = [
        order("ord-edge", "cs_edge", E + 10 * MINUTE),
        order("ord-inside", "cs_inside", S + HOUR),
        order("ord-next-day", "cs_next_day", E + 2 * HOUR),
        order("ord-ghost-next-day", "cs_ghost", E + 3 * HOUR),  # orphan of the next window
        order("ord-ghost", "cs_ghost_2", S + 2 * HOUR),  # orphan of this window
    ]

    strict, asked_strict = run_with(payments, orders, ledger_margin=0)
    assert asked_strict == [(S, E)]
    assert {(f.kind, f.checkout_session_id) for f in strict.findings} == {
        (FindingKind.MISSING_ORDER, "cs_edge"),  # false alarm
        (FindingKind.ORPHAN_ORDER, "cs_ghost_2"),
    }

    widened, asked = run_with(payments, orders, ledger_margin=DEFAULT_MARGIN_SECONDS)
    assert asked == [(S - DEFAULT_MARGIN_SECONDS, E + DEFAULT_MARGIN_SECONDS)]
    assert [(f.kind, f.checkout_session_id) for f in widened.findings] == [
        (FindingKind.ORPHAN_ORDER, "cs_ghost_2")
    ]
    assert widened.ledger_orders_checked == 2  # ord-inside, ord-ghost: in-window orders only
    assert widened.stripe_payments_checked == 2


def test_negative_margins_are_rejected() -> None:
    with pytest.raises(ValueError):
        ReconciliationService(lambda a, b, m: [], lambda a, b: [], ledger_margin_seconds=-1)


# --- settings ---------------------------------------------------------------------------------


def test_audit_settings_need_only_a_stripe_key() -> None:
    settings = AuditSettings.from_env({"STRIPE_API_KEY": " rk_live_abc "})
    assert settings.stripe_api_key == "rk_live_abc"
    assert settings.ledger_url is None
    assert settings.key_warning() is None
    with pytest.raises(ConfigError):  # the service itself still needs its database
        Settings.from_env({"STRIPE_API_KEY": "rk_live_abc"})
    with pytest.raises(ConfigError, match="STRIPE_API_KEY is required for audit"):
        AuditSettings.from_env({"AUDIT_LEDGER_URL": "postgresql://x"})


def test_audit_settings_read_ledger_url_version_and_business_name() -> None:
    settings = AuditSettings.from_env(
        {
            "STRIPE_API_KEY": "rk_test_abc",
            "AUDIT_LEDGER_URL": "postgresql://auditor:pw@db/postgres?sslmode=require",
            "STRIPE_API_VERSION": "2025-03-31.basil",
            "REPORT_BUSINESS_NAME": "  Driftwood   Supply  ",
        }
    )
    assert settings.ledger_url == "postgresql://auditor:pw@db/postgres?sslmode=require"
    assert settings.report_business_name == "Driftwood Supply"
    with pytest.raises(ConfigError, match="REPORT_BUSINESS_NAME"):
        AuditSettings.from_env({"STRIPE_API_KEY": "rk_x", "REPORT_BUSINESS_NAME": "x" * 121})


def test_full_secret_key_gets_a_warning_but_is_not_blocked() -> None:
    warning = AuditSettings.from_env({"STRIPE_API_KEY": "sk_live_abc"}).key_warning()
    assert warning is not None and "rk_live_" in warning
    assert "sk_live_abc" not in warning
    assert AuditSettings.from_env({"STRIPE_API_KEY": "sk_test_abc"}).key_warning() is None


@pytest.mark.parametrize(
    ("key", "livemode", "ok"),
    [
        ("rk_live_a", True, True),
        ("sk_live_a", False, False),
        ("rk_test_a", True, False),
        ("sk_test_a", False, True),
        ("custom_proxy_key", True, True),
    ],
)
def test_key_mode_must_match_audit_mode(key: str, livemode: bool, ok: bool) -> None:
    settings = AuditSettings.from_env({"STRIPE_API_KEY": key})
    if ok:
        settings.check_mode(livemode)
    else:
        with pytest.raises(ConfigError, match="key, but the audit is in"):
            settings.check_mode(livemode)


# --- DSN masking ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dsn", "masked"),
    [
        (
            "postgresql://auditor:s3%40cret@db.abc.supabase.co:5432/postgres?sslmode=require",
            "postgresql://auditor:***@db.abc.supabase.co:5432/postgres?sslmode=require",
        ),
        ("postgres://:onlypw@host/db", "postgres://:***@host/db"),
        ("postgresql://auditor@host/db", "postgresql://auditor@host/db"),
        (
            "postgresql://u@h/db?password=zz&sslmode=require",
            "postgresql://u@h/db?password=***&sslmode=require",
        ),
        (
            "host=db user=auditor password='p w' sslmode=require",
            "host=db user=auditor password=*** sslmode=require",
        ),
        ("host=db password=plain dbname=x", "host=db password=*** dbname=x"),
    ],
)
def test_mask_dsn(dsn: str, masked: str) -> None:
    assert mask_dsn(dsn) == masked


def test_redact_removes_raw_and_decoded_password_from_any_message() -> None:
    dsn = "postgresql://auditor:s3%40cret@db.example.com/postgres"
    message = f'invalid dsn "{dsn}"; FATAL: password "s3@cret" rejected; again s3%40cret'
    cleaned = redact(message, dsn)
    assert "s3@cret" not in cleaned and "s3%40cret" not in cleaned
    assert "postgresql://auditor:***@db.example.com/postgres" in cleaned
    other = redact("see postgres://x:leaked@h/db and password=leaked2", "garbage")
    assert "leaked" not in other


def test_mapping_names_reach_sql_only_as_quoted_identifiers() -> None:
    hostile = 'amount"; DROP TABLE orders; --'
    mapping = parse_mapping(
        {"table": {"schema": "pub lic", "name": 'or"ders'}, "columns": {"amount": hostile}}
    )
    query = build_query(mapping).as_string()
    assert '"amount""; DROP TABLE orders; --"' in query
    assert 'FROM "pub lic"."or""ders"' in query
    assert "%(start)s" in query and "%(limit)s" in query


# --- CLI errors (no network, no database) -----------------------------------------------------

ARGS = ["audit", "--since", "2026-11-01", "--until", "2026-12-01"]


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ("STRIPE_API_KEY", "AUDIT_LEDGER_URL", "DATABASE_URL", "STRIPE_WEBHOOK_SECRETS"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_cli_audit_needs_a_ledger_url(env: pytest.MonkeyPatch, capsys) -> None:
    env.setenv("STRIPE_API_KEY", "rk_test_abc")
    assert cli.main(ARGS) == cli.EXIT_CONFIG
    assert "set AUDIT_LEDGER_URL" in capsys.readouterr().err


def test_cli_audit_rejects_a_bad_mapping_before_connecting(
    env: pytest.MonkeyPatch, capsys, tmp_path: Path
) -> None:
    env.setenv("STRIPE_API_KEY", "rk_test_abc")
    env.setenv("AUDIT_LEDGER_URL", "postgresql://auditor:pw@127.0.0.1:1/db")
    mapping = tmp_path / "m.toml"
    mapping.write_text('[amount]\nunit = "dollars"\n', encoding="utf-8")
    assert cli.main([*ARGS, "--mapping", str(mapping)]) == cli.EXIT_CONFIG
    assert '[amount] unit must be "cents" or "major"' in capsys.readouterr().err


def test_cli_audit_rejects_a_test_key_for_a_live_audit(env: pytest.MonkeyPatch, capsys) -> None:
    env.setenv("STRIPE_API_KEY", "rk_test_abc")
    env.setenv("AUDIT_LEDGER_URL", "postgresql://auditor:pw@127.0.0.1:1/db")
    assert cli.main([*ARGS, "--livemode"]) == cli.EXIT_CONFIG
    assert "test key, but the audit is in live mode" in capsys.readouterr().err


def test_cli_audit_never_prints_the_password(env: pytest.MonkeyPatch, capsys) -> None:
    env.setenv("STRIPE_API_KEY", "sk_live_full_secret_key")
    secret_dsn = "postgresql://auditor:Pa55-w0rd!@127.0.0.1:1/postgres?sslmode=disable"
    assert cli.main([*ARGS, "--livemode", "--ledger-url", secret_dsn]) == cli.EXIT_CONFIG
    out, err = capsys.readouterr()
    assert "Pa55-w0rd!" not in out + err
    assert "sk_live_full_secret_key" not in out + err
    assert "postgresql://auditor:***@127.0.0.1:1/postgres?sslmode=disable" in out
    assert "Warning: STRIPE_API_KEY is a full secret key" in err
    assert "prefer AUDIT_LEDGER_URL" in err
    assert "Audit failed: Cannot read the ledger" in err
