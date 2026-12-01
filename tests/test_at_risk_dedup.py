"""Total at Risk counts each transaction and each order once, whatever combination of the six
checks fires. The exhaustive test enumerates small ledgers against one or two Stripe payments
and records which pairs of finding kinds can land on the same transaction or order."""

from __future__ import annotations

import itertools
from collections import defaultdict
from datetime import UTC, datetime

from reconciler.domain.reconcile import (
    Finding,
    FindingKind,
    LedgerOrder,
    StripePayment,
    dedupe_at_risk,
    reconcile,
    transaction_key,
)
from reconciler.reporting import render_html
from reconciler.services.reconciliation import ReconciliationReport

K = FindingKind
NOW = 1_764_000_000
W0, W1 = NOW - 86_400, NOW
AMOUNT = 1000


def build(payments: list[StripePayment], orders: list[LedgerOrder]) -> ReconciliationReport:
    return ReconciliationReport.build(
        generated_at=datetime.fromtimestamp(W1, UTC),
        livemode=True,
        window_start=datetime.fromtimestamp(W0, UTC),
        window_end=datetime.fromtimestamp(W1, UTC),
        stripe_payments=payments,
        ledger_orders_checked=len(orders),
        findings=reconcile(payments, orders, livemode=True, window_start=W0, window_end=W1),
    )


def stripe(session: str, intent: str | None, state: str) -> StripePayment:
    refunded = AMOUNT if state == "refunded" else 0
    return StripePayment(
        session, intent, True, NOW - 60, AMOUNT, refunded, state != "unpaid", "usd"
    )


def order(
    oid: str, session: str | None, intent: str | None, amount: int, flags: str
) -> LedgerOrder:
    claims_paid, queued = {
        "paid+queued": (True, True),
        "paid": (True, False),
        "queued": (False, True),
    }[flags]
    return LedgerOrder(oid, session, intent, True, amount, claims_paid, queued, "usd", NOW - 50)


def _keys(finding: Finding, session_by_intent: dict[str, str]) -> set[str]:
    return {transaction_key(finding, session_by_intent)} | {f"order:{o}" for o in finding.order_ids}


def _scenarios():
    states = ("unpaid", "paid", "refunded")
    first = [stripe("cs_1", pi, s) for s in states for pi in ("pi_1", None)]
    second = [None, *(stripe("cs_2", "pi_2", s) for s in states)]
    order_shapes = list(
        itertools.product(
            ("cs_1", "cs_2", "cs_ghost", None),
            (None, "pi_1", "pi_2"),
            (AMOUNT, AMOUNT - 100),
            ("paid+queued", "paid", "queued"),
        )
    )
    for p1, p2 in itertools.product(first, second):
        payments = [p1] if p2 is None else [p1, p2]
        for a, b in itertools.combinations_with_replacement(order_shapes, 2):
            yield payments, [order("o1", *a), order("o2", *b)]


def test_no_transaction_or_order_is_counted_twice_in_total_at_risk() -> None:
    pairs: set[tuple[str, str]] = set()
    checked = 0
    for payments, orders in _scenarios():
        report = build(payments, orders)
        session_by_intent = {
            p.payment_intent_id: p.checkout_session_id for p in payments if p.payment_intent_id
        }
        findings = report.findings
        keys = [_keys(f, session_by_intent) for f in findings]

        for (i, a), (j, b) in itertools.combinations(enumerate(findings), 2):
            if keys[i] & keys[j]:
                pairs.add(tuple(sorted((a.kind.value, b.kind.value))))
                assert not (a.amount_at_risk and b.amount_at_risk), (payments, orders, a, b)

        carriers = [f for f in findings if f.amount_at_risk]
        for finding in findings:
            if finding.at_risk_counted_in is not None:
                assert finding.amount_at_risk == 0
                assert any(
                    c.kind is finding.at_risk_counted_in
                    and c.severity.rank <= finding.severity.rank
                    for c in carriers
                ), (payments, orders, finding)

        total = report.at_risk_total().get("usd", 0)
        assert total == sum(f.amount_at_risk for f in findings)
        # Never more than every order's value plus every payment's value: nothing counted twice.
        assert total <= sum(o.amount_total or 0 for o in orders) + sum(
            p.amount_total or 0 for p in payments
        )

        by_order: dict[str, set[FindingKind]] = defaultdict(set)
        for f in findings:
            for oid in f.order_ids:
                by_order[oid].add(f.kind)
        assert not any({K.UNPAID_IN_QUEUE, K.ORPHAN_ORDER} <= kinds for kinds in by_order.values())
        checked += 1

    assert checked > 10_000
    # Every pair of checks that can share a transaction or an order; each pair was found above
    # and counted once. MISSING_ORDER pairs with nothing (it fires only when no order matches),
    # and ORPHAN_ORDER shares only an unpaid session, never an order, with UNPAID_IN_QUEUE.
    # Pairs across two sessions need an order whose session and PaymentIntent point to
    # different Stripe payments.
    assert pairs == {
        ("amount_mismatch", "amount_mismatch"),
        ("amount_mismatch", "duplicate_order"),
        ("amount_mismatch", "refunded_in_queue"),
        ("amount_mismatch", "unpaid_in_queue"),
        ("duplicate_order", "duplicate_order"),
        ("duplicate_order", "refunded_in_queue"),
        ("duplicate_order", "unpaid_in_queue"),
        ("orphan_order", "orphan_order"),
        ("orphan_order", "unpaid_in_queue"),
        ("refunded_in_queue", "refunded_in_queue"),
        ("refunded_in_queue", "unpaid_in_queue"),
        ("unpaid_in_queue", "unpaid_in_queue"),
    }


def test_unpaid_order_in_queue_is_counted_once_not_also_as_orphan() -> None:
    # The live-sandbox case: $45 unpaid order queued as paid, next to a $114 refunded one.
    payments = [stripe("cs_u", None, "unpaid"), stripe("cs_r", "pi_r", "refunded")]
    orders = [
        order("o_u", "cs_u", None, 4500, "paid+queued"),
        order("o_r", "cs_r", "pi_r", AMOUNT, "paid+queued"),
    ]
    report = build(payments, orders)
    assert sorted(f.kind for f in report.findings) == [K.REFUNDED_IN_QUEUE, K.UNPAID_IN_QUEUE]
    assert report.at_risk_total() == {"usd": 4500 + AMOUNT}
    assert report.at_risk_by_severity()["low"] == {}


def test_refunded_payment_with_two_queued_orders_counts_one_order() -> None:
    payments = [stripe("cs_1", "pi_1", "refunded")]
    orders = [
        order("o1", "cs_1", "pi_1", AMOUNT, "paid+queued"),
        order("o2", "cs_1", None, AMOUNT - 100, "paid+queued"),
    ]
    report = build(payments, orders)
    findings = {(f.kind, f.order_ids): f for f in report.findings}
    carrier = findings[(K.REFUNDED_IN_QUEUE, ("o1",))]
    assert carrier.amount_at_risk == AMOUNT
    assert carrier.at_risk_counted_in is None
    for key in [
        (K.DUPLICATE_ORDER, ("o1", "o2")),
        (K.AMOUNT_MISMATCH, ("o2",)),
        (K.REFUNDED_IN_QUEUE, ("o2",)),
    ]:
        assert findings[key].amount_at_risk == 0
        assert findings[key].at_risk_counted_in is K.REFUNDED_IN_QUEUE
    assert report.at_risk_total() == {"usd": AMOUNT}
    assert report.at_risk_by_severity()["high"] == {}

    data = report.to_dict()
    assert {f["at_risk_counted_in"] for f in data["findings"]} == {None, "refunded_in_queue"}
    html = render_html(report)
    assert html.count("Counted once") == 3
    assert "Included in “Refunded order is still waiting to ship” for this payment" in html


def test_duplicate_and_mismatch_on_a_paid_payment_count_the_larger_high_amount() -> None:
    payments = [stripe("cs_1", "pi_1", "paid")]
    orders = [
        order("o1", "cs_1", "pi_1", AMOUNT, "paid+queued"),
        order("o2", "cs_1", None, AMOUNT - 100, "paid+queued"),
    ]
    report = build(payments, orders)
    assert [(f.kind, f.amount_at_risk) for f in report.findings] == [
        (K.DUPLICATE_ORDER, AMOUNT),
        (K.AMOUNT_MISMATCH, 0),
    ]
    assert report.at_risk_by_severity()["medium"] == {}


def test_findings_without_a_known_amount_do_not_take_the_count() -> None:
    refunded = Finding(K.REFUNDED_IN_QUEUE, "cs_1", "pi_1", ("o1",), "", amount_at_risk=0)
    mismatch = Finding(K.AMOUNT_MISMATCH, "cs_1", "pi_1", ("o1",), "", amount_at_risk=100)
    assert dedupe_at_risk([refunded, mismatch], []) == [refunded, mismatch]


def test_unrelated_findings_keep_their_amounts() -> None:
    a = Finding(K.MISSING_ORDER, "cs_a", "pi_a", (), "", amount_at_risk=100)
    b = Finding(K.MISSING_ORDER, "cs_b", "pi_b", (), "", amount_at_risk=200)
    assert dedupe_at_risk([a, b], []) == [a, b]
