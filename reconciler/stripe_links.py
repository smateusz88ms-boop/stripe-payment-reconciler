"""Deep links into the Stripe Dashboard. Test-mode objects live under the `/test` prefix."""

from __future__ import annotations

from urllib.parse import quote

from reconciler.domain.reconcile import Finding

DASHBOARD_URL = "https://dashboard.stripe.com"


def dashboard_base(livemode: bool) -> str:
    return DASHBOARD_URL if livemode else f"{DASHBOARD_URL}/test"


def payment_url(payment_intent_id: str, livemode: bool) -> str:
    return f"{dashboard_base(livemode)}/payments/{quote(payment_intent_id, safe='')}"


def finding_url(finding: Finding, livemode: bool) -> str | None:
    """Links only to a payment page. A finding with only a Checkout Session id gets no link:
    Dashboard search does not find `cs_` ids (signed-in sandbox check: "No search results
    found"), so the report shows the id as text instead of sending the reader to an empty page.
    On a sandbox, Stripe redirects `/test/...` to the active sandbox's `/acct_.../test/...`."""
    if finding.payment_intent_id:
        return payment_url(finding.payment_intent_id, livemode)
    return None
