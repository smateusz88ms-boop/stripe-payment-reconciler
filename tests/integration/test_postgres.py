"""Real PostgreSQL: constraints, row locks, concurrent deliveries, view vs domain predicate."""

from __future__ import annotations

import dataclasses
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg_pool import ConnectionPool

from reconciler.adapters.postgres import PostgresTransactionFactory
from reconciler.domain.models import OrderStatus
from reconciler.domain.reconcile import FindingKind, Severity, StripePayment
from reconciler.domain.state_machine import is_fulfillable
from reconciler.reporting import render_html
from reconciler.services.fulfillment import FulfillmentService
from reconciler.services.reconciliation import ReconciliationService, TransactionLedgerSource
from reconciler.services.webhooks import WebhookOutcome, WebhookService
from tests import factories as f
from tests.fakes import InMemoryTransactionFactory

pytestmark = pytest.mark.integration


def service(pg: PostgresTransactionFactory) -> WebhookService:
    return WebhookService(pg, [f.SECRET], clock=lambda: float(f.NOW))


def deliver(svc: WebhookService, payload: dict) -> WebhookOutcome:
    body, header = f.signed(payload)
    return svc.handle(body, header)


def deliver_with_retry(svc: WebhookService, payload: dict, attempts: int = 5) -> WebhookOutcome:
    """Simulates Stripe's retry after a 5xx caused by a concurrent first insert."""
    for attempt in range(attempts):
        try:
            return deliver(svc, payload)
        except psycopg.errors.UniqueViolation:
            time.sleep(0.05 * (attempt + 1))
    raise AssertionError("event not processed after retries")


def all_orders(pg: PostgresTransactionFactory):
    with pg() as tx:
        return tx.list_orders_by_stripe_created(True, 0, 2**62) + tx.list_orders_by_stripe_created(
            False, 0, 2**62
        )


def test_replayed_event_is_idempotent_pg(pg: PostgresTransactionFactory) -> None:
    svc = service(pg)
    payload = f.event("checkout.session.completed", f.checkout_session())
    assert [deliver(svc, payload) for _ in range(3)] == [
        WebhookOutcome.PROCESSED,
        WebhookOutcome.DUPLICATE,
        WebhookOutcome.DUPLICATE,
    ]
    assert len(all_orders(pg)) == 1


@pytest.mark.parametrize(
    "scenario",
    ["session_without_shipping", "dispute_before_session", "refunds_after_shipping_session"],
)
def test_recorded_stripe_payloads_pg(
    pg: PostgresTransactionFactory, pool: ConnectionPool, scenario: str
) -> None:
    """Real (anonymized) sandbox payloads give the same order in Postgres as in memory."""
    events = f.recorded(f"2026-11-18.endive/{scenario}.json")
    memory = InMemoryTransactionFactory()
    in_memory = WebhookService(memory, [f.SECRET], clock=lambda: float(f.NOW))

    svc = service(pg)
    assert [deliver(svc, e) for e in events] == [deliver(in_memory, e) for e in events]

    (stored,) = all_orders(pg)
    (expected,) = memory.orders.values()
    assert dataclasses.replace(stored, id=expected.id) == expected
    with pool.connection() as conn:
        rows = conn.execute("SELECT id, type FROM stripe_events ORDER BY id").fetchall()
    assert [(r["id"], r["type"]) for r in rows] == sorted({(e["id"], e["type"]) for e in events})


def test_concurrent_duplicate_deliveries_create_one_order(pg: PostgresTransactionFactory) -> None:
    svc = service(pg)
    payload = f.event("checkout.session.completed", f.checkout_session())
    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = Counter(pool.map(lambda _: deliver(svc, payload), range(8)))
    assert outcomes == Counter({WebhookOutcome.PROCESSED: 1, WebhookOutcome.DUPLICATE: 7})
    assert len(all_orders(pg)) == 1


def test_concurrent_first_events_converge(pg: PostgresTransactionFactory) -> None:
    svc = service(pg)
    session = f.event("checkout.session.completed", f.checkout_session())
    refund = f.event("charge.refunded", f.charge(amount_refunded=1295))
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda p: deliver_with_retry(svc, p), [session, refund]))
    orders = all_orders(pg)
    assert len(orders) == 1
    assert orders[0].status is OrderStatus.REFUNDED
    assert orders[0].checkout_session_id == "cs_test_001"


def test_fulfillment_queue_view_matches_domain_predicate(pg: PostgresTransactionFactory) -> None:
    svc = service(pg)
    scenarios = [
        [f.checkout_session(session_id="cs_live", payment_intent="pi_live")],
        [f.checkout_session(session_id="cs_test", payment_intent="pi_test", livemode=False)],
        [f.checkout_session(session_id="cs_noship", payment_intent="pi_noship", shipping="none")],
        [
            f.checkout_session(
                session_id="cs_unpaid", payment_intent="pi_unpaid", payment_status="unpaid"
            )
        ],
    ]
    for (session,) in scenarios:
        deliver(svc, f.event("checkout.session.completed", session))
    deliver(
        svc,
        f.event(
            "checkout.session.completed",
            f.checkout_session(session_id="cs_ref", payment_intent="pi_ref"),
        ),
    )
    deliver(
        svc, f.event("charge.refunded", f.charge(payment_intent="pi_ref", amount_refunded=1295))
    )
    deliver(
        svc,
        f.event(
            "checkout.session.completed",
            f.checkout_session(session_id="cs_part", payment_intent="pi_part"),
        ),
    )
    deliver(
        svc, f.event("charge.refunded", f.charge(payment_intent="pi_part", amount_refunded=100))
    )
    deliver(
        svc,
        f.event(
            "checkout.session.completed",
            f.checkout_session(session_id="cs_disp", payment_intent="pi_disp"),
        ),
    )
    deliver(svc, f.event("charge.dispute.created", f.dispute(payment_intent="pi_disp")))

    expected = {o.id for o in all_orders(pg) if is_fulfillable(o)}
    queued = {o.id for o in FulfillmentService(pg).queue(1000)}
    assert queued == expected
    assert {o.checkout_session_id for o in FulfillmentService(pg).queue(1000)} == {
        "cs_live",
        "cs_part",
    }


def test_order_roundtrip_preserves_all_facts(pg: PostgresTransactionFactory) -> None:
    svc = service(pg)
    deliver(svc, f.event("checkout.session.completed", f.checkout_session()))
    deliver(svc, f.event("charge.dispute.created", f.dispute(), created=f.NOW - 5))
    (order,) = all_orders(pg)
    with pg() as tx:
        tx.save_order(order)
    (reloaded,) = all_orders(pg)
    assert reloaded == order


def test_database_rejects_inconsistent_fulfilment(pool: ConnectionPool) -> None:
    with pytest.raises(psycopg.errors.CheckViolation), pool.connection() as conn:
        conn.execute(
            """
            INSERT INTO orders (id, livemode, checkout_session_id, payment_state, status,
                                fulfilled_at)
            VALUES (%s, true, 'cs_bad', 'paid', 'paid', now())
            """,
            (uuid.uuid4(),),
        )


def test_database_rejects_duplicate_payment_intent(pool: ConnectionPool) -> None:
    with pytest.raises(psycopg.errors.UniqueViolation), pool.connection() as conn:
        for session_id in ("cs_a", "cs_b"):
            conn.execute(
                """
                    INSERT INTO orders (id, livemode, checkout_session_id, payment_intent_id,
                                        payment_state, status)
                    VALUES (%s, true, %s, 'pi_same', 'paid', 'paid')
                    """,
                (uuid.uuid4(), session_id),
            )


def test_reconciliation_report_from_postgres_ledger(pg: PostgresTransactionFactory) -> None:
    """Orders written by the webhook pipeline, read back from Postgres, audited against Stripe."""
    svc = service(pg)
    for session_id, amount in (("cs_ok", 1295), ("cs_refunded", 4900), ("cs_short", 2000)):
        session = f.checkout_session(
            session_id=session_id, payment_intent=f"pi_{session_id}", amount_total=amount
        )
        deliver(svc, f.event("checkout.session.completed", session))
    # Stripe's view: cs_refunded was refunded (webhook lost), cs_short was charged less,
    # cs_lost was paid but never reached the ledger.
    created = f.NOW - 60
    stripe_side = [
        StripePayment("cs_ok", "pi_cs_ok", True, created, 1295, 0, True, "usd"),
        StripePayment("cs_refunded", "pi_cs_refunded", True, created, 4900, 4900, True, "usd"),
        StripePayment("cs_short", "pi_cs_short", True, created, 1800, 0, True, "usd"),
        StripePayment("cs_lost", "pi_cs_lost", True, created, 3100, 0, True, "usd"),
    ]
    window_end = datetime.fromtimestamp(f.NOW, UTC)
    report = ReconciliationService(
        TransactionLedgerSource(pg),
        lambda a, b: [p for p in stripe_side if a <= p.created <= b],
        clock=lambda: window_end,
        business_name="Integration Store",
    ).run(window_end - timedelta(days=1), window_end, livemode=True)

    by_kind = {x.kind: x for x in report.findings}
    assert set(by_kind) == {
        FindingKind.REFUNDED_IN_QUEUE,
        FindingKind.AMOUNT_MISMATCH,
        FindingKind.MISSING_ORDER,
    }
    refunded = by_kind[FindingKind.REFUNDED_IN_QUEUE]
    assert refunded.severity is Severity.CRITICAL
    assert (refunded.amount_at_risk, refunded.currency) == (4900, "usd")
    assert refunded.occurred_at == created
    assert by_kind[FindingKind.AMOUNT_MISMATCH].ledger_amount == 2000  # read back from Postgres
    assert by_kind[FindingKind.AMOUNT_MISMATCH].amount_at_risk == 200
    assert report.at_risk_total() == {"usd": 4900 + 200 + 3100}
    assert (report.transactions_checked, report.reconciled_transactions) == (4, 1)

    html = render_html(report)
    assert "<h1>Integration Store</h1>" in html
    assert "$82.00" in html
    assert 'href="https://dashboard.stripe.com/payments/pi_cs_refunded"' in html
