from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from reconciler.domain.errors import OrderNotFoundError
from reconciler.domain.models import Order
from reconciler.domain.ports import TransactionFactory
from reconciler.domain.state_machine import mark_fulfilled


def _utcnow() -> datetime:
    return datetime.now(UTC)


class FulfillmentService:
    def __init__(
        self,
        transaction_factory: TransactionFactory,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._transaction = transaction_factory
        self._clock = clock

    def queue(self, limit: int = 100) -> list[Order]:
        with self._transaction() as tx:
            return tx.list_fulfillment_queue(limit)

    def mark_fulfilled(self, order_id: UUID) -> Order:
        """Row lock + domain guard: a refund processed concurrently cannot be shipped."""
        with self._transaction() as tx:
            order = tx.get_order_for_update(order_id)
            if order is None:
                raise OrderNotFoundError(str(order_id))
            fulfilled = mark_fulfilled(order, self._clock())
            tx.save_order(fulfilled)
        return fulfilled
