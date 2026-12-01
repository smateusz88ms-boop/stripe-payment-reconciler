"""Pure comparison of Stripe's record of payments against an order ledger.

The ledger side is a neutral `LedgerOrder`, so the same diff can audit a foreign database
(e.g. a Lovable/Supabase `orders` table) once its rows are mapped to this shape.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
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


class FindingKind(StrEnum):
    MISSING_ORDER = "missing_order"
    DUPLICATE_ORDER = "duplicate_order"
    AMOUNT_MISMATCH = "amount_mismatch"
    REFUNDED_IN_QUEUE = "refunded_in_queue"
    UNPAID_IN_QUEUE = "unpaid_in_queue"
    ORPHAN_ORDER = "orphan_order"


@dataclass(frozen=True, slots=True)
class Finding:
    kind: FindingKind
    checkout_session_id: str | None
    payment_intent_id: str | None
    order_ids: tuple[str, ...]
    detail: str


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
                )
            )

        for order in matches:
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
                )
            )

    return findings
