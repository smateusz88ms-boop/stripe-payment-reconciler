"""HTTP contract. Runs without a database (in-memory adapter); requires fastapi + httpx."""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from reconciler.api.main import MAX_WEBHOOK_BODY_BYTES, create_app  # noqa: E402
from reconciler.config import Settings  # noqa: E402
from reconciler.domain.reconcile import StripePayment  # noqa: E402
from reconciler.domain.signature import build_header  # noqa: E402
from tests import factories as f  # noqa: E402
from tests.fakes import InMemoryTransactionFactory  # noqa: E402

TOKEN = "admin-token-for-tests"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def settings(admin_token: str | None = TOKEN) -> Settings:
    return Settings(
        database_url="postgresql://unused",
        webhook_secrets=(f.SECRET,),
        webhook_tolerance_seconds=300,
        stripe_api_key=None,
        stripe_api_version="2025-03-31.basil",
        admin_api_token=admin_token,
        reconcile_livemode=True,
        report_business_name="Driftwood Supply Co.",
    )


def post_event(client: TestClient, payload: dict, secret: str = f.SECRET):
    body, header = f.signed(payload, secret=secret, timestamp=int(time.time()))
    return client.post(
        "/webhooks/stripe",
        content=body,
        headers={"Stripe-Signature": header, "Content-Type": "application/json"},
    )


@pytest.fixture
def store() -> InMemoryTransactionFactory:
    return InMemoryTransactionFactory()


@pytest.fixture
def client(store: InMemoryTransactionFactory) -> Iterator[TestClient]:
    payments = [
        StripePayment("cs_lost", "pi_lost", True, int(time.time()) - 60, 1295, 0, True, "usd")
    ]
    app = create_app(
        settings(),
        transaction_factory=store,
        payments_source=lambda a, b: [p for p in payments if a <= p.created <= b],
    )
    with TestClient(app) as test_client:
        yield test_client


def test_health(client: TestClient) -> None:
    assert client.get("/health").json() == {"status": "ok"}


def test_webhook_processed_then_duplicate(client: TestClient) -> None:
    payload = f.event("checkout.session.completed", f.checkout_session())
    first = post_event(client, payload)
    second = post_event(client, payload)
    assert (first.status_code, first.json()) == (200, {"status": "processed"})
    assert (second.status_code, second.json()) == (200, {"status": "duplicate"})


def test_webhook_bad_signature_is_400(
    client: TestClient, store: InMemoryTransactionFactory
) -> None:
    response = post_event(
        client, f.event("checkout.session.completed", f.checkout_session()), secret="whsec_x"
    )
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_signature"}
    assert store.events == {}


def test_webhook_signed_garbage_is_400(client: TestClient) -> None:
    body = b"not json"
    header = build_header(f.SECRET, int(time.time()), body)
    response = client.post("/webhooks/stripe", content=body, headers={"Stripe-Signature": header})
    assert response.status_code == 400
    assert response.json() == {"error": "malformed_event"}


def test_webhook_oversized_body_is_413(client: TestClient) -> None:
    response = client.post(
        "/webhooks/stripe",
        content=b"x" * (MAX_WEBHOOK_BODY_BYTES + 1),
        headers={"Stripe-Signature": "t=1,v1=0"},
    )
    assert response.status_code == 413


def test_consistency_error_is_500_and_retryable(
    client: TestClient, store: InMemoryTransactionFactory
) -> None:
    post_event(client, f.event("checkout.session.completed", f.checkout_session()))
    conflicting = f.event(
        "checkout.session.completed", f.checkout_session(payment_intent="pi_other")
    )
    response = post_event(client, conflicting)
    assert response.status_code == 500
    assert conflicting["id"] not in store.events


def test_admin_requires_valid_token(client: TestClient) -> None:
    assert client.get("/fulfillment-queue").status_code == 401
    assert (
        client.get("/fulfillment-queue", headers={"Authorization": "Bearer nope"}).status_code
        == 401
    )
    assert client.get("/fulfillment-queue", headers=AUTH).status_code == 200


def test_admin_disabled_without_token(store: InMemoryTransactionFactory) -> None:
    with TestClient(create_app(settings(admin_token=None), transaction_factory=store)) as c:
        assert c.get("/fulfillment-queue", headers=AUTH).status_code == 503


def test_fulfillment_flow(client: TestClient) -> None:
    post_event(client, f.event("checkout.session.completed", f.checkout_session()))
    queue = client.get("/fulfillment-queue", headers=AUTH).json()
    assert queue["count"] == 1
    order_id = queue["orders"][0]["id"]
    assert queue["orders"][0]["shipping"]["postal_code"] == "20500"

    shipped = client.post(f"/orders/{order_id}/fulfill", headers=AUTH)
    assert shipped.status_code == 200
    assert shipped.json()["status"] == "fulfilled"
    assert client.post(f"/orders/{order_id}/fulfill", headers=AUTH).status_code == 409
    assert client.post(f"/orders/{uuid.uuid4()}/fulfill", headers=AUTH).status_code == 404
    assert client.get("/fulfillment-queue", headers=AUTH).json()["count"] == 0


def test_test_mode_order_cannot_be_fulfilled(
    client: TestClient, store: InMemoryTransactionFactory
) -> None:
    post_event(client, f.event("checkout.session.completed", f.checkout_session(livemode=False)))
    order_id = next(iter(store.orders))
    response = client.post(f"/orders/{order_id}/fulfill", headers=AUTH)
    assert response.status_code == 409
    assert "test mode" in response.json()["detail"]


def test_reconciliation_json_and_html(client: TestClient) -> None:
    now = time.time()
    params = {
        "since": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - 86400)),
        "until": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now + 60)),
    }
    data = client.get("/reconciliation", params=params, headers=AUTH).json()
    assert data["counts"] == {"missing_order": 1}
    assert data["severity_counts"]["high"] == 1
    assert data["at_risk_total"] == {"usd": 1295}
    assert data["business_name"] == "Driftwood Supply Co."
    assert data["findings"][0]["dashboard_url"] == "https://dashboard.stripe.com/payments/pi_lost"
    html = client.get("/reconciliation", params={**params, "format": "html"}, headers=AUTH)
    assert html.status_code == 200
    assert html.headers["content-type"].startswith("text/html")
    assert "cs_lost" in html.text
    assert "<h1>Driftwood Supply Co.</h1>" in html.text
    assert "Customer paid, but no order was created" in html.text
    assert "$12.95" in html.text
    bad = client.get("/reconciliation", params={"since": "yesterday", "until": "now"}, headers=AUTH)
    assert bad.status_code == 422
