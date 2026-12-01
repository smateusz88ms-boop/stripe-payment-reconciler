"""Real PostgreSQL: constraints, row locks, concurrent deliveries, view vs domain predicate."""

from __future__ import annotations

import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from psycopg_pool import ConnectionPool

from reconciler.adapters.postgres import PostgresTransactionFactory
from reconciler.domain.models import OrderStatus
from reconciler.domain.state_machine import is_fulfillable
from reconciler.services.fulfillment import FulfillmentService
from reconciler.services.webhooks import WebhookOutcome, WebhookService
from tests import factories as f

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
