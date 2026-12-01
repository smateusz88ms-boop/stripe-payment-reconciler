from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from reconciler.domain.reconcile import (
    FindingKind,
    LedgerOrder,
    StripePayment,
    reconcile,
)
from reconciler.services.reconciliation import ReconciliationService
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
) -> StripePayment:
    return StripePayment(session, intent, livemode, created, amount, refunded, paid)


def ledger(
    order_id: str = "o1",
    session: str | None = "cs_1",
    intent: str | None = "pi_1",
    *,
    amount: int | None = 1295,
    claims_paid: bool = True,
    queued: bool = True,
    livemode: bool = True,
) -> LedgerOrder:
    return LedgerOrder(order_id, session, intent, livemode, amount, claims_paid, queued)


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
    assert kinds(findings) == [FindingKind.UNPAID_IN_QUEUE, FindingKind.ORPHAN_ORDER]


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
        StripePayment(s["id"], s["payment_intent"], True, s["created"], 1295, 0, True)
        for s in (delivered, lost)
    ]
    service = ReconciliationService(
        store,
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
    assert report.to_dict()["findings"][0]["kind"] == "missing_order"


def test_service_rejects_naive_or_inverted_window(store: InMemoryTransactionFactory) -> None:
    service = ReconciliationService(store, lambda a, b: [])
    aware = datetime.fromtimestamp(f.NOW, UTC)
    with pytest.raises(ValueError):
        service.run(datetime(2025, 1, 1), aware, livemode=True)
    with pytest.raises(ValueError):
        service.run(aware, aware - timedelta(hours=1), livemode=True)
