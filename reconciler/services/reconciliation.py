from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from reconciler.domain.models import Order, PaymentState
from reconciler.domain.ports import PaymentsSource, TransactionFactory
from reconciler.domain.reconcile import Finding, LedgerOrder, reconcile
from reconciler.domain.state_machine import is_fulfillable

DEFAULT_MARGIN_SECONDS = 24 * 3600


def to_ledger_order(order: Order) -> LedgerOrder:
    return LedgerOrder(
        order_id=str(order.id),
        checkout_session_id=order.checkout_session_id,
        payment_intent_id=order.payment_intent_id,
        livemode=order.livemode,
        amount_total=order.amount_total,
        claims_paid=order.payment_state is PaymentState.PAID,
        in_fulfillment_queue=is_fulfillable(order),
    )


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    generated_at: datetime
    livemode: bool
    window_start: datetime
    window_end: datetime
    stripe_payments_checked: int
    ledger_orders_checked: int
    findings: tuple[Finding, ...]

    @property
    def ok(self) -> bool:
        return not self.findings

    def counts(self) -> dict[str, int]:
        return dict(sorted(Counter(f.kind.value for f in self.findings).items()))

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "livemode": self.livemode,
            "window_start": self.window_start.isoformat(),
            "window_end": self.window_end.isoformat(),
            "stripe_payments_checked": self.stripe_payments_checked,
            "ledger_orders_checked": self.ledger_orders_checked,
            "ok": self.ok,
            "counts": self.counts(),
            "findings": [
                {**asdict(f), "kind": f.kind.value, "order_ids": list(f.order_ids)}
                for f in self.findings
            ],
        }


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ReconciliationService:
    def __init__(
        self,
        transaction_factory: TransactionFactory,
        payments_source: PaymentsSource,
        margin_seconds: int = DEFAULT_MARGIN_SECONDS,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._transaction = transaction_factory
        self._payments = payments_source
        self._margin = margin_seconds
        self._clock = clock

    def run(
        self, window_start: datetime, window_end: datetime, livemode: bool
    ) -> ReconciliationReport:
        if window_start.tzinfo is None or window_end.tzinfo is None:
            raise ValueError("Window bounds must be timezone-aware")
        if window_end <= window_start:
            raise ValueError("window_end must be after window_start")

        start = int(window_start.timestamp())
        end = int(window_end.timestamp())

        # Stripe side is fetched with a margin so edge orders are not reported as orphans.
        payments = list(self._payments(start - self._margin, end + self._margin))
        with self._transaction() as tx:
            orders = tx.list_orders_by_stripe_created(livemode, start, end)
        ledger = [to_ledger_order(o) for o in orders]

        findings = reconcile(
            payments, ledger, livemode=livemode, window_start=start, window_end=end
        )
        return ReconciliationReport(
            generated_at=self._clock(),
            livemode=livemode,
            window_start=window_start,
            window_end=window_end,
            stripe_payments_checked=sum(
                1 for p in payments if p.livemode == livemode and start <= p.created <= end
            ),
            ledger_orders_checked=len(ledger),
            findings=tuple(findings),
        )
