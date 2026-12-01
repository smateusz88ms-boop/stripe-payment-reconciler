"""In-memory adapter mirroring the PostgreSQL adapter's contract:
transactional (all-or-nothing), unique session/intent ids, same fulfillment-queue predicate as the
`fulfillment_queue` view. Integration tests verify the real adapter against the same expectations.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any
from uuid import UUID

from reconciler.domain.errors import ConsistencyError
from reconciler.domain.models import Order, OrderStatus, StripeEvent


class UniqueViolation(Exception):
    pass


class InMemoryTransaction:
    def __init__(self, events: dict[str, Mapping[str, Any]], orders: dict[UUID, Order]) -> None:
        self.events = events
        self.orders = orders

    def claim_event(self, event: StripeEvent, raw: Mapping[str, Any]) -> bool:
        if event.id in self.events:
            return False
        self.events[event.id] = raw
        return True

    def find_order_for_update(
        self, checkout_session_id: str | None, payment_intent_id: str | None
    ) -> Order | None:
        matches = [
            o
            for o in self.orders.values()
            if (checkout_session_id is not None and o.checkout_session_id == checkout_session_id)
            or (payment_intent_id is not None and o.payment_intent_id == payment_intent_id)
        ]
        if len(matches) > 1:
            raise ConsistencyError("Ambiguous match")
        return matches[0] if matches else None

    def get_order_for_update(self, order_id: UUID) -> Order | None:
        return self.orders.get(order_id)

    def save_order(self, order: Order) -> None:
        for other in self.orders.values():
            if other.id == order.id:
                continue
            if order.checkout_session_id and other.checkout_session_id == order.checkout_session_id:
                raise UniqueViolation("checkout_session_id")
            if order.payment_intent_id and other.payment_intent_id == order.payment_intent_id:
                raise UniqueViolation("payment_intent_id")
        self.orders[order.id] = order

    def list_orders_by_stripe_created(
        self, livemode: bool, created_from: int, created_to: int
    ) -> list[Order]:
        return sorted(
            (
                o
                for o in self.orders.values()
                if o.livemode == livemode
                and o.stripe_created is not None
                and created_from <= o.stripe_created <= created_to
            ),
            key=lambda o: (o.stripe_created, str(o.id)),
        )

    def list_fulfillment_queue(self, limit: int) -> list[Order]:
        queued = [
            o
            for o in self.orders.values()
            if o.livemode
            and o.status in (OrderStatus.PAID, OrderStatus.PARTIALLY_REFUNDED)
            and o.fulfilled_at is None
            and o.shipping is not None
            and o.shipping.line1
            and o.shipping.city
            and o.shipping.postal_code
            and o.shipping.country
        ]
        queued.sort(key=lambda o: (o.stripe_created is None, o.stripe_created or 0, str(o.id)))
        return queued[:limit]


class InMemoryTransactionFactory:
    def __init__(self) -> None:
        self.events: dict[str, Mapping[str, Any]] = {}
        self.orders: dict[UUID, Order] = {}

    @contextmanager
    def __call__(self) -> Iterator[InMemoryTransaction]:
        events = dict(self.events)
        orders = dict(self.orders)
        yield InMemoryTransaction(events, orders)
        # Reached only without exception: commit.
        self.events = events
        self.orders = orders
