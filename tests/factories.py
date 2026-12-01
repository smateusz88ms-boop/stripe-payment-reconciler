"""Builders for synthetic Stripe-shaped payloads, plus a loader for recorded ones.

The builders follow Stripe's API reference (including the `2025-03-31.basil` move of
`shipping_details` into `collected_information`). They are hand-built and cover the fields this
project reads, not every field Stripe sends. Real, anonymized payloads recorded from a Stripe
sandbox live in `tests/fixtures/recorded/` (see the README there) and are loaded with
`recorded()`.
"""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any, Literal

from reconciler.domain.signature import build_header

RECORDED_DIR = Path(__file__).parent / "fixtures" / "recorded"
SECRET = "whsec_test_primary"
NOW = 1_764_547_200  # 2025-12-01T00:00:00Z
_counter = itertools.count(1)

ShippingShape = Literal["basil", "legacy", "none"]

ADDRESS = {
    "line1": "1600 Pennsylvania Ave NW",
    "line2": None,
    "city": "Washington",
    "state": "DC",
    "postal_code": "20500",
    "country": "US",
}


def checkout_session(
    *,
    session_id: str = "cs_test_001",
    payment_intent: str | None = "pi_test_001",
    amount_total: int = 1295,
    payment_status: str = "paid",
    livemode: bool = True,
    created: int = NOW - 60,
    shipping: ShippingShape = "basil",
    email: str = "buyer@example.com",
    mode: str = "payment",
) -> dict[str, Any]:
    session: dict[str, Any] = {
        "id": session_id,
        "object": "checkout.session",
        "mode": mode,
        "livemode": livemode,
        "created": created,
        "currency": "usd",
        "amount_total": amount_total,
        "amount_subtotal": amount_total,
        "payment_status": payment_status,
        "status": "complete",
        "payment_intent": payment_intent,
        "customer_details": {"email": email, "name": "Jane Buyer", "address": None},
        "customer_email": None,
    }
    details = {"name": "Jane Buyer", "address": dict(ADDRESS)}
    if shipping == "basil":
        session["collected_information"] = {"shipping_details": details}
    elif shipping == "legacy":
        session["shipping_details"] = details
    return session


def charge(
    *,
    payment_intent: str | None = "pi_test_001",
    amount: int = 1295,
    amount_refunded: int = 1295,
    livemode: bool = True,
    charge_id: str = "ch_test_001",
) -> dict[str, Any]:
    return {
        "id": charge_id,
        "object": "charge",
        "livemode": livemode,
        "amount": amount,
        "amount_refunded": amount_refunded,
        "refunded": amount_refunded >= amount,
        "currency": "usd",
        "payment_intent": payment_intent,
    }


def dispute(
    *,
    payment_intent: str = "pi_test_001",
    status: str = "needs_response",
    livemode: bool = True,
) -> dict[str, Any]:
    return {
        "id": "du_test_001",
        "object": "dispute",
        "livemode": livemode,
        "amount": 1295,
        "charge": "ch_test_001",
        "payment_intent": payment_intent,
        "status": status,
    }


def event(
    event_type: str,
    obj: dict[str, Any],
    *,
    livemode: bool | None = None,
    created: int = NOW - 30,
    event_id: str | None = None,
    api_version: str = "2025-03-31.basil",
) -> dict[str, Any]:
    return {
        "id": event_id or f"evt_test_{next(_counter):06d}",
        "object": "event",
        "api_version": api_version,
        "created": created,
        "livemode": obj.get("livemode", True) if livemode is None else livemode,
        "type": event_type,
        "data": {"object": obj},
        "pending_webhooks": 1,
        "request": {"id": None, "idempotency_key": None},
    }


def signed(
    payload: dict[str, Any], *, secret: str = SECRET, timestamp: int = NOW
) -> tuple[bytes, str]:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return body, build_header(secret, timestamp, body)


def recorded(path: str) -> Any:
    """A recorded payload, e.g. `recorded("2026-11-18.endive/dispute_before_session.json")`."""
    return json.loads((RECORDED_DIR / path).read_text(encoding="utf-8"))
