"""Failure modes from README, exercised through the webhook use case (signature -> DB)."""

from __future__ import annotations

import pytest

from reconciler.domain.errors import (
    ConsistencyError,
    NotFulfillableError,
    SignatureVerificationError,
)
from reconciler.domain.models import OrderStatus
from reconciler.domain.state_machine import fulfillment_block_reason
from reconciler.services.fulfillment import FulfillmentService
from reconciler.services.webhooks import WebhookOutcome, WebhookService
from tests import factories as f
from tests.fakes import InMemoryTransactionFactory


def deliver(service: WebhookService, payload: dict) -> WebhookOutcome:
    body, header = f.signed(payload)
    return service.handle(body, header)


def only_order(store: InMemoryTransactionFactory):
    assert len(store.orders) == 1
    return next(iter(store.orders.values()))


def test_replayed_event_is_idempotent(
    webhooks: WebhookService, store: InMemoryTransactionFactory
) -> None:
    payload = f.event("checkout.session.completed", f.checkout_session())
    outcomes = [deliver(webhooks, payload) for _ in range(3)]
    assert outcomes == [
        WebhookOutcome.PROCESSED,
        WebhookOutcome.DUPLICATE,
        WebhookOutcome.DUPLICATE,
    ]
    assert len(store.events) == 1
    assert only_order(store).status is OrderStatus.PAID


def test_out_of_order_refund(
    webhooks: WebhookService, store: InMemoryTransactionFactory, fulfillment: FulfillmentService
) -> None:
    deliver(webhooks, f.event("charge.refunded", f.charge(amount_refunded=1295)))
    deliver(webhooks, f.event("checkout.session.completed", f.checkout_session()))
    order = only_order(store)
    assert order.status is OrderStatus.REFUNDED
    assert fulfillment.queue() == []


def test_invalid_signature_rejected(
    webhooks: WebhookService, store: InMemoryTransactionFactory
) -> None:
    body, _ = f.signed(f.event("checkout.session.completed", f.checkout_session()))
    forged = f.signed({"x": 1}, secret="whsec_attacker")[1]
    with pytest.raises(SignatureVerificationError):
        webhooks.handle(body, forged)
    with pytest.raises(SignatureVerificationError):
        webhooks.handle(body, None)
    assert store.events == {}
    assert store.orders == {}


def test_test_mode_excluded_from_fulfillment(
    webhooks: WebhookService, store: InMemoryTransactionFactory, fulfillment: FulfillmentService
) -> None:
    deliver(webhooks, f.event("checkout.session.completed", f.checkout_session(livemode=False)))
    order = only_order(store)
    assert order.status is OrderStatus.PAID
    assert fulfillment_block_reason(order) == "test mode payment"
    assert fulfillment.queue() == []


def test_order_created_without_success_page(
    webhooks: WebhookService, store: InMemoryTransactionFactory, fulfillment: FulfillmentService
) -> None:
    # The buyer closed the tab after paying: only Stripe's webhook ever reaches us.
    deliver(webhooks, f.event("checkout.session.completed", f.checkout_session()))
    queue = fulfillment.queue()
    assert [o.checkout_session_id for o in queue] == ["cs_test_001"]
    assert queue[0].customer_email == "buyer@example.com"


def test_partial_refund_keeps_fulfillment(
    webhooks: WebhookService, fulfillment: FulfillmentService
) -> None:
    deliver(webhooks, f.event("checkout.session.completed", f.checkout_session()))
    deliver(webhooks, f.event("charge.refunded", f.charge(amount_refunded=300)))
    queue = fulfillment.queue()
    assert len(queue) == 1
    assert queue[0].status is OrderStatus.PARTIALLY_REFUNDED


def test_shipping_details_basil_api(
    webhooks: WebhookService, store: InMemoryTransactionFactory
) -> None:
    deliver(webhooks, f.event("checkout.session.completed", f.checkout_session(shipping="basil")))
    shipping = only_order(store).shipping
    assert shipping is not None and shipping.city == "Washington"


def test_failed_processing_does_not_consume_event(
    webhooks: WebhookService, store: InMemoryTransactionFactory
) -> None:
    deliver(webhooks, f.event("checkout.session.completed", f.checkout_session()))
    conflicting = f.event(
        "checkout.session.completed", f.checkout_session(payment_intent="pi_conflict")
    )
    with pytest.raises(ConsistencyError):
        deliver(webhooks, conflicting)
    # Rolled back: Stripe's retry will be processed again, not swallowed as a duplicate.
    assert conflicting["id"] not in store.events
    assert only_order(store).payment_intent_id == "pi_test_001"


def test_unhandled_event_is_stored_and_ignored(
    webhooks: WebhookService, store: InMemoryTransactionFactory
) -> None:
    payload = f.event("customer.created", {"id": "cus_1", "livemode": True})
    assert deliver(webhooks, payload) is WebhookOutcome.IGNORED
    assert payload["id"] in store.events
    assert store.orders == {}


def test_refund_cannot_be_shipped_after_queue_read(
    webhooks: WebhookService, fulfillment: FulfillmentService
) -> None:
    deliver(webhooks, f.event("checkout.session.completed", f.checkout_session()))
    queued = fulfillment.queue()[0]
    deliver(webhooks, f.event("charge.refunded", f.charge(amount_refunded=1295)))
    with pytest.raises(NotFulfillableError):
        fulfillment.mark_fulfilled(queued.id)


def test_fulfillment_removes_order_from_queue(
    webhooks: WebhookService, fulfillment: FulfillmentService
) -> None:
    deliver(webhooks, f.event("checkout.session.completed", f.checkout_session()))
    order = fulfillment.mark_fulfilled(fulfillment.queue()[0].id)
    assert order.status is OrderStatus.FULFILLED
    assert fulfillment.queue() == []
