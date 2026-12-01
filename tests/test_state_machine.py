from __future__ import annotations

import itertools
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

import pytest

from reconciler.domain.errors import ConsistencyError, NotFulfillableError
from reconciler.domain.events import parse_event, to_change
from reconciler.domain.models import Order, OrderChange, OrderStatus
from reconciler.domain.state_machine import apply_change, is_fulfillable, mark_fulfilled
from tests import factories as f

FIXED_ID = UUID("00000000-0000-4000-8000-000000000001")
SHIPPED_AT = datetime(2025, 12, 2, tzinfo=UTC)


def change_of(event_type: str, obj: dict, created: int = f.NOW - 30) -> OrderChange:
    result = to_change(parse_event(f.event(event_type, obj, created=created)))
    assert result is not None
    return result


def fold(changes: list[OrderChange], start: Order | None = None) -> Order:
    order = start
    for change in changes:
        order = apply_change(order, change, lambda: FIXED_ID)
    assert order is not None
    return order


SESSION_PAID = change_of("checkout.session.completed", f.checkout_session())
SESSION_UNPAID = change_of(
    "checkout.session.completed", f.checkout_session(payment_status="unpaid")
)
ASYNC_SUCCEEDED = change_of(
    "checkout.session.async_payment_succeeded", f.checkout_session(payment_status="paid")
)
REFUND_PARTIAL = change_of("charge.refunded", f.charge(amount_refunded=500))
REFUND_FULL = change_of("charge.refunded", f.charge(amount_refunded=1295))
DISPUTE_OPEN = change_of("charge.dispute.created", f.dispute(status="needs_response"), f.NOW - 20)
DISPUTE_WON = change_of("charge.dispute.closed", f.dispute(status="won"), f.NOW - 10)
DISPUTE_LOST = change_of("charge.dispute.closed", f.dispute(status="lost"), f.NOW - 10)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ([SESSION_PAID], OrderStatus.PAID),
        ([SESSION_UNPAID], OrderStatus.PENDING),
        ([SESSION_PAID, REFUND_FULL], OrderStatus.REFUNDED),
        ([SESSION_PAID, REFUND_PARTIAL], OrderStatus.PARTIALLY_REFUNDED),
        ([SESSION_PAID, REFUND_PARTIAL, REFUND_FULL], OrderStatus.REFUNDED),
        ([SESSION_UNPAID, ASYNC_SUCCEEDED, REFUND_PARTIAL], OrderStatus.PARTIALLY_REFUNDED),
        ([SESSION_PAID, DISPUTE_OPEN], OrderStatus.DISPUTED),
        ([SESSION_PAID, DISPUTE_OPEN, DISPUTE_WON], OrderStatus.PAID),
        ([SESSION_PAID, DISPUTE_OPEN, DISPUTE_LOST], OrderStatus.DISPUTED),
    ],
    ids=lambda v: v.value if isinstance(v, OrderStatus) else None,
)
def test_final_status_is_independent_of_delivery_order(
    changes: list[OrderChange], expected: OrderStatus
) -> None:
    for permutation in itertools.permutations(changes):
        assert fold(list(permutation)).status is expected, permutation


def test_refund_first_creates_placeholder_then_session_completes_it() -> None:
    placeholder = fold([REFUND_FULL])
    assert placeholder.status is OrderStatus.REFUNDED
    assert placeholder.checkout_session_id is None
    completed = fold([SESSION_PAID], placeholder)
    assert completed.checkout_session_id == "cs_test_001"
    assert completed.status is OrderStatus.REFUNDED
    assert not is_fulfillable(completed)


def test_livemode_mismatch_raises() -> None:
    live = fold([SESSION_PAID])
    test_mode_refund = change_of("charge.refunded", f.charge(livemode=False))
    with pytest.raises(ConsistencyError):
        apply_change(live, test_mode_refund, lambda: FIXED_ID)


def test_different_payment_intent_for_same_session_raises() -> None:
    order = fold([SESSION_PAID])
    other = change_of("checkout.session.completed", f.checkout_session(payment_intent="pi_other"))
    with pytest.raises(ConsistencyError):
        apply_change(order, other, lambda: FIXED_ID)


def test_mark_fulfilled_paid_live_order() -> None:
    order = mark_fulfilled(fold([SESSION_PAID]), SHIPPED_AT)
    assert order.status is OrderStatus.FULFILLED
    assert order.fulfilled_at == SHIPPED_AT


def test_refund_after_fulfillment_is_reported_as_refunded() -> None:
    shipped = mark_fulfilled(fold([SESSION_PAID]), SHIPPED_AT)
    refunded = fold([REFUND_FULL], shipped)
    assert refunded.status is OrderStatus.REFUNDED
    assert refunded.fulfilled_at == SHIPPED_AT


@pytest.mark.parametrize(
    "order",
    [
        fold([change_of("checkout.session.completed", f.checkout_session(livemode=False))]),
        fold([SESSION_PAID, REFUND_FULL]),
        fold([SESSION_PAID, DISPUTE_OPEN]),
        fold([SESSION_UNPAID]),
        fold([change_of("checkout.session.completed", f.checkout_session(shipping="none"))]),
        mark_fulfilled(fold([SESSION_PAID]), SHIPPED_AT),
    ],
    ids=["test_mode", "refunded", "disputed", "unpaid", "no_shipping", "already_fulfilled"],
)
def test_not_fulfillable(order: Order) -> None:
    assert not is_fulfillable(order)
    with pytest.raises(NotFulfillableError):
        mark_fulfilled(order, SHIPPED_AT)


def test_incomplete_address_not_fulfillable() -> None:
    order = fold([SESSION_PAID])
    assert order.shipping is not None
    broken = replace(order, shipping=replace(order.shipping, postal_code=None))
    assert not is_fulfillable(broken)
