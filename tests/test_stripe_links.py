from __future__ import annotations

from reconciler.domain.reconcile import Finding, FindingKind
from reconciler.stripe_links import dashboard_base, finding_url, payment_url


def finding(session: str | None, intent: str | None) -> Finding:
    return Finding(FindingKind.MISSING_ORDER, session, intent, (), "")


def test_live_and_test_mode_use_different_dashboard_paths() -> None:
    assert dashboard_base(True) == "https://dashboard.stripe.com"
    assert dashboard_base(False) == "https://dashboard.stripe.com/test"
    assert payment_url("pi_1", True) == "https://dashboard.stripe.com/payments/pi_1"
    assert payment_url("pi_1", False) == "https://dashboard.stripe.com/test/payments/pi_1"


def test_finding_links_to_payment_only() -> None:
    assert finding_url(finding("cs_1", "pi_1"), False) == (
        "https://dashboard.stripe.com/test/payments/pi_1"
    )
    # Dashboard search finds no Checkout Session ids (checked in a signed-in sandbox), so a
    # session-only finding gets no link rather than one that opens an empty results page.
    assert finding_url(finding("cs_1", None), False) is None
    assert finding_url(finding("cs_1", None), True) is None
    assert finding_url(finding(None, None), True) is None


def test_ids_from_a_foreign_ledger_cannot_break_out_of_the_path() -> None:
    assert payment_url("pi_1/../../settings?x=1", True) == (
        "https://dashboard.stripe.com/payments/pi_1%2F..%2F..%2Fsettings%3Fx%3D1"
    )
