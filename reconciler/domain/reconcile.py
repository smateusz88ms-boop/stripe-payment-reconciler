"""Pure comparison of Stripe's record of payments against an order ledger.

The ledger side is a neutral `LedgerOrder`, so the same diff can audit a foreign database
(e.g. a Lovable/Supabase `orders` table) once its rows are mapped to this shape.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum


@dataclass(frozen=True, slots=True)
class StripePayment:
    checkout_session_id: str
    payment_intent_id: str | None
    livemode: bool
    created: int
    amount_total: int | None
    amount_refunded: int
    paid: bool
    currency: str | None = None

    @property
    def fully_refunded(self) -> bool:
        return (
            self.amount_total is not None
            and self.amount_refunded > 0
            and self.amount_refunded >= self.amount_total
        )


@dataclass(frozen=True, slots=True)
class LedgerOrder:
    order_id: str
    checkout_session_id: str | None
    payment_intent_id: str | None
    livemode: bool
    amount_total: int | None
    claims_paid: bool
    in_fulfillment_queue: bool
    currency: str | None = None
    created: int | None = None


class Severity(StrEnum):
    """How much damage a finding can do. Declaration order is the display order."""

    CRITICAL = "critical"  # goods can ship without money
    HIGH = "high"  # customer paid, order is missing or duplicated
    MEDIUM = "medium"  # money collected, records show the wrong total
    LOW = "low"  # records disagree, may be legitimate

    @property
    def rank(self) -> int:
        return list(Severity).index(self)


class FindingKind(StrEnum):
    # Declaration order is the canonical order of checks in reports.
    REFUNDED_IN_QUEUE = "refunded_in_queue"
    UNPAID_IN_QUEUE = "unpaid_in_queue"
    MISSING_ORDER = "missing_order"
    DUPLICATE_ORDER = "duplicate_order"
    AMOUNT_MISMATCH = "amount_mismatch"
    ORPHAN_ORDER = "orphan_order"

    @property
    def severity(self) -> Severity:
        return SEVERITY_BY_KIND[self]


SEVERITY_BY_KIND: dict[FindingKind, Severity] = {
    FindingKind.REFUNDED_IN_QUEUE: Severity.CRITICAL,
    FindingKind.UNPAID_IN_QUEUE: Severity.CRITICAL,
    FindingKind.MISSING_ORDER: Severity.HIGH,
    FindingKind.DUPLICATE_ORDER: Severity.HIGH,
    FindingKind.AMOUNT_MISMATCH: Severity.MEDIUM,
    FindingKind.ORPHAN_ORDER: Severity.LOW,
}


@dataclass(frozen=True, slots=True)
class Finding:
    """One discrepancy. Amounts are in the currency's smallest unit (cents for USD).

    `amount_at_risk` is what the merchant can lose if the finding is ignored:
    - REFUNDED_IN_QUEUE, UNPAID_IN_QUEUE, ORPHAN_ORDER: the order value;
    - MISSING_ORDER: the amount the customer paid;
    - DUPLICATE_ORDER: the payment amount times the number of extra orders;
    - AMOUNT_MISMATCH: the absolute difference between Stripe and the ledger.
    Unknown amounts count as 0, never as a guess.
    """

    kind: FindingKind
    checkout_session_id: str | None
    payment_intent_id: str | None
    order_ids: tuple[str, ...]
    detail: str
    amount_at_risk: int = 0
    currency: str | None = None
    stripe_amount: int | None = None
    ledger_amount: int | None = None
    amount_refunded: int = 0
    occurred_at: int | None = None

    @property
    def severity(self) -> Severity:
        return self.kind.severity


def _currency(*candidates: str | None) -> str | None:
    for value in candidates:
        if value:
            return value.strip().lower()
    return None


def _first_known(*amounts: int | None) -> int:
    for value in amounts:
        if value is not None:
            return value
    return 0


def _matching_orders(
    payment: StripePayment,
    by_session: dict[str, list[LedgerOrder]],
    by_intent: dict[str, list[LedgerOrder]],
) -> list[LedgerOrder]:
    matched: dict[str, LedgerOrder] = {
        o.order_id: o for o in by_session.get(payment.checkout_session_id, [])
    }
    if payment.payment_intent_id is not None:
        for o in by_intent.get(payment.payment_intent_id, []):
            matched.setdefault(o.order_id, o)
    return sorted(matched.values(), key=lambda o: o.order_id)


def reconcile(
    stripe_payments: Iterable[StripePayment],
    ledger_orders: Iterable[LedgerOrder],
    *,
    livemode: bool,
    window_start: int,
    window_end: int,
) -> list[Finding]:
    """Compares both sides.

    `stripe_payments` should cover a wider window than `ledger_orders` (safety margin), so that
    orders near the window edges are not reported as orphans. Only payments created inside
    [window_start, window_end] can produce MISSING_ORDER.
    """
    payments = [p for p in stripe_payments if p.livemode == livemode]
    orders = [o for o in ledger_orders if o.livemode == livemode]

    by_session: dict[str, list[LedgerOrder]] = defaultdict(list)
    by_intent: dict[str, list[LedgerOrder]] = defaultdict(list)
    for order in orders:
        if order.checkout_session_id:
            by_session[order.checkout_session_id].append(order)
        if order.payment_intent_id:
            by_intent[order.payment_intent_id].append(order)

    findings: list[Finding] = []
    confirmed_paid_order_ids: set[str] = set()

    for payment in sorted(payments, key=lambda p: (p.created, p.checkout_session_id)):
        matches = _matching_orders(payment, by_session, by_intent)
        ids = tuple(o.order_id for o in matches)
        in_window = window_start <= payment.created <= window_end

        if not payment.paid:
            for order in matches:
                if order.in_fulfillment_queue:
                    findings.append(
                        Finding(
                            FindingKind.UNPAID_IN_QUEUE,
                            payment.checkout_session_id,
                            payment.payment_intent_id,
                            (order.order_id,),
                            "Stripe reports the session as unpaid, ledger queues it for shipping",
                            amount_at_risk=_first_known(order.amount_total, payment.amount_total),
                            currency=_currency(payment.currency, order.currency),
                            stripe_amount=payment.amount_total,
                            ledger_amount=order.amount_total,
                            occurred_at=payment.created,
                        )
                    )
            continue

        confirmed_paid_order_ids.update(ids)

        if not matches:
            if in_window:
                findings.append(
                    Finding(
                        FindingKind.MISSING_ORDER,
                        payment.checkout_session_id,
                        payment.payment_intent_id,
                        (),
                        "Paid in Stripe, no order in ledger",
                        amount_at_risk=_first_known(payment.amount_total),
                        currency=_currency(payment.currency),
                        stripe_amount=payment.amount_total,
                        amount_refunded=payment.amount_refunded,
                        occurred_at=payment.created,
                    )
                )
            continue

        if len(matches) > 1:
            findings.append(
                Finding(
                    FindingKind.DUPLICATE_ORDER,
                    payment.checkout_session_id,
                    payment.payment_intent_id,
                    ids,
                    f"{len(matches)} ledger orders for one payment",
                    amount_at_risk=_first_known(payment.amount_total) * (len(matches) - 1),
                    currency=_currency(payment.currency, *(o.currency for o in matches)),
                    stripe_amount=payment.amount_total,
                    amount_refunded=payment.amount_refunded,
                    occurred_at=payment.created,
                )
            )

        for order in matches:
            currency = _currency(payment.currency, order.currency)
            if (
                payment.amount_total is not None
                and order.amount_total is not None
                and payment.amount_total != order.amount_total
            ):
                findings.append(
                    Finding(
                        FindingKind.AMOUNT_MISMATCH,
                        payment.checkout_session_id,
                        payment.payment_intent_id,
                        (order.order_id,),
                        f"Stripe {payment.amount_total} vs ledger {order.amount_total}",
                        amount_at_risk=abs(payment.amount_total - order.amount_total),
                        currency=currency,
                        stripe_amount=payment.amount_total,
                        ledger_amount=order.amount_total,
                        amount_refunded=payment.amount_refunded,
                        occurred_at=payment.created,
                    )
                )
            if payment.fully_refunded and order.in_fulfillment_queue:
                findings.append(
                    Finding(
                        FindingKind.REFUNDED_IN_QUEUE,
                        payment.checkout_session_id,
                        payment.payment_intent_id,
                        (order.order_id,),
                        "Fully refunded in Stripe, still queued for shipping",
                        amount_at_risk=_first_known(order.amount_total, payment.amount_total),
                        currency=currency,
                        stripe_amount=payment.amount_total,
                        ledger_amount=order.amount_total,
                        amount_refunded=payment.amount_refunded,
                        occurred_at=payment.created,
                    )
                )

    for order in sorted(orders, key=lambda o: o.order_id):
        if order.claims_paid and order.order_id not in confirmed_paid_order_ids:
            findings.append(
                Finding(
                    FindingKind.ORPHAN_ORDER,
                    order.checkout_session_id,
                    order.payment_intent_id,
                    (order.order_id,),
                    "Ledger marks order as paid, Stripe has no matching paid session",
                    amount_at_risk=_first_known(order.amount_total),
                    currency=_currency(order.currency),
                    ledger_amount=order.amount_total,
                    occurred_at=order.created,
                )
            )

    return findings


def transaction_key(finding: Finding, session_by_intent: Mapping[str, str]) -> str:
    """Identifies the transaction a finding belongs to: one Stripe Checkout Session, or, for an
    order that points to nothing Stripe knows about, that order's own Stripe ids or order id."""
    intent = finding.payment_intent_id
    if intent is not None and intent in session_by_intent:
        return f"cs:{session_by_intent[intent]}"
    if finding.checkout_session_id:
        return f"cs:{finding.checkout_session_id}"
    if intent:
        return f"pi:{intent}"
    return f"order:{finding.order_ids[0]}" if finding.order_ids else "order:?"


def affected_transactions(
    findings: Iterable[Finding], stripe_payments: Iterable[StripePayment]
) -> dict[str, Severity]:
    """Maps each affected transaction to the worst severity among its findings, so one payment
    with two findings (e.g. unpaid in queue + orphan) is counted once, at its worst."""
    session_by_intent = {
        p.payment_intent_id: p.checkout_session_id for p in stripe_payments if p.payment_intent_id
    }
    worst: dict[str, Severity] = {}
    for finding in findings:
        key = transaction_key(finding, session_by_intent)
        current = worst.get(key)
        if current is None or finding.severity.rank < current.rank:
            worst[key] = finding.severity
    return worst
