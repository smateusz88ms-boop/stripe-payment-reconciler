from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from reconciler.domain.reconcile import (
    Finding,
    FindingKind,
    LedgerOrder,
    Severity,
    StripePayment,
    affected_transactions,
    reconcile,
)
from reconciler.services.reconciliation import (
    ReconciliationReport,
    ReconciliationService,
    TransactionLedgerSource,
)
from reconciler.services.webhooks import WebhookService
from tests import factories as f
from tests.fakes import InMemoryTransactionFactory

START = f.NOW - 7 * 86400
END = f.NOW


def payment(
    session: str = "cs_1",
    intent: str | None = "pi_1",
    *,
    created: int = f.NOW - 3600,
    amount: int = 1295,
    refunded: int = 0,
    paid: bool = True,
    livemode: bool = True,
    currency: str | None = "usd",
) -> StripePayment:
    return StripePayment(session, intent, livemode, created, amount, refunded, paid, currency)


def ledger(
    order_id: str = "o1",
    session: str | None = "cs_1",
    intent: str | None = "pi_1",
    *,
    amount: int | None = 1295,
    claims_paid: bool = True,
    queued: bool = True,
    livemode: bool = True,
    currency: str | None = "usd",
    created: int | None = f.NOW - 3500,
) -> LedgerOrder:
    return LedgerOrder(
        order_id, session, intent, livemode, amount, claims_paid, queued, currency, created
    )


def kinds(findings) -> list[FindingKind]:
    return [x.kind for x in findings]


def run(payments, orders, livemode: bool = True):
    return reconcile(payments, orders, livemode=livemode, window_start=START, window_end=END)


def test_clean_ledger_has_no_findings() -> None:
    assert run([payment()], [ledger()]) == []


def test_reconciler_detects_missing_order() -> None:
    findings = run([payment()], [])
    assert kinds(findings) == [FindingKind.MISSING_ORDER]
    assert findings[0].checkout_session_id == "cs_1"


def test_missing_order_outside_window_not_reported() -> None:
    # Fetched only as safety margin; its order belongs to a neighbouring window.
    assert run([payment(created=START - 10)], []) == []


def test_duplicate_orders_detected() -> None:
    findings = run([payment()], [ledger("o1"), ledger("o2", session=None)])
    assert kinds(findings) == [FindingKind.DUPLICATE_ORDER]
    assert findings[0].order_ids == ("o1", "o2")


def test_amount_mismatch_detected() -> None:
    assert kinds(run([payment(amount=1295)], [ledger(amount=995)])) == [FindingKind.AMOUNT_MISMATCH]


def test_refunded_payment_still_in_queue_detected() -> None:
    assert kinds(run([payment(refunded=1295)], [ledger(queued=True)])) == [
        FindingKind.REFUNDED_IN_QUEUE
    ]


def test_partially_refunded_payment_in_queue_is_fine() -> None:
    assert run([payment(refunded=300)], [ledger(queued=True)]) == []


def test_unpaid_session_in_queue_detected() -> None:
    findings = run([payment(paid=False)], [ledger(claims_paid=True, queued=True)])
    # Not also reported as ORPHAN_ORDER: the critical finding already covers this order.
    assert kinds(findings) == [FindingKind.UNPAID_IN_QUEUE]


def test_unpaid_session_not_queued_is_still_an_orphan() -> None:
    findings = run([payment(paid=False)], [ledger(claims_paid=True, queued=False)])
    assert kinds(findings) == [FindingKind.ORPHAN_ORDER]


def test_unpaid_in_queue_links_to_the_ledgers_payment_intent() -> None:
    (finding,) = run([payment(intent=None, paid=False)], [ledger(intent="pi_ledger")])
    assert finding.kind is FindingKind.UNPAID_IN_QUEUE
    assert finding.payment_intent_id == "pi_ledger"


def test_paid_findings_prefer_stripes_payment_intent_then_the_ledgers() -> None:
    findings = run(
        [payment(intent=None, amount=1000, refunded=1000)],
        [ledger(intent="pi_ledger", amount=900), ledger("o2", intent=None, amount=1000)],
    )
    assert {x.payment_intent_id for x in findings} == {"pi_ledger"}
    findings = run([payment(amount=1000)], [ledger(intent="pi_other", amount=900)])
    assert [x.payment_intent_id for x in findings] == ["pi_1"]


def test_orphan_takes_payment_intent_from_stripe_session_when_ledger_has_none() -> None:
    findings = run([payment(paid=False)], [ledger(intent=None, queued=False)])
    assert [(x.kind, x.payment_intent_id) for x in findings] == [(FindingKind.ORPHAN_ORDER, "pi_1")]
    findings = run([payment(intent=None, paid=False)], [ledger(intent=None, queued=False)])
    assert findings[0].payment_intent_id is None


def test_orphan_order_detected() -> None:
    assert kinds(run([], [ledger()])) == [FindingKind.ORPHAN_ORDER]


def test_other_mode_ignored() -> None:
    assert run([payment(livemode=False)], [ledger(livemode=False)], livemode=True) == []


def test_match_by_payment_intent_when_session_missing_in_ledger() -> None:
    assert run([payment()], [ledger(session=None)]) == []


# --- service level: webhook pipeline + reconciliation over the same store ----------------------


def test_lost_webhook_is_found_by_reconciliation(store: InMemoryTransactionFactory) -> None:
    webhooks = WebhookService(store, [f.SECRET], clock=lambda: float(f.NOW))
    delivered = f.checkout_session(session_id="cs_ok", payment_intent="pi_ok")
    lost = f.checkout_session(session_id="cs_lost", payment_intent="pi_lost")
    body, header = f.signed(f.event("checkout.session.completed", delivered))
    webhooks.handle(body, header)
    # `lost` was paid in Stripe but its webhook never arrived (endpoint down for 3 days).

    stripe_side = [
        StripePayment(s["id"], s["payment_intent"], True, s["created"], 1295, 0, True, "usd")
        for s in (delivered, lost)
    ]
    service = ReconciliationService(
        TransactionLedgerSource(store),
        lambda created_from, created_to: [
            p for p in stripe_side if created_from <= p.created <= created_to
        ],
        clock=lambda: datetime.fromtimestamp(f.NOW, UTC),
    )
    window_end = datetime.fromtimestamp(f.NOW, UTC)
    report = service.run(window_end - timedelta(days=1), window_end, livemode=True)

    assert not report.ok
    assert report.counts() == {"missing_order": 1}
    assert report.findings[0].checkout_session_id == "cs_lost"
    assert report.stripe_payments_checked == 2
    assert report.ledger_orders_checked == 1
    data = report.to_dict()
    assert data["findings"][0]["kind"] == "missing_order"
    assert data["findings"][0]["severity"] == "high"
    assert data["at_risk_total"] == {"usd": 1295}
    assert data["transactions_checked"] == 2
    assert data["health_percent"] == 50.0


def test_service_rejects_naive_or_inverted_window(store: InMemoryTransactionFactory) -> None:
    service = ReconciliationService(TransactionLedgerSource(store), lambda a, b: [])
    aware = datetime.fromtimestamp(f.NOW, UTC)
    with pytest.raises(ValueError):
        service.run(datetime(2025, 1, 1), aware, livemode=True)
    with pytest.raises(ValueError):
        service.run(aware, aware - timedelta(hours=1), livemode=True)


# --- severity, money at risk, dates ------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "severity"),
    [
        (FindingKind.REFUNDED_IN_QUEUE, Severity.CRITICAL),
        (FindingKind.UNPAID_IN_QUEUE, Severity.CRITICAL),
        (FindingKind.MISSING_ORDER, Severity.HIGH),
        (FindingKind.DUPLICATE_ORDER, Severity.HIGH),
        (FindingKind.AMOUNT_MISMATCH, Severity.MEDIUM),
        (FindingKind.ORPHAN_ORDER, Severity.LOW),
    ],
)
def test_every_kind_has_a_severity(kind: FindingKind, severity: Severity) -> None:
    assert kind.severity is severity
    assert Finding(kind, None, None, (), "").severity is severity


def test_severity_rank_follows_declaration_order() -> None:
    assert [s.rank for s in Severity] == [0, 1, 2, 3]
    assert Severity.CRITICAL.rank < Severity.LOW.rank


def test_refunded_in_queue_risks_full_order_value() -> None:
    (finding,) = run([payment(amount=24900, refunded=24900)], [ledger(amount=24900)])
    assert finding.amount_at_risk == 24900
    assert finding.amount_refunded == 24900
    assert (finding.stripe_amount, finding.ledger_amount) == (24900, 24900)
    assert finding.occurred_at == f.NOW - 3600


def test_unpaid_in_queue_risks_order_value_and_falls_back_to_stripe_amount() -> None:
    findings = run([payment(paid=False, amount=18450)], [ledger(amount=None, claims_paid=False)])
    assert kinds(findings) == [FindingKind.UNPAID_IN_QUEUE]
    assert findings[0].amount_at_risk == 18450


def test_missing_order_risks_amount_paid() -> None:
    (finding,) = run([payment(amount=12900)], [])
    assert finding.amount_at_risk == 12900
    assert finding.stripe_amount == 12900
    assert finding.ledger_amount is None


def test_duplicate_order_risks_one_payment_per_extra_order() -> None:
    orders = [
        ledger("o1", amount=31200),
        ledger("o2", session=None, amount=31200),
        ledger("o3", intent=None, amount=31200),
    ]
    (finding,) = run([payment(amount=31200)], orders)
    assert finding.order_ids == ("o1", "o2", "o3")
    assert finding.amount_at_risk == 2 * 31200


@pytest.mark.parametrize(("stripe_amount", "ledger_amount"), [(6400, 7400), (7400, 6400)])
def test_amount_mismatch_risks_absolute_difference(stripe_amount: int, ledger_amount: int) -> None:
    (finding,) = run([payment(amount=stripe_amount)], [ledger(amount=ledger_amount)])
    assert finding.amount_at_risk == 1000
    assert (finding.stripe_amount, finding.ledger_amount) == (stripe_amount, ledger_amount)


def test_orphan_order_uses_order_amount_currency_and_date() -> None:
    (finding,) = run([], [ledger(amount=4500, currency="EUR", created=f.NOW - 99)])
    assert finding.amount_at_risk == 4500
    assert finding.currency == "eur"
    assert finding.occurred_at == f.NOW - 99
    assert finding.stripe_amount is None


def test_unknown_amount_counts_as_zero_risk() -> None:
    (finding,) = run([payment(amount=None)], [])  # type: ignore[arg-type]
    assert finding.amount_at_risk == 0


def test_currency_prefers_stripe_and_falls_back_to_ledger() -> None:
    (from_stripe,) = run([payment(amount=100, currency="USD")], [ledger(currency="eur")])
    (from_ledger,) = run([payment(amount=100, currency=None)], [ledger(currency="CAD")])
    assert from_stripe.currency == "usd"
    assert from_ledger.currency == "cad"


def test_one_payment_with_two_findings_is_one_affected_transaction() -> None:
    payments = [payment(amount=1000, refunded=1000)]
    findings = run(payments, [ledger(amount=900)])
    assert kinds(findings) == [FindingKind.AMOUNT_MISMATCH, FindingKind.REFUNDED_IN_QUEUE]
    assert affected_transactions(findings, payments) == {"cs:cs_1": Severity.CRITICAL}


def test_order_without_stripe_ids_is_its_own_transaction() -> None:
    findings = run([], [ledger("o9", session=None, intent=None)])
    assert affected_transactions(findings, []) == {"order:o9": Severity.LOW}


def test_finding_matched_by_intent_maps_to_stripe_session() -> None:
    finding = Finding(FindingKind.ORPHAN_ORDER, None, "pi_1", ("o1",), "")
    assert affected_transactions([finding], [payment()]) == {"cs:cs_1": Severity.LOW}


# --- report model --------------------------------------------------------------------------------

W0 = datetime.fromtimestamp(START, UTC)
W1 = datetime.fromtimestamp(END, UTC)


def build(payments, orders, livemode: bool = True, **kwargs) -> ReconciliationReport:
    return ReconciliationReport.build(
        generated_at=datetime(2026, 12, 1, 9, 14, 5, tzinfo=UTC),
        livemode=livemode,
        window_start=W0,
        window_end=W1,
        stripe_payments=payments,
        ledger_orders_checked=len(orders),
        findings=run(payments, orders, livemode=livemode),
        **kwargs,
    )


def test_report_counts_orphan_outside_stripe_as_extra_transaction() -> None:
    payments = [payment(f"cs_{i}", f"pi_{i}") for i in range(4)]
    orders = [ledger(f"o{i}", f"cs_{i}", f"pi_{i}") for i in range(4)]
    orders.append(ledger("ghost", "cs_ghost", None, amount=4500))
    report = build(payments, orders)
    assert report.stripe_payments_checked == 4
    assert report.transactions_checked == 5
    assert report.reconciled_transactions == 4
    assert report.health_percent == 80.0
    assert report.affected_by_severity == {
        Severity.CRITICAL: 0,
        Severity.HIGH: 0,
        Severity.MEDIUM: 0,
        Severity.LOW: 1,
    }


def test_report_margin_payments_are_not_counted_as_checked() -> None:
    report = build(
        [payment(created=START - 10), payment("cs_2", "pi_2")], [ledger("o2", "cs_2", "pi_2")]
    )
    assert report.stripe_payments_checked == 1
    assert report.ok


def test_at_risk_is_summed_per_currency_never_across() -> None:
    payments = [
        payment("cs_a", "pi_a", amount=1000),
        payment("cs_b", "pi_b", amount=2000, currency="eur"),
        payment("cs_c", "pi_c", amount=500),
    ]
    report = build(payments, [])
    assert report.at_risk_total() == {"eur": 2000, "usd": 1500}
    assert report.at_risk_by_severity()["high"] == {"eur": 2000, "usd": 1500}
    assert report.at_risk_by_severity()["critical"] == {}
    assert report.severity_counts() == {"critical": 0, "high": 3, "medium": 0, "low": 0}


def test_unknown_currency_is_kept_separate() -> None:
    report = build([payment(amount=700, currency=None)], [])
    assert report.at_risk_total() == {"unknown": 700}


@pytest.mark.parametrize(
    ("reconciled", "total", "expected"),
    [(9999, 10000, 99.9), (1, 10000, 0.1), (0, 3, 0.0), (207, 215, 96.3), (5, 5, 100.0)],
)
def test_health_percent_never_rounds_across_the_edges(
    reconciled: int, total: int, expected: float
) -> None:
    affected = total - reconciled
    report = ReconciliationReport(
        W1,
        True,
        W0,
        W1,
        total,
        total,
        (),
        total,
        {Severity.CRITICAL: 0, Severity.HIGH: affected, Severity.MEDIUM: 0, Severity.LOW: 0},
    )
    assert report.health_percent == expected


def test_health_percent_is_none_without_transactions() -> None:
    assert build([], []).health_percent is None


def test_report_id_and_business_name() -> None:
    live = build([], [], business_name="Driftwood Supply Co.")
    assert live.report_id == "RCN-20261201-091405-LIVE"
    assert build([], [], livemode=False).report_id.endswith("-TEST")
    assert live.to_dict()["business_name"] == "Driftwood Supply Co."


def test_to_dict_orders_findings_by_severity_and_adds_links() -> None:
    payments = [
        payment("cs_m", "pi_m", amount=1000),
        payment("cs_r", "pi_r", amount=900, refunded=900),
    ]
    orders = [ledger("o_r", "cs_r", "pi_r", amount=900)]
    data = build(payments, orders).to_dict()
    assert [x["kind"] for x in data["findings"]] == ["refunded_in_queue", "missing_order"]
    assert data["findings"][0]["dashboard_url"] == "https://dashboard.stripe.com/payments/pi_r"
    assert (
        data["findings"][0]["occurred_at"] == datetime.fromtimestamp(f.NOW - 3600, UTC).isoformat()
    )
    assert data["checks"][0] == {"kind": "refunded_in_queue", "severity": "critical", "found": 1}
    assert [c["kind"] for c in data["checks"]] == [k.value for k in FindingKind]


def test_to_dict_links_respect_test_mode() -> None:
    data = build([payment(livemode=False)], [], livemode=False).to_dict()
    assert data["findings"][0]["dashboard_url"] == "https://dashboard.stripe.com/test/payments/pi_1"
