"""Translation of raw Stripe events into normalized domain changes.

Handles both payload shapes for shipping details:
- API >= 2025-03-31.basil: checkout.session.collected_information.shipping_details
- older API versions:      checkout.session.shipping_details (or legacy `shipping`)
The shape depends on the API version configured on the webhook endpoint, not on our code.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from reconciler.domain.errors import MalformedEventError
from reconciler.domain.models import (
    DisputeObserved,
    OrderChange,
    PaymentState,
    RefundObserved,
    SessionObserved,
    ShippingAddress,
    StripeEvent,
)

SESSION_EVENTS: Mapping[str, PaymentState | None] = {
    # None = derive from session.payment_status
    "checkout.session.completed": None,
    "checkout.session.async_payment_succeeded": PaymentState.PAID,
    "checkout.session.async_payment_failed": PaymentState.FAILED,
}
REFUND_EVENTS = frozenset({"charge.refunded"})
DISPUTE_EVENTS = frozenset(
    {"charge.dispute.created", "charge.dispute.updated", "charge.dispute.closed"}
)
HANDLED_EVENT_TYPES = frozenset(SESSION_EVENTS) | REFUND_EVENTS | DISPUTE_EVENTS


def parse_event(raw: Any) -> StripeEvent:
    if not isinstance(raw, Mapping):
        raise MalformedEventError("Event payload is not a JSON object")
    try:
        event_id = raw["id"]
        event_type = raw["type"]
        livemode = raw["livemode"]
        created = raw["created"]
        obj = raw["data"]["object"]
    except (KeyError, TypeError) as exc:
        raise MalformedEventError(f"Missing event field: {exc}") from exc

    if not isinstance(event_id, str) or not event_id.startswith("evt_"):
        raise MalformedEventError("Invalid event id")
    if not isinstance(event_type, str) or not event_type:
        raise MalformedEventError("Invalid event type")
    if not isinstance(livemode, bool):
        raise MalformedEventError("Invalid livemode flag")
    if not isinstance(created, int) or isinstance(created, bool):
        raise MalformedEventError("Invalid created timestamp")
    if not isinstance(obj, Mapping):
        raise MalformedEventError("Invalid data.object")

    api_version = raw.get("api_version")
    return StripeEvent(
        id=event_id,
        type=event_type,
        livemode=livemode,
        created=created,
        api_version=api_version if isinstance(api_version, str) else None,
        object=obj,
    )


def _id_of(value: Any) -> str | None:
    """Stripe fields may be an id string or an expanded object."""
    if isinstance(value, str) and value:
        return value
    if isinstance(value, Mapping):
        inner = value.get("id")
        return inner if isinstance(inner, str) and inner else None
    return None


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _opt_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def extract_shipping(session: Mapping[str, Any]) -> ShippingAddress | None:
    details: Any = None
    collected = session.get("collected_information")
    if isinstance(collected, Mapping):
        details = collected.get("shipping_details")
    if not details:
        details = session.get("shipping_details") or session.get("shipping")
    if not isinstance(details, Mapping):
        return None
    address = details.get("address")
    if not isinstance(address, Mapping):
        return None
    return ShippingAddress(
        name=_opt_str(details.get("name")),
        line1=_opt_str(address.get("line1")),
        line2=_opt_str(address.get("line2")),
        city=_opt_str(address.get("city")),
        state=_opt_str(address.get("state")),
        postal_code=_opt_str(address.get("postal_code")),
        country=_opt_str(address.get("country")),
    )


def _session_change(event: StripeEvent) -> SessionObserved | None:
    session = event.object
    if session.get("mode") != "payment":
        return None
    session_id = _opt_str(session.get("id"))
    if session_id is None:
        raise MalformedEventError("Checkout session without id")
    created = _opt_int(session.get("created"))
    if created is None:
        raise MalformedEventError("Checkout session without created timestamp")

    forced_state = SESSION_EVENTS[event.type]
    if forced_state is not None:
        payment_state = forced_state
    else:
        payment_state = (
            PaymentState.PAID
            if session.get("payment_status") in ("paid", "no_payment_required")
            else PaymentState.UNPAID
        )

    customer_details = session.get("customer_details")
    email = (
        _opt_str(customer_details.get("email")) if isinstance(customer_details, Mapping) else None
    )
    return SessionObserved(
        checkout_session_id=session_id,
        payment_intent_id=_id_of(session.get("payment_intent")),
        livemode=event.livemode,
        stripe_created=created,
        currency=_opt_str(session.get("currency")),
        amount_total=_opt_int(session.get("amount_total")),
        payment_state=payment_state,
        customer_email=email or _opt_str(session.get("customer_email")),
        shipping=extract_shipping(session),
    )


def _refund_change(event: StripeEvent) -> RefundObserved | None:
    charge = event.object
    payment_intent_id = _id_of(charge.get("payment_intent"))
    if payment_intent_id is None:
        return None
    amount = _opt_int(charge.get("amount"))
    refunded = _opt_int(charge.get("amount_refunded"))
    if amount is None or refunded is None:
        raise MalformedEventError("Charge without amount/amount_refunded")
    return RefundObserved(
        payment_intent_id=payment_intent_id,
        livemode=event.livemode,
        currency=_opt_str(charge.get("currency")),
        charge_amount=amount,
        amount_refunded=refunded,
    )


def _dispute_change(event: StripeEvent) -> DisputeObserved | None:
    dispute = event.object
    payment_intent_id = _id_of(dispute.get("payment_intent"))
    if payment_intent_id is None:
        return None
    status = _opt_str(dispute.get("status"))
    if status is None:
        raise MalformedEventError("Dispute without status")
    return DisputeObserved(
        payment_intent_id=payment_intent_id,
        livemode=event.livemode,
        dispute_status=status,
        observed_at=event.created,
    )


def to_change(event: StripeEvent) -> OrderChange | None:
    """Returns None for events that do not affect orders (they are still stored)."""
    if event.type in SESSION_EVENTS:
        return _session_change(event)
    if event.type in REFUND_EVENTS:
        return _refund_change(event)
    if event.type in DISPUTE_EVENTS:
        return _dispute_change(event)
    return None
