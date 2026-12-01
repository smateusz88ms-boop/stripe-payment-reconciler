from __future__ import annotations

import json
import urllib.parse
from collections.abc import Mapping
from typing import Any

import pytest

from reconciler.adapters.stripe_api import (
    HttpResponse,
    StripeApiError,
    StripeReadClient,
    session_to_payment,
)
from tests import factories as f


class FakeTransport:
    def __init__(self, responses: list[HttpResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, headers: Mapping[str, str], timeout: float) -> HttpResponse:
        self.calls.append((url, dict(headers)))
        return self._responses.pop(0)


def page(items: list[dict[str, Any]], has_more: bool) -> HttpResponse:
    body = {"object": "list", "data": items, "has_more": has_more}
    return HttpResponse(200, json.dumps(body).encode())


def session_with_charge(session_id: str, refunded: int) -> dict[str, Any]:
    s = f.checkout_session(session_id=session_id, payment_intent=None)
    s["payment_intent"] = {
        "id": f"pi_{session_id}",
        "object": "payment_intent",
        "latest_charge": {"id": f"ch_{session_id}", "amount_refunded": refunded},
    }
    return s


def client(transport: FakeTransport, sleeps: list[float] | None = None) -> StripeReadClient:
    record = sleeps if sleeps is not None else []
    return StripeReadClient(
        "rk_test_123", "2025-03-31.basil", transport=transport, sleep=record.append
    )


def test_paginates_and_maps_payments() -> None:
    transport = FakeTransport(
        [
            page([session_with_charge("cs_a", 0), session_with_charge("cs_b", 1295)], True),
            page([session_with_charge("cs_c", 0)], False),
        ]
    )
    payments = list(client(transport).payments(100, 200))

    assert [p.checkout_session_id for p in payments] == ["cs_a", "cs_b", "cs_c"]
    assert payments[1].fully_refunded
    assert payments[0].payment_intent_id == "pi_cs_a"

    first_query = urllib.parse.parse_qs(urllib.parse.urlsplit(transport.calls[0][0]).query)
    second_query = urllib.parse.parse_qs(urllib.parse.urlsplit(transport.calls[1][0]).query)
    assert first_query["created[gte]"] == ["100"]
    assert first_query["expand[]"] == ["data.payment_intent.latest_charge"]
    assert "starting_after" not in first_query
    assert second_query["starting_after"] == ["cs_b"]
    headers = transport.calls[0][1]
    assert headers["Stripe-Version"] == "2025-03-31.basil"
    assert headers["Authorization"] == "Bearer rk_test_123"


def test_retries_rate_limit_then_succeeds() -> None:
    sleeps: list[float] = []
    transport = FakeTransport(
        [HttpResponse(429, b"rate limited"), HttpResponse(503, b"x"), page([], False)]
    )
    assert list(client(transport, sleeps).payments(0, 1)) == []
    assert sleeps == [1, 2]


def test_auth_error_is_not_retried() -> None:
    transport = FakeTransport([HttpResponse(401, b'{"error":{"message":"Invalid API Key"}}')])
    with pytest.raises(StripeApiError) as info:
        list(client(transport).payments(0, 1))
    assert info.value.status == 401
    assert len(transport.calls) == 1


def test_gives_up_after_max_attempts() -> None:
    transport = FakeTransport([HttpResponse(500, b"boom")] * 4)
    with pytest.raises(StripeApiError):
        list(client(transport).payments(0, 1))
    assert len(transport.calls) == 4


def test_session_currency_is_mapped_lowercase() -> None:
    session = {**f.checkout_session(), "currency": "EUR"}
    mapped = session_to_payment(session)
    assert mapped is not None and mapped.currency == "eur"
    missing = session_to_payment({**f.checkout_session(), "currency": None})
    assert missing is not None and missing.currency is None


def test_non_payment_sessions_skipped() -> None:
    assert session_to_payment(f.checkout_session(mode="subscription")) is None


def test_unpaid_session_mapped_as_unpaid() -> None:
    mapped = session_to_payment(f.checkout_session(payment_status="unpaid"))
    assert mapped is not None and not mapped.paid


def test_api_key_required() -> None:
    with pytest.raises(ValueError):
        StripeReadClient("", "2025-03-31.basil")
