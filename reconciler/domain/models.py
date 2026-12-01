"""Domain model. Pure data, no I/O."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID


class PaymentState(StrEnum):
    UNPAID = "unpaid"
    FAILED = "failed"
    PAID = "paid"


class OrderStatus(StrEnum):
    PENDING = "pending"
    PAID = "paid"
    PARTIALLY_REFUNDED = "partially_refunded"
    REFUNDED = "refunded"
    DISPUTED = "disputed"
    FAILED = "failed"
    FULFILLED = "fulfilled"


@dataclass(frozen=True, slots=True)
class ShippingAddress:
    name: str | None
    line1: str | None
    line2: str | None
    city: str | None
    state: str | None
    postal_code: str | None
    country: str | None

    @property
    def is_shippable(self) -> bool:
        return bool(self.line1 and self.city and self.postal_code and self.country)


@dataclass(frozen=True, slots=True)
class Order:
    """Facts known about a payment. `status` is always derived from facts, never set directly."""

    id: UUID
    livemode: bool
    checkout_session_id: str | None
    payment_intent_id: str | None
    stripe_created: int | None
    currency: str | None
    amount_total: int | None
    amount_refunded: int
    payment_state: PaymentState
    dispute_status: str | None
    dispute_observed_at: int | None
    customer_email: str | None
    shipping: ShippingAddress | None
    fulfilled_at: datetime | None
    status: OrderStatus


@dataclass(frozen=True, slots=True)
class StripeEvent:
    id: str
    type: str
    livemode: bool
    created: int
    api_version: str | None
    object: Mapping[str, Any]


# --- Normalized changes produced from Stripe events -------------------------------------------


@dataclass(frozen=True, slots=True)
class SessionObserved:
    checkout_session_id: str
    payment_intent_id: str | None
    livemode: bool
    stripe_created: int
    currency: str | None
    amount_total: int | None
    payment_state: PaymentState
    customer_email: str | None
    shipping: ShippingAddress | None


@dataclass(frozen=True, slots=True)
class RefundObserved:
    payment_intent_id: str
    livemode: bool
    currency: str | None
    charge_amount: int
    amount_refunded: int

    @property
    def checkout_session_id(self) -> None:
        return None


@dataclass(frozen=True, slots=True)
class DisputeObserved:
    payment_intent_id: str
    livemode: bool
    dispute_status: str
    observed_at: int

    @property
    def checkout_session_id(self) -> None:
        return None


OrderChange = SessionObserved | RefundObserved | DisputeObserved
