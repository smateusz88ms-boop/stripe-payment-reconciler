from __future__ import annotations

from reconciler.domain.reconcile import Finding, FindingKind
from reconciler.stripe_links import dashboard_base, finding_url, payment_url, search_url


def finding(session: str | None, intent: str | None) -> Finding:
    return Finding(FindingKind.MISSING_ORDER, session, intent, (), "")


def test_live_and_test_mode_use_different_dashboard_paths() -> None:
    assert dashboard_base(True) == "https://dashboard.stripe.com"
    assert dashboard_base(False) == "https://dashboard.stripe.com/test"
    assert payment_url("pi_1", True) == "https://dashboard.stripe.com/payments/pi_1"
    assert payment_url("pi_1", False) == "https://dashboard.stripe.com/test/payments/pi_1"


def test_finding_links_to_payment_then_session_search_then_nothing() -> None:
    assert finding_url(finding("cs_1", "pi_1"), True).endswith("/payments/pi_1")
    assert finding_url(finding("cs_1", None), False) == (
        "https://dashboard.stripe.com/test/search?query=cs_1"
    )
    assert finding_url(finding(None, None), True) is None


def test_ids_from_a_foreign_ledger_cannot_break_out_of_the_path() -> None:
    assert payment_url("pi_1/../../settings?x=1", True) == (
        "https://dashboard.stripe.com/payments/pi_1%2F..%2F..%2Fsettings%3Fx%3D1"
    )
    assert search_url('cs_1"&next=evil', True) == (
        "https://dashboard.stripe.com/search?query=cs_1%22%26next%3Devil"
    )
