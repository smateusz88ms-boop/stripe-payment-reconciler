from __future__ import annotations

from typing import Any

import pytest

from reconciler.domain.errors import MalformedEventError
from reconciler.domain.events import parse_event, to_change
from reconciler.domain.models import (
    DisputeObserved,
    PaymentState,
    RefundObserved,
    SessionObserved,
)
from tests import factories as f


def _change(payload: dict[str, Any]) -> Any:
    return to_change(parse_event(payload))


def test_shipping_details_basil_api() -> None:
    change = _change(f.event("checkout.session.completed", f.checkout_session(shipping="basil")))
    assert isinstance(change, SessionObserved)
    assert change.shipping is not None
    assert change.shipping.line1 == f.ADDRESS["line1"]
    assert change.shipping.is_shippable


def test_shipping_details_legacy_api() -> None:
    change = _change(
        f.event(
            "checkout.session.completed",
            f.checkout_session(shipping="legacy"),
            api_version="2024-06-20",
        )
    )
    assert isinstance(change, SessionObserved)
    assert change.shipping is not None
    assert change.shipping.postal_code == "20500"


def test_missing_shipping_is_none() -> None:
    change = _change(f.event("checkout.session.completed", f.checkout_session(shipping="none")))
    assert isinstance(change, SessionObserved)
    assert change.shipping is None


def test_completed_unpaid_async_session_is_unpaid() -> None:
    change = _change(
        f.event("checkout.session.completed", f.checkout_session(payment_status="unpaid"))
    )
    assert isinstance(change, SessionObserved)
    assert change.payment_state is PaymentState.UNPAID


@pytest.mark.parametrize(
    ("event_type", "expected"),
    [
        ("checkout.session.async_payment_succeeded", PaymentState.PAID),
        ("checkout.session.async_payment_failed", PaymentState.FAILED),
    ],
)
def test_async_payment_events(event_type: str, expected: PaymentState) -> None:
    change = _change(f.event(event_type, f.checkout_session(payment_status="unpaid")))
    assert isinstance(change, SessionObserved)
    assert change.payment_state is expected


def test_expanded_payment_intent_object_is_resolved_to_id() -> None:
    session = f.checkout_session()
    session["payment_intent"] = {"id": "pi_expanded", "object": "payment_intent"}
    change = _change(f.event("checkout.session.completed", session))
    assert isinstance(change, SessionObserved)
    assert change.payment_intent_id == "pi_expanded"


def test_subscription_session_ignored() -> None:
    assert (
        _change(f.event("checkout.session.completed", f.checkout_session(mode="subscription")))
        is None
    )


def test_refund_change() -> None:
    change = _change(f.event("charge.refunded", f.charge(amount_refunded=500)))
    assert change == RefundObserved(
        payment_intent_id="pi_test_001",
        livemode=True,
        currency="usd",
        charge_amount=1295,
        amount_refunded=500,
    )


def test_charge_without_payment_intent_ignored() -> None:
    assert _change(f.event("charge.refunded", f.charge(payment_intent=None))) is None


def test_dispute_change_uses_event_created_as_observation_time() -> None:
    change = _change(f.event("charge.dispute.created", f.dispute(), created=f.NOW - 5))
    assert isinstance(change, DisputeObserved)
    assert change.observed_at == f.NOW - 5
    assert change.dispute_status == "needs_response"


def test_unhandled_event_type_returns_none() -> None:
    assert _change(f.event("customer.created", {"id": "cus_1", "livemode": True})) is None


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {},
        {"id": "evt_1", "type": "x", "livemode": True, "created": 1},
        {"id": "nope", "type": "x", "livemode": True, "created": 1, "data": {"object": {}}},
        {"id": "evt_1", "type": "x", "livemode": "yes", "created": 1, "data": {"object": {}}},
        {"id": "evt_1", "type": "x", "livemode": True, "created": True, "data": {"object": {}}},
        {"id": "evt_1", "type": "x", "livemode": True, "created": 1, "data": {"object": []}},
    ],
)
def test_malformed_events_rejected(payload: Any) -> None:
    with pytest.raises(MalformedEventError):
        parse_event(payload)


def test_session_without_created_rejected() -> None:
    session = f.checkout_session()
    del session["created"]
    with pytest.raises(MalformedEventError):
        _change(f.event("checkout.session.completed", session))
