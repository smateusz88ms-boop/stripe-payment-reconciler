from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from reconciler.domain.models import Order, PaymentState
from reconciler.domain.ports import PaymentsSource, TransactionFactory
from reconciler.domain.reconcile import (
    Finding,
    FindingKind,
    LedgerOrder,
    Severity,
    StripePayment,
    affected_transactions,
    reconcile,
)
from reconciler.domain.state_machine import is_fulfillable
from reconciler.stripe_links import finding_url

DEFAULT_MARGIN_SECONDS = 24 * 3600
UNKNOWN_CURRENCY = "unknown"


def to_ledger_order(order: Order) -> LedgerOrder:
    return LedgerOrder(
        order_id=str(order.id),
        checkout_session_id=order.checkout_session_id,
        payment_intent_id=order.payment_intent_id,
        livemode=order.livemode,
        amount_total=order.amount_total,
        claims_paid=order.payment_state is PaymentState.PAID,
        in_fulfillment_queue=is_fulfillable(order),
        currency=order.currency,
        created=order.stripe_created,
    )


def _iso(timestamp: int | None) -> str | None:
    return None if timestamp is None else datetime.fromtimestamp(timestamp, UTC).isoformat()


def _sum_by_currency(findings: Iterable[Finding]) -> dict[str, int]:
    """Money at risk per currency. Different currencies are never added together."""
    totals: dict[str, int] = defaultdict(int)
    for finding in findings:
        if finding.amount_at_risk:
            totals[finding.currency or UNKNOWN_CURRENCY] += finding.amount_at_risk
    return dict(sorted(totals.items()))


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    generated_at: datetime
    livemode: bool
    window_start: datetime
    window_end: datetime
    stripe_payments_checked: int
    ledger_orders_checked: int
    findings: tuple[Finding, ...]
    # A transaction is one Stripe Checkout Session, or an order that matches nothing in Stripe.
    transactions_checked: int
    # Affected transactions per worst severity (a transaction with two findings counts once).
    affected_by_severity: Mapping[Severity, int]
    business_name: str | None = None

    @classmethod
    def build(
        cls,
        *,
        generated_at: datetime,
        livemode: bool,
        window_start: datetime,
        window_end: datetime,
        stripe_payments: Iterable[StripePayment],
        ledger_orders_checked: int,
        findings: Iterable[Finding],
        business_name: str | None = None,
    ) -> ReconciliationReport:
        """`stripe_payments` is everything fetched, margin included; it is filtered here."""
        start, end = int(window_start.timestamp()), int(window_end.timestamp())
        mode_payments = [p for p in stripe_payments if p.livemode == livemode]
        in_window = [p for p in mode_payments if start <= p.created <= end]
        findings = tuple(findings)
        affected = affected_transactions(findings, mode_payments)
        window_keys = {f"cs:{p.checkout_session_id}" for p in in_window}
        outside_window = sum(1 for key in affected if key not in window_keys)
        worst = Counter(affected.values())
        return cls(
            generated_at=generated_at,
            livemode=livemode,
            window_start=window_start,
            window_end=window_end,
            stripe_payments_checked=len(in_window),
            ledger_orders_checked=ledger_orders_checked,
            findings=findings,
            transactions_checked=len(in_window) + outside_window,
            affected_by_severity={s: worst.get(s, 0) for s in Severity},
            business_name=business_name,
        )

    @property
    def ok(self) -> bool:
        return not self.findings

    @property
    def report_id(self) -> str:
        mode = "LIVE" if self.livemode else "TEST"
        return f"RCN-{self.generated_at.astimezone(UTC):%Y%m%d-%H%M%S}-{mode}"

    @property
    def reconciled_transactions(self) -> int:
        return self.transactions_checked - sum(self.affected_by_severity.values())

    @property
    def health_percent(self) -> float | None:
        """Share of reconciled transactions. Never rounds to 100 while something is wrong,
        and never to 0 while something is right."""
        if self.transactions_checked == 0:
            return None
        reconciled = self.reconciled_transactions
        if reconciled == self.transactions_checked:
            return 100.0
        value = round(100 * reconciled / self.transactions_checked, 1)
        return min(max(value, 0.1 if reconciled else 0.0), 99.9)

    def counts(self) -> dict[str, int]:
        return dict(sorted(Counter(f.kind.value for f in self.findings).items()))

    def severity_counts(self) -> dict[str, int]:
        found = Counter(f.severity for f in self.findings)
        return {s.value: found.get(s, 0) for s in Severity}

    def at_risk_total(self) -> dict[str, int]:
        return _sum_by_currency(self.findings)

    def at_risk_by_severity(self) -> dict[str, dict[str, int]]:
        return {
            s.value: _sum_by_currency(f for f in self.findings if f.severity is s) for s in Severity
        }

    def checks(self) -> list[dict[str, Any]]:
        found = Counter(f.kind for f in self.findings)
        return [
            {"kind": k.value, "severity": k.severity.value, "found": found.get(k, 0)}
            for k in FindingKind
        ]

    def _finding_dict(self, finding: Finding) -> dict[str, Any]:
        return {
            **asdict(finding),
            "kind": finding.kind.value,
            "severity": finding.severity.value,
            "order_ids": list(finding.order_ids),
            "occurred_at": _iso(finding.occurred_at),
            "dashboard_url": finding_url(finding, self.livemode),
        }

    def to_dict(self) -> dict[str, Any]:
        ordered = sorted(self.findings, key=lambda f: f.severity.rank)  # stable within severity
        return {
            "report_id": self.report_id,
            "business_name": self.business_name,
            "generated_at": self.generated_at.isoformat(),
            "livemode": self.livemode,
            "window_start": self.window_start.isoformat(),
            "window_end": self.window_end.isoformat(),
            "stripe_payments_checked": self.stripe_payments_checked,
            "ledger_orders_checked": self.ledger_orders_checked,
            "transactions_checked": self.transactions_checked,
            "reconciled_transactions": self.reconciled_transactions,
            "health_percent": self.health_percent,
            "ok": self.ok,
            "counts": self.counts(),
            "severity_counts": self.severity_counts(),
            "affected_by_severity": {s.value: n for s, n in self.affected_by_severity.items()},
            "at_risk_total": self.at_risk_total(),
            "at_risk_by_severity": self.at_risk_by_severity(),
            "checks": self.checks(),
            "findings": [self._finding_dict(f) for f in ordered],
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
        business_name: str | None = None,
    ) -> None:
        self._transaction = transaction_factory
        self._payments = payments_source
        self._margin = margin_seconds
        self._clock = clock
        self._business_name = business_name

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
        return ReconciliationReport.build(
            generated_at=self._clock(),
            livemode=livemode,
            window_start=window_start,
            window_end=window_end,
            stripe_payments=payments,
            ledger_orders_checked=len(ledger),
            findings=findings,
            business_name=self._business_name,
        )
