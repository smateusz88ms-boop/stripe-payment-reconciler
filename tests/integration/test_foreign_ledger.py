"""`reconciler audit` against a real Postgres: a Supabase-like `orders` table in its own schema."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from psycopg import sql

from reconciler import cli
from reconciler.adapters.foreign_ledger import (
    ForeignLedgerSource,
    LedgerAccessError,
    LedgerTooLargeError,
)
from reconciler.domain.reconcile import FindingKind, LedgerOrder, StripePayment
from reconciler.ledger_mapping import LedgerMapping, parse_mapping
from reconciler.reporting import render_html
from reconciler.services.reconciliation import DEFAULT_MARGIN_SECONDS, ReconciliationService
from tests.test_reporting_and_config import GENERATED, T0, T1, scenario, scenario_sides

pytestmark = pytest.mark.integration

SCHEMA = "client_fixture"

# A typical Lovable/Supabase table: uuid ids, money as numeric dollars, separate payment and
# shipping statuses, its own created_at (not Stripe's).
CLIENT_TABLE = """
CREATE TABLE {schema}.orders (
    id                        uuid PRIMARY KEY,
    user_id                   uuid,
    stripe_checkout_id        text,
    stripe_pi                 text,
    total                     numeric(12, 2),
    currency                  text,
    payment_status            text NOT NULL DEFAULT 'pending',
    fulfillment_status        text NOT NULL DEFAULT 'unfulfilled',
    shipped_at                timestamptz,
    created_at                timestamptz NOT NULL DEFAULT now()
)
"""

CLIENT_MAPPING = {
    "table": {"schema": SCHEMA, "name": "orders"},
    "columns": {
        "checkout_session_id": "stripe_checkout_id",
        "payment_intent_id": "stripe_pi",
        "amount": "total",
    },
    "amount": {"unit": "major"},
    "claims_paid": {"payment_status": ["paid"]},
    # The bug this audit exists for: the app queues orders on the success page, paid or not.
    "in_fulfillment_queue": {"fulfillment_status": ["ready"], "shipped_at": "is null"},
}

# The same mapping as a file, the way `reconciler audit --mapping` reads it.
CLIENT_MAPPING_TOML = f"""
[table]
schema = "{SCHEMA}"

[columns]
checkout_session_id = "stripe_checkout_id"
payment_intent_id = "stripe_pi"
amount = "total"

[amount]
unit = "major"

[claims_paid]
payment_status = ["paid"]

[in_fulfillment_queue]
fulfillment_status = ["ready"]
shipped_at = "is null"
"""


@pytest.fixture
def client_db(database_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(SCHEMA)))
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(SCHEMA)))
        conn.execute(sql.SQL(CLIENT_TABLE).format(schema=sql.Identifier(SCHEMA)))
        try:
            yield conn
        finally:
            conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(SCHEMA)))


def insert(conn: psycopg.Connection, order: LedgerOrder, order_uuid: uuid.UUID) -> None:
    created = datetime.fromtimestamp(order.created or 0, UTC)
    conn.execute(
        sql.SQL(
            "INSERT INTO {}.orders (id, stripe_checkout_id, stripe_pi, total, currency, "
            "payment_status, fulfillment_status, shipped_at, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
        ).format(sql.Identifier(SCHEMA)),
        (
            order_uuid,
            order.checkout_session_id,
            order.payment_intent_id,
            None if order.amount_total is None else Decimal(order.amount_total).scaleb(-2),
            (order.currency or "usd").upper(),
            "paid" if order.claims_paid else "pending",
            "ready" if order.in_fulfillment_queue else "shipped",
            None if order.in_fulfillment_queue else created + timedelta(days=1),
            created,
        ),
    )


def stripe_fake(payments: list[StripePayment]):
    return lambda a, b: [p for p in payments if a <= p.created <= b]


def audit_service(source: ForeignLedgerSource, payments: list[StripePayment]):
    return ReconciliationService(
        source,
        stripe_fake(payments),
        clock=lambda: GENERATED,
        business_name="Driftwood Supply Co.",
        ledger_margin_seconds=DEFAULT_MARGIN_SECONDS,
    )


def with_password(url: str, password: str) -> str:
    parts = urlsplit(url)
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit(parts._replace(netloc=f"{parts.username}:{password}@{host}"))


def test_audit_of_a_foreign_ledger_matches_the_reconcile_scenario(
    database_url: str, client_db: psycopg.Connection
) -> None:
    """The mockup scenario, stored the way a Supabase app stores it, gives the same report."""
    payments, orders = scenario_sides()
    names_by_uuid: dict[str, str] = {}
    for order in orders:
        order_uuid = uuid.uuid5(uuid.NAMESPACE_URL, order.order_id)
        names_by_uuid[str(order_uuid)] = order.order_id
        insert(client_db, order, order_uuid)
    # A test-mode order in the same table must not leak into a live audit.
    test_order = LedgerOrder(
        "t", "cs_test_zzz", None, False, 999, True, True, "usd", orders[0].created
    )
    insert(client_db, test_order, uuid.uuid4())

    source = ForeignLedgerSource(database_url, parse_mapping(CLIENT_MAPPING))
    source.check()
    report = audit_service(source, payments).run(T0, T1, livemode=True)
    expected = scenario()

    renamed = [
        replace(f, order_ids=tuple(names_by_uuid[o] for o in f.order_ids)) for f in report.findings
    ]
    assert sorted(renamed, key=repr) == sorted(expected.findings, key=repr)
    assert report.ledger_orders_checked == len(orders)
    got, want = report.to_dict(), expected.to_dict()
    for key in (
        "stripe_payments_checked",
        "transactions_checked",
        "health_percent",
        "counts",
        "severity_counts",
        "affected_by_severity",
        "at_risk_total",
        "at_risk_by_severity",
    ):
        assert got[key] == want[key], key
    assert got["at_risk_total"] == {"usd": 92950}  # "$929.50" in test_reporting_and_config


def test_foreign_ledger_connection_refuses_writes(
    database_url: str, client_db: psycopg.Connection
) -> None:
    source = ForeignLedgerSource(database_url, LedgerMapping())
    target = sql.SQL("INSERT INTO {}.orders (id) VALUES (gen_random_uuid())").format(
        sql.Identifier(SCHEMA)
    )
    with source.connect() as conn:
        # Layer 2: every transaction opened by the adapter is BEGIN READ ONLY ...
        conn.execute("SET default_transaction_read_only = off")
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction), conn.transaction():
            conn.execute(target)
    with source.connect() as conn:
        # Layer 1: ... and the session default refuses writes even outside such a transaction.
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute(target)
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute(sql.SQL("DROP TABLE {}.orders").format(sql.Identifier(SCHEMA)))
    count = client_db.execute(
        sql.SQL("SELECT count(*) FROM {}.orders").format(sql.Identifier(SCHEMA))
    )
    assert count.fetchone() == (0,)


def test_foreign_ledger_hard_row_limit(database_url: str, client_db: psycopg.Connection) -> None:
    payments, orders = scenario_sides()
    for order in orders[:4]:
        insert(client_db, order, uuid.uuid4())
    mapping = parse_mapping(CLIENT_MAPPING)
    start, end = int(T0.timestamp()), int(T1.timestamp())

    assert len(ForeignLedgerSource(database_url, mapping, max_rows=4)(start, end, True)) == 4
    with pytest.raises(LedgerTooLargeError, match="more than 3 orders in this window"):
        ForeignLedgerSource(database_url, mapping, max_rows=3)(start, end, True)


def test_foreign_ledger_statement_timeout(database_url: str, client_db: psycopg.Connection) -> None:
    client_db.execute(
        sql.SQL("CREATE VIEW {}.slow_orders AS SELECT o.* FROM {}.orders o, pg_sleep(2)").format(
            sql.Identifier(SCHEMA), sql.Identifier(SCHEMA)
        )
    )
    mapping = parse_mapping({**CLIENT_MAPPING, "table": {"schema": SCHEMA, "name": "slow_orders"}})
    source = ForeignLedgerSource(database_url, mapping, statement_timeout_ms=200)
    with pytest.raises(LedgerAccessError, match=r"longer than 0.2 s and was cancelled"):
        source(int(T0.timestamp()), int(T1.timestamp()), True)


def test_hostile_identifiers_and_ids_from_a_foreign_ledger(
    database_url: str, client_db: psycopg.Connection
) -> None:
    """Odd table/column names are quoted, never spliced; hostile ids are escaped in the report."""
    table, amount_column = 'Orders"; DROP TABLE x; --', 'Total $ "USD"; --'
    client_db.execute(
        sql.SQL(
            "CREATE TABLE {}.{} (id text, stripe_session_id text, {} integer, "
            "status text, created_at timestamp)"
        ).format(sql.Identifier(SCHEMA), sql.Identifier(table), sql.Identifier(amount_column))
    )
    created = datetime(2025, 11, 20, 12, 0)  # timestamp without time zone, read as UTC
    hostile_session = "<script>alert('cs')</script>"
    hostile_order = '"><img src=x onerror=alert(1)>'
    client_db.execute(
        sql.SQL("INSERT INTO {}.{} VALUES (%s, %s, %s, %s, %s)").format(
            sql.Identifier(SCHEMA), sql.Identifier(table)
        ),
        (hostile_order, hostile_session, 4500, "paid", created),
    )
    mapping = parse_mapping(
        {
            "table": {"schema": SCHEMA, "name": table},
            "columns": {"payment_intent_id": "", "amount": amount_column, "currency": ""},
        }
    )
    report = audit_service(ForeignLedgerSource(database_url, mapping), []).run(
        T0, T1, livemode=True
    )

    (finding,) = report.findings
    assert finding.kind is FindingKind.ORPHAN_ORDER
    assert (finding.order_ids, finding.checkout_session_id) == ((hostile_order,), hostile_session)
    assert finding.occurred_at == int(created.replace(tzinfo=UTC).timestamp())
    html = render_html(report)
    assert "<script>alert" not in html and "<img src=x" not in html
    assert "&lt;script&gt;" in html
    assert "query=%3Cscript%3E" in html  # percent-encoded inside the Stripe search link
    assert client_db.execute("SELECT to_regclass('x')").fetchone() == (None,)


def test_dsn_parameters_such_as_sslmode_are_kept(database_url: str) -> None:
    separator = "&" if "?" in database_url else "?"
    dsn = f"{database_url}{separator}sslmode=disable&application_name=client-audit"
    with ForeignLedgerSource(dsn, LedgerMapping()).connect() as conn:
        assert conn.info.get_parameters()["sslmode"] == "disable"
        assert conn.execute("SHOW application_name").fetchone() == {
            "application_name": "client-audit"
        }
    with ForeignLedgerSource(database_url, LedgerMapping()).connect() as conn:
        assert conn.execute("SHOW application_name").fetchone() == {
            "application_name": "stripe-reconciler-audit"
        }


def test_connection_errors_never_contain_the_password(database_url: str) -> None:
    wrong = with_password(database_url, "Wr0ng-Secret-Pw")
    with pytest.raises(LedgerAccessError) as exc:
        ForeignLedgerSource(wrong, LedgerMapping()).check()
    assert "Wr0ng-Secret-Pw" not in str(exc.value)
    assert "password authentication failed" in str(exc.value)
    assert exc.value.__cause__ is None and exc.value.__suppress_context__


def test_wrong_column_in_mapping_fails_fast_with_a_readable_error(
    database_url: str, client_db: psycopg.Connection
) -> None:
    columns = {**CLIENT_MAPPING["columns"], "amount": "amount_cents"}
    mapping = parse_mapping({**CLIENT_MAPPING, "columns": columns})
    with pytest.raises(LedgerAccessError, match='column "amount_cents" does not exist'):
        ForeignLedgerSource(database_url, mapping).check()


def test_cli_audit_end_to_end(
    database_url: str,
    client_db: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    payments, orders = scenario_sides(livemode=False)
    for order in orders:
        insert(client_db, order, uuid.uuid4())
    mapping_file = tmp_path / "client.toml"
    mapping_file.write_text(CLIENT_MAPPING_TOML, encoding="utf-8")

    class FakeStripe:
        def __init__(self, api_key: str, api_version: str) -> None:
            assert api_key == "rk_test_abc"

        def payments(self, created_from: int, created_to: int):
            return stripe_fake(payments)(created_from, created_to)

    monkeypatch.setattr("reconciler.adapters.stripe_api.StripeReadClient", FakeStripe)
    for name in ("DATABASE_URL", "STRIPE_WEBHOOK_SECRETS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("STRIPE_API_KEY", "rk_test_abc")
    monkeypatch.setenv("AUDIT_LEDGER_URL", database_url)
    monkeypatch.setenv("REPORT_BUSINESS_NAME", "Client & Co")
    password = urlsplit(database_url).password or "\x00never"

    code = cli.main(
        [
            "audit",
            "--since",
            T0.isoformat(),
            "--until",
            T1.isoformat(),
            "--mapping",
            str(mapping_file),
            "--out-dir",
            str(tmp_path / "reports"),
        ]
    )

    out, err = capsys.readouterr()
    assert code == cli.EXIT_FINDINGS, err
    assert f":{password}@" not in out + err
    assert "prefer AUDIT_LEDGER_URL" not in err  # the URL came from the environment
    assert f"({SCHEMA}.orders, read-only)" in out
    assert "Findings:         6" in out  # one of each kind, as in scenario()
    assert "Orders checked:   11" in out
    (html_file,) = (tmp_path / "reports").glob("audit-*.html")
    (json_file,) = (tmp_path / "reports").glob("audit-*.json")
    html = html_file.read_text(encoding="utf-8")
    assert "Client &amp; Co" in html
    assert "dashboard.stripe.com/test/payments/pi_ref" in html
    assert '"livemode": false' in json_file.read_text(encoding="utf-8")


def test_cli_audit_warns_when_the_ledger_looks_hidden_by_rls(
    database_url: str,
    client_db: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """A Supabase role without an RLS policy sees an empty table, not an error."""
    payments, _ = scenario_sides(livemode=False)

    class FakeStripe:
        def __init__(self, api_key: str, api_version: str) -> None:
            pass

        def payments(self, created_from: int, created_to: int):
            return stripe_fake(payments)(created_from, created_to)

    monkeypatch.setattr("reconciler.adapters.stripe_api.StripeReadClient", FakeStripe)
    monkeypatch.setenv("STRIPE_API_KEY", "rk_test_abc")
    monkeypatch.setenv("AUDIT_LEDGER_URL", database_url)
    mapping_file = tmp_path / "client.toml"
    mapping_file.write_text(CLIENT_MAPPING_TOML, encoding="utf-8")
    args = ["audit", "--since", T0.isoformat(), "--until", T1.isoformat()]
    out_dir = ["--out-dir", str(tmp_path / "reports"), "--mapping", str(mapping_file)]

    assert cli.main([*args, *out_dir]) == cli.EXIT_FINDINGS
    assert "needs a SELECT policy" in capsys.readouterr().err
