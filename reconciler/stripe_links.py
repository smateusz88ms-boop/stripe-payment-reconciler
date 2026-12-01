"""Deep links into the Stripe Dashboard. Test-mode objects live under the `/test` prefix."""

from __future__ import annotations

from urllib.parse import quote, urlencode

from reconciler.domain.reconcile import Finding

DASHBOARD_URL = "https://dashboard.stripe.com"


def dashboard_base(livemode: bool) -> str:
    return DASHBOARD_URL if livemode else f"{DASHBOARD_URL}/test"


def payment_url(payment_intent_id: str, livemode: bool) -> str:
    return f"{dashboard_base(livemode)}/payments/{quote(payment_intent_id, safe='')}"


def search_url(query: str, livemode: bool) -> str:
    # Used only when there is no PaymentIntent (e.g. a session that was never paid). The query
    # survives the Dashboard's login redirect; checked on a sandbox, not in a signed-in browser.
    return f"{dashboard_base(livemode)}/search?{urlencode({'query': query})}"


def finding_url(finding: Finding, livemode: bool) -> str | None:
    if finding.payment_intent_id:
        return payment_url(finding.payment_intent_id, livemode)
    if finding.checkout_session_id:
        return search_url(finding.checkout_session_id, livemode)
    return None
