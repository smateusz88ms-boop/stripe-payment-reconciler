"""Read-only Stripe REST client for reconciliation.

Uses the standard library and an explicit `Stripe-Version` header, so the payload shape is pinned
by configuration rather than by whichever SDK release happens to be installed.
Use a restricted key with read access to Checkout Sessions, PaymentIntents and Charges only.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from reconciler.domain.reconcile import StripePayment

logger = logging.getLogger(__name__)

STRIPE_API_BASE = "https://api.stripe.com"
RETRYABLE_STATUS = frozenset({409, 429, 500, 502, 503, 504})


class StripeApiError(Exception):
    def __init__(self, status: int | None, message: str) -> None:
        super().__init__(f"Stripe API error ({status}): {message}")
        self.status = status


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    body: bytes


Transport = Callable[[str, Mapping[str, str], float], HttpResponse]


def urllib_transport(url: str, headers: Mapping[str, str], timeout: float) -> HttpResponse:
    if not url.startswith("https://"):
        raise ValueError("Only https URLs are allowed")
    request = urllib.request.Request(url, headers=dict(headers), method="GET")  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return HttpResponse(status=response.status, body=response.read())
    except urllib.error.HTTPError as exc:
        return HttpResponse(status=exc.code, body=exc.read())


class StripeReadClient:
    def __init__(
        self,
        api_key: str,
        api_version: str,
        transport: Transport = urllib_transport,
        timeout_seconds: float = 20.0,
        max_attempts: int = 4,
        sleep: Callable[[float], None] = time.sleep,
        base_url: str = STRIPE_API_BASE,
    ) -> None:
        if not api_key:
            raise ValueError("Stripe API key is required for reconciliation")
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if not base_url.startswith("https://"):
            raise ValueError("base_url must use https")
        self._api_key = api_key
        self._api_version = api_version
        self._transport = transport
        self._timeout = timeout_seconds
        self._max_attempts = max_attempts
        self._sleep = sleep
        self._base_url = base_url.rstrip("/")

    def _get(self, path: str, params: list[tuple[str, str]]) -> Mapping[str, Any]:
        url = f"{self._base_url}{path}?{urllib.parse.urlencode(params)}"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Stripe-Version": self._api_version,
            "Accept": "application/json",
        }
        last_error = StripeApiError(None, "no attempt made")
        for attempt in range(1, self._max_attempts + 1):
            try:
                response = self._transport(url, headers, self._timeout)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = StripeApiError(None, f"network error: {exc}")
            else:
                if 200 <= response.status < 300:
                    try:
                        decoded = json.loads(response.body)
                    except json.JSONDecodeError as exc:
                        raise StripeApiError(response.status, "invalid JSON body") from exc
                    if not isinstance(decoded, Mapping):
                        raise StripeApiError(response.status, "unexpected response shape")
                    return decoded
                message = response.body[:300].decode("utf-8", errors="replace")
                last_error = StripeApiError(response.status, message)
                if response.status not in RETRYABLE_STATUS:
                    raise last_error
            if attempt < self._max_attempts:
                delay = min(2 ** (attempt - 1), 8)
                logger.warning("Stripe request failed (%s), retry in %ss", last_error, delay)
                self._sleep(delay)
        raise last_error

    def iter_checkout_sessions(
        self, created_from: int, created_to: int, page_size: int = 100
    ) -> Iterator[Mapping[str, Any]]:
        starting_after: str | None = None
        while True:
            params = [
                ("limit", str(page_size)),
                ("created[gte]", str(created_from)),
                ("created[lte]", str(created_to)),
                ("expand[]", "data.payment_intent.latest_charge"),
            ]
            if starting_after is not None:
                params.append(("starting_after", starting_after))
            page = self._get("/v1/checkout/sessions", params)
            data = page.get("data")
            if not isinstance(data, list):
                raise StripeApiError(200, "list response without data")
            for item in data:
                if isinstance(item, Mapping):
                    yield item
            if not page.get("has_more") or not data:
                return
            last_id = data[-1].get("id") if isinstance(data[-1], Mapping) else None
            if not isinstance(last_id, str):
                raise StripeApiError(200, "cannot paginate: last item without id")
            starting_after = last_id

    def payments(self, created_from: int, created_to: int) -> Iterator[StripePayment]:
        for session in self.iter_checkout_sessions(created_from, created_to):
            payment = session_to_payment(session)
            if payment is not None:
                yield payment


def session_to_payment(session: Mapping[str, Any]) -> StripePayment | None:
    if session.get("mode") != "payment":
        return None
    session_id = session.get("id")
    created = session.get("created")
    livemode = session.get("livemode")
    if (
        not isinstance(session_id, str)
        or not isinstance(created, int)
        or not isinstance(livemode, bool)
    ):
        return None

    payment_intent = session.get("payment_intent")
    payment_intent_id: str | None = None
    amount_refunded = 0
    if isinstance(payment_intent, str):
        payment_intent_id = payment_intent
    elif isinstance(payment_intent, Mapping):
        pi_id = payment_intent.get("id")
        payment_intent_id = pi_id if isinstance(pi_id, str) else None
        charge = payment_intent.get("latest_charge")
        if isinstance(charge, Mapping):
            refunded = charge.get("amount_refunded")
            amount_refunded = refunded if isinstance(refunded, int) else 0

    amount_total = session.get("amount_total")
    currency = session.get("currency")
    return StripePayment(
        checkout_session_id=session_id,
        payment_intent_id=payment_intent_id,
        livemode=livemode,
        created=created,
        amount_total=amount_total if isinstance(amount_total, int) else None,
        amount_refunded=amount_refunded,
        paid=session.get("payment_status") in ("paid", "no_payment_required"),
        currency=currency.lower() if isinstance(currency, str) and currency else None,
    )
