"""Interfaces the service layer depends on. Implemented by adapters (Postgres, Stripe HTTP)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import AbstractContextManager
from typing import Any, Protocol
from uuid import UUID

from reconciler.domain.models import Order, StripeEvent
from reconciler.domain.reconcile import LedgerOrder, StripePayment


class Transaction(Protocol):
    def claim_event(self, event: StripeEvent, raw: Mapping[str, Any]) -> bool:
        """Stores the event. Returns False if this event id was already stored (duplicate)."""

    def find_order_for_update(
        self, checkout_session_id: str | None, payment_intent_id: str | None
    ) -> Order | None:
        """Locks and returns the order matching either id. Raises ConsistencyError if two differ."""

    def get_order_for_update(self, order_id: UUID) -> Order | None: ...

    def save_order(self, order: Order) -> None: ...

    def list_orders_by_stripe_created(
        self, livemode: bool, created_from: int, created_to: int
    ) -> list[Order]: ...

    def list_fulfillment_queue(self, limit: int) -> list[Order]: ...


class TransactionFactory(Protocol):
    def __call__(self) -> AbstractContextManager[Transaction]: ...


class PaymentsSource(Protocol):
    def __call__(self, created_from: int, created_to: int) -> Iterable[StripePayment]: ...


class LedgerSource(Protocol):
    def __call__(self, created_from: int, created_to: int, livemode: bool) -> list[LedgerOrder]:
        """Orders created in [created_from, created_to] (unix seconds), mapped to `LedgerOrder`.

        Implementations: our own orders table (`TransactionLedgerSource`) and a client's
        database read through a column mapping (`ForeignLedgerSource`)."""
