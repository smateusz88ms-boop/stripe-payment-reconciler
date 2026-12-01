"""Order state derivation.

Design: an order stores *facts* (amounts, payment state, dispute state, fulfilment time) and its
status is a pure function of those facts. Every merge is monotonic (max / precedence / newest),
so the final status does not depend on the order in which Stripe delivers events.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from uuid import UUID

from reconciler.domain.errors import ConsistencyError, NotFulfillableError
from reconciler.domain.models import (
    DisputeObserved,
    Order,
    OrderChange,
    OrderStatus,
    PaymentState,
    RefundObserved,
    SessionObserved,
)

OPEN_DISPUTE_STATUSES = frozenset(
    {"warning_needs_response", "warning_under_review", "needs_response", "under_review"}
)
TERMINAL_DISPUTE_STATUSES = frozenset({"won", "lost", "warning_closed", "prevented"})
DISPUTE_BLOCKING_STATUSES = OPEN_DISPUTE_STATUSES | {"lost"}

_PAYMENT_STATE_RANK = {PaymentState.UNPAID: 0, PaymentState.FAILED: 1, PaymentState.PAID: 2}
FULFILLABLE_STATUSES = frozenset({OrderStatus.PAID, OrderStatus.PARTIALLY_REFUNDED})


def derive_status(order: Order) -> OrderStatus:
    if order.dispute_status in DISPUTE_BLOCKING_STATUSES:
        return OrderStatus.DISPUTED
    if (
        order.amount_total is not None
        and order.amount_refunded > 0
        and order.amount_refunded >= order.amount_total
    ):
        return OrderStatus.REFUNDED
    if order.payment_state is PaymentState.FAILED:
        return OrderStatus.FAILED
    if order.payment_state is PaymentState.UNPAID:
        return OrderStatus.PENDING
    if order.fulfilled_at is not None:
        return OrderStatus.FULFILLED
    if order.amount_refunded > 0:
        return OrderStatus.PARTIALLY_REFUNDED
    return OrderStatus.PAID


def fulfillment_block_reason(order: Order) -> str | None:
    """None when the order may be shipped, otherwise a human-readable reason."""
    if not order.livemode:
        return "test mode payment"
    if order.fulfilled_at is not None:
        return "already fulfilled"
    if order.status not in FULFILLABLE_STATUSES:
        return f"status is {order.status.value}"
    if order.shipping is None or not order.shipping.is_shippable:
        return "missing or incomplete shipping address"
    return None


def is_fulfillable(order: Order) -> bool:
    return fulfillment_block_reason(order) is None


def new_order(order_id: UUID, livemode: bool, payment_intent_id: str | None) -> Order:
    order = Order(
        id=order_id,
        livemode=livemode,
        checkout_session_id=None,
        payment_intent_id=payment_intent_id,
        stripe_created=None,
        currency=None,
        amount_total=None,
        amount_refunded=0,
        payment_state=PaymentState.UNPAID,
        dispute_status=None,
        dispute_observed_at=None,
        customer_email=None,
        shipping=None,
        fulfilled_at=None,
        status=OrderStatus.PENDING,
    )
    return replace(order, status=derive_status(order))


def _merge_payment_intent(order: Order, payment_intent_id: str | None) -> str | None:
    if payment_intent_id is None:
        return order.payment_intent_id
    if order.payment_intent_id is not None and order.payment_intent_id != payment_intent_id:
        raise ConsistencyError(
            f"Order {order.id} bound to {order.payment_intent_id}, got {payment_intent_id}"
        )
    return payment_intent_id


def _merge_session(order: Order, change: SessionObserved) -> Order:
    if (
        order.checkout_session_id is not None
        and order.checkout_session_id != change.checkout_session_id
    ):
        raise ConsistencyError(
            f"Order {order.id} bound to {order.checkout_session_id}, "
            f"got {change.checkout_session_id}"
        )
    payment_state = max(
        order.payment_state, change.payment_state, key=lambda s: _PAYMENT_STATE_RANK[s]
    )
    return replace(
        order,
        checkout_session_id=change.checkout_session_id,
        payment_intent_id=_merge_payment_intent(order, change.payment_intent_id),
        stripe_created=change.stripe_created,
        currency=change.currency or order.currency,
        amount_total=(
            change.amount_total if change.amount_total is not None else order.amount_total
        ),
        payment_state=payment_state,
        customer_email=change.customer_email or order.customer_email,
        shipping=change.shipping or order.shipping,
    )


def _merge_refund(order: Order, change: RefundObserved) -> Order:
    return replace(
        order,
        payment_intent_id=_merge_payment_intent(order, change.payment_intent_id),
        currency=order.currency or change.currency,
        amount_total=order.amount_total if order.amount_total is not None else change.charge_amount,
        # charge.amount_refunded is cumulative and monotonic, so max() is order-independent.
        amount_refunded=max(order.amount_refunded, change.amount_refunded),
    )


def _dispute_key(status: str | None, observed_at: int | None) -> tuple[int, int]:
    terminal = 1 if status in TERMINAL_DISPUTE_STATUSES else 0
    return (observed_at if observed_at is not None else -1, terminal)


def _merge_dispute(order: Order, change: DisputeObserved) -> Order:
    payment_intent_id = _merge_payment_intent(order, change.payment_intent_id)
    current_key = _dispute_key(order.dispute_status, order.dispute_observed_at)
    incoming_key = _dispute_key(change.dispute_status, change.observed_at)
    if order.dispute_status is not None and incoming_key < current_key:
        return replace(order, payment_intent_id=payment_intent_id)
    return replace(
        order,
        payment_intent_id=payment_intent_id,
        dispute_status=change.dispute_status,
        dispute_observed_at=change.observed_at,
    )


def apply_change(current: Order | None, change: OrderChange, new_id: Callable[[], UUID]) -> Order:
    base = (
        current
        if current is not None
        else new_order(new_id(), change.livemode, change.payment_intent_id)
    )
    if base.livemode != change.livemode:
        raise ConsistencyError(f"Order {base.id}: livemode mismatch")

    if isinstance(change, SessionObserved):
        merged = _merge_session(base, change)
    elif isinstance(change, RefundObserved):
        merged = _merge_refund(base, change)
    elif isinstance(change, DisputeObserved):
        merged = _merge_dispute(base, change)
    else:  # pragma: no cover - exhaustive over OrderChange
        raise TypeError(f"Unsupported change: {type(change).__name__}")
    return replace(merged, status=derive_status(merged))


def mark_fulfilled(order: Order, at: datetime) -> Order:
    reason = fulfillment_block_reason(order)
    if reason is not None:
        raise NotFulfillableError(f"Order {order.id} cannot be fulfilled: {reason}")
    fulfilled = replace(order, fulfilled_at=at)
    return replace(fulfilled, status=derive_status(fulfilled))
