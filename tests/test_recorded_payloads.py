"""Real Stripe payloads, recorded from a Stripe sandbox with the Stripe CLI and anonymized.

`2026-11-18.endive/*.json`: webhook events in the order `stripe listen` delivered them, in the
account's default API version (what an endpoint without a pinned version receives). They are
re-signed here with the test secret, so the signature check runs on every replay.
`2025-03-31.basil/checkout_sessions_page.json`: one `GET /v1/checkout/sessions` page with
`payment_intent.latest_charge` expanded, exactly as `StripeReadClient` requests it.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

import pytest

from reconciler.adapters.stripe_api import HttpResponse, StripeReadClient
from reconciler.domain.models import Order, OrderStatus, PaymentState
from reconciler.domain.state_machine import fulfillment_block_reason
from reconciler.services.webhooks import WebhookOutcome, WebhookService
from tests import factories as f
from tests.fakes import InMemoryTransactionFactory

ENDIVE = "2026-11-18.endive"
PROCESSED = WebhookOutcome.PROCESSED
IGNORED = WebhookOutcome.IGNORED
DUPLICATE = WebhookOutcome.DUPLICATE


def replay(service: WebhookService, events: list[dict[str, Any]]) -> list[WebhookOutcome]:
    outcomes = []
    for event in events:
        body, header = f.signed(event)
        outcomes.append(service.handle(body, header))
    return outcomes


def as_live(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The same payloads with `livemode: true`, to exercise the live-only fulfillment gate."""
    live = copy.deepcopy(events)
    for event in live:
        event["livemode"] = True
        event["data"]["object"]["livemode"] = True
    return live


def only_order(store: InMemoryTransactionFactory) -> Order:
    assert len(store.orders) == 1
    return next(iter(store.orders.values()))


def test_recorded_session_without_shipping(
    webhooks: WebhookService, store: InMemoryTransactionFactory
) -> None:
    events = f.recorded(f"{ENDIVE}/session_without_shipping.json")
    # No shipping collected: Stripe sends `collected_information: null`, not a missing key.
    assert events[1]["data"]["object"]["collected_information"] is None

    assert replay(webhooks, events) == [IGNORED, PROCESSED]
    order = only_order(store)
    assert order.status is OrderStatus.PAID
    assert order.payment_state is PaymentState.PAID
    assert order.livemode is False
    assert order.checkout_session_id == "cs_test_Rec00001"
    assert order.payment_intent_id == "pi_Rec00001"
    assert (order.amount_total, order.currency) == (3000, "usd")
    assert order.customer_email == "stripe@example.com"
    assert order.shipping is None
    assert fulfillment_block_reason(order) == "test mode payment"


def test_recorded_dispute_arrives_before_session(
    webhooks: WebhookService, store: InMemoryTransactionFactory
) -> None:
    events = f.recorded(f"{ENDIVE}/dispute_before_session.json")
    assert [e["type"] for e in events] == [
        "charge.succeeded",
        "charge.dispute.created",
        "checkout.session.completed",
        "charge.dispute.funds_withdrawn",
        "charge.updated",
    ]
    assert events[1]["data"]["object"]["id"].startswith("du_")  # not `dp_`

    assert replay(webhooks, events) == [IGNORED, PROCESSED, PROCESSED, IGNORED, IGNORED]
    order = only_order(store)
    assert order.status is OrderStatus.DISPUTED
    assert order.dispute_status == "needs_response"
    assert order.payment_state is PaymentState.PAID
    assert order.checkout_session_id == "cs_test_Rec00002"
    assert order.payment_intent_id == "pi_Rec00002"
    assert order.amount_total == 3000


def test_recorded_refunds_after_shipping_session(
    webhooks: WebhookService, store: InMemoryTransactionFactory
) -> None:
    session, partial, full, resent = f.recorded(f"{ENDIVE}/refunds_after_shipping_session.json")
    assert resent["id"] == session["id"]  # `stripe events resend` of the first delivery

    assert replay(webhooks, [session]) == [PROCESSED]
    order = only_order(store)
    assert order.status is OrderStatus.PAID
    assert order.shipping is not None and order.shipping.is_shippable
    assert (order.shipping.name, order.shipping.line1, order.shipping.city) == (
        "Jane Buyer",
        "1 Market St",
        "San Francisco",
    )
    assert (order.shipping.postal_code, order.shipping.country) == ("94105", "US")

    assert replay(webhooks, [partial]) == [PROCESSED]
    assert only_order(store).status is OrderStatus.PARTIALLY_REFUNDED
    assert only_order(store).amount_refunded == 1000

    assert replay(webhooks, [full, resent]) == [PROCESSED, DUPLICATE]
    order = only_order(store)
    assert order.status is OrderStatus.REFUNDED
    assert order.amount_refunded == 3000
    assert len(store.events) == 3


@pytest.mark.parametrize(
    ("scenario", "after_first_session", "final_reason"),
    [
        ("session_without_shipping", "missing or incomplete shipping address", None),
        ("dispute_before_session", "status is disputed", None),
        ("refunds_after_shipping_session", None, "status is refunded"),
    ],
)
def test_recorded_payloads_drive_the_live_fulfillment_gate(
    webhooks: WebhookService,
    store: InMemoryTransactionFactory,
    scenario: str,
    after_first_session: str | None,
    final_reason: str | None,
) -> None:
    events = as_live(f.recorded(f"{ENDIVE}/{scenario}.json"))
    first_session = next(
        i for i, e in enumerate(events) if e["type"] == "checkout.session.completed"
    )
    replay(webhooks, events[: first_session + 1])
    assert fulfillment_block_reason(only_order(store)) == after_first_session
    replay(webhooks, events[first_session + 1 :])
    assert fulfillment_block_reason(only_order(store)) == (final_reason or after_first_session)


def test_recorded_checkout_sessions_page_maps_to_payments() -> None:
    body = json.dumps(f.recorded("2025-03-31.basil/checkout_sessions_page.json")).encode()
    calls: list[str] = []

    def transport(url: str, headers: Any, timeout: float) -> HttpResponse:
        calls.append(url)
        assert headers["Stripe-Version"] == "2025-03-31.basil"
        return HttpResponse(200, body)

    client = StripeReadClient("rk_test_x", "2025-03-31.basil", transport=transport)
    payments = {p.checkout_session_id: p for p in client.payments(0, 2_000_000_000)}

    assert len(calls) == 1
    assert len(payments) == 6
    assert all(p.livemode is False and p.currency == "usd" for p in payments.values())
    refunded = payments["cs_test_Rec00003"]
    assert (refunded.payment_intent_id, refunded.paid) == ("pi_Rec00003", True)
    assert (refunded.amount_total, refunded.amount_refunded) == (3000, 3000)
    disputed = payments["cs_test_Rec00002"]
    assert (disputed.amount_total, disputed.amount_refunded, disputed.paid) == (3000, 0, True)
    # An open session: no PaymentIntent yet (created lazily since basil), not paid.
    open_session = payments["cs_test_Rec00004"]
    assert (open_session.payment_intent_id, open_session.paid) == (None, False)
    assert open_session.amount_total == 4500


def test_recorded_fixtures_are_anonymized() -> None:
    files = sorted(f.RECORDED_DIR.rglob("*.json"))
    assert len(files) == 4
    text = "\n".join(p.read_text(encoding="utf-8") for p in files)
    stripe_ids = re.findall(
        r"(?<![A-Za-z0-9])(?:evt|pi|pm|pmc|ch|txn|cs_test|cs_live|req|prod|price|re|du|acct)_"
        r"[A-Za-z0-9_]+",
        text,
    )
    assert stripe_ids
    leaked = {i for i in stripe_ids if not re.fullmatch(r"[a-z_]+_Rec\d{5}(_secret_redacted)?", i)}
    assert leaked == set()
    assert not re.search(r"_secret_(?!redacted)", text)
    assert not re.search(r"(sk|rk|pk)_(test|live)_|whsec_", text)
    receipts = re.findall(r"https://pay\.stripe\.com/[^\"]*", text)
    assert set(receipts) <= {"https://pay.stripe.com/receipts/payment/redacted"}
