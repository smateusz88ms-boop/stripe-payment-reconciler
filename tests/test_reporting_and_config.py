from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from reconciler.config import ConfigError, Settings
from reconciler.domain.reconcile import Finding, FindingKind, LedgerOrder, StripePayment, reconcile
from reconciler.reporting import (
    format_money,
    format_share,
    format_window,
    render_html,
    render_json,
)
from reconciler.services.reconciliation import ReconciliationReport

T0 = datetime(2025, 11, 1, tzinfo=UTC)
T1 = datetime(2025, 12, 1, tzinfo=UTC)
GENERATED = datetime(2025, 12, 1, 9, 14, tzinfo=UTC)


def report(*findings: Finding, livemode: bool = True, **kwargs) -> ReconciliationReport:
    return ReconciliationReport.build(
        generated_at=GENERATED,
        livemode=livemode,
        window_start=T0,
        window_end=T1,
        stripe_payments=[],
        ledger_orders_checked=9,
        findings=findings,
        **kwargs,
    )


def day(n: int) -> int:
    return int(T0.timestamp()) + (n - 1) * 86400 + 15 * 3600


def scenario_sides(livemode: bool = True) -> tuple[list[StripePayment], list[LedgerOrder]]:
    """Stripe side and ledger side of `scenario()`; also used by the foreign-ledger audit test."""
    P, L = StripePayment, LedgerOrder  # noqa: N806
    m = livemode
    payments = [
        P("cs_ref", "pi_ref", m, day(24), 24900, 24900, True, "usd"),
        P("cs_unpaid", None, m, day(28), 18450, 0, False, "usd"),
        P("cs_miss", "pi_miss", m, day(9), 12900, 0, True, "usd"),
        P("cs_dup", "pi_dup", m, day(14), 31200, 0, True, "usd"),
        P("cs_mm", "pi_mm", m, day(6), 6400, 0, True, "usd"),
        *(P(f"cs_ok{i}", f"pi_ok{i}", m, day(2), 5000, 0, True, "usd") for i in range(5)),
    ]
    orders = [
        L("ord-ref", "cs_ref", "pi_ref", m, 24900, True, True, "usd", day(24)),
        L("ord-unpaid", "cs_unpaid", None, m, 18450, False, True, "usd", day(28)),
        L("ord-dup-1", "cs_dup", "pi_dup", m, 31200, True, True, "usd", day(14)),
        L("ord-dup-2", "cs_dup", None, m, 31200, True, True, "usd", day(14)),
        L("ord-mm", "cs_mm", "pi_mm", m, 7400, True, False, "usd", day(6)),
        L("ord-ghost", "cs_ghost", None, m, 4500, True, False, "usd", day(30)),
        *(
            L(f"ok{i}", f"cs_ok{i}", f"pi_ok{i}", m, 5000, True, False, "usd", day(2))
            for i in range(5)
        ),
    ]
    return payments, orders


def scenario(livemode: bool = True) -> ReconciliationReport:
    """One finding of every kind; mirrors the approved mockup (mockups/report.html)."""
    payments, orders = scenario_sides(livemode)
    start, end = int(T0.timestamp()), int(T1.timestamp())
    return ReconciliationReport.build(
        generated_at=GENERATED,
        livemode=livemode,
        window_start=T0,
        window_end=T1,
        stripe_payments=payments,
        ledger_orders_checked=len(orders),
        findings=reconcile(payments, orders, livemode=livemode, window_start=start, window_end=end),
        business_name="Driftwood Supply Co.",
    )


def test_html_report_escapes_untrusted_values() -> None:
    hostile = Finding(
        FindingKind.MISSING_ORDER,
        "<script>alert(1)</script>",
        'pi_"><img src=x onerror=alert(1)>',
        (),
        "Paid in Stripe",
        amount_at_risk=100,
        currency="usd",
    )
    html = render_html(report(hostile, business_name="<b>Evil & Co</b>"))
    assert "<script>alert(1)</script>" not in html
    assert "<img src=x" not in html
    assert "<b>Evil" not in html
    assert "&lt;script&gt;" in html
    assert "&lt;b&gt;Evil &amp; Co&lt;/b&gt;" in html
    assert "/payments/pi_%22%3E%3Cimg" in html  # id is percent-encoded inside the link
    assert "We found 1 issue putting $1.00 at risk." in html


def test_clean_report() -> None:
    html = render_html(report())
    assert "All reconciled" in html
    assert "No discrepancies found" in html
    assert "Test mode." not in html
    assert "$0.00" in html
    assert "Issues to fix" not in html
    data = json.loads(render_json(report()))
    assert data["ok"] is True
    assert data["findings"] == []
    assert data["at_risk_total"] == {}


def test_clean_test_mode_report_shows_banner_and_test_links() -> None:
    html = render_html(report(livemode=False))
    assert "Test mode." in html
    assert 'class="mode mode-test"' in html
    assert "https://dashboard.stripe.com/test/payments" in html
    assert "<title>Payment Audit (Test)" in html


def test_full_report_groups_findings_by_severity() -> None:
    rep = scenario()
    html = render_html(rep)
    positions = [html.index(f'id="{s}"') for s in ("critical", "high", "medium", "low")]
    assert positions == sorted(positions)
    assert "<h1>Driftwood Supply Co.</h1>" in html
    assert "Action needed" in html
    assert "Two are critical" in html
    assert "Nov 1 – Nov 30, 2025 (UTC)" in html
    # 10 Stripe payments (one unpaid) + 1 order Stripe has never seen = 11 transactions.
    assert rep.transactions_checked == 11
    assert ">45.5<small>%</small>" in html  # 5 of 11 reconciled (6 affected)
    assert "<strong>5 of 11</strong> transactions reconciled" in html
    # 249.00 + 184.50 + 129.00 + 312.00 + 10.00 + 45.00
    assert ">$929.50<" in html
    assert "Refunded order is still waiting to ship" in html
    assert "Your store recorded $10.00 more than Stripe actually charged." in html
    assert "your store has 2 orders for that payment" in html
    assert 'href="https://dashboard.stripe.com/payments/pi_ref"' in html
    # The unpaid checkout has no PaymentIntent anywhere: its id is shown as text, never linked.
    assert "cs_unpaid" in html
    assert "/search" not in html
    assert "Find checkout" not in html
    assert html.count("View payment in Stripe") == 4
    assert html.count("Recommended action") == len(rep.findings) == 6
    assert "/test/" not in html


def test_full_report_in_test_mode_links_to_test_dashboard() -> None:
    html = render_html(scenario(livemode=False))
    assert 'href="https://dashboard.stripe.com/test/payments/pi_ref"' in html
    assert 'href="https://dashboard.stripe.com/payments/' not in html
    assert "Test mode." in html


def test_multi_currency_amounts_are_never_added() -> None:
    usd = Finding(FindingKind.MISSING_ORDER, "cs_1", "pi_1", (), "", 1000, "usd")
    eur = Finding(FindingKind.MISSING_ORDER, "cs_2", "pi_2", (), "", 2500, "eur")
    html = render_html(report(usd, eur))
    assert "putting €25.00 and $10.00 at risk" in html
    assert "$35.00" not in html
    assert "never added across currencies" in html


@pytest.mark.parametrize(
    ("amount", "currency", "signed", "expected"),
    [
        (103610, "usd", False, "$1,036.10"),
        (0, "usd", False, "$0.00"),
        (-1760, "usd", False, "-$17.60"),
        (1000, "USD", True, "+$10.00"),
        (2500, "eur", False, "€25.00"),
        (500, "jpy", False, "500 JPY"),
        (12345, "kwd", False, "12.345 KWD"),
        (12345, "pln", False, "123.45 PLN"),
        (12345, "unknown", False, "123.45"),
        (12345, None, False, "123.45"),
        (None, "usd", False, "—"),
    ],
)
def test_format_money(
    amount: int | None, currency: str | None, signed: bool, expected: str
) -> None:
    assert format_money(amount, currency, signed=signed) == expected


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        (
            datetime(2026, 11, 1, tzinfo=UTC),
            datetime(2026, 12, 1, tzinfo=UTC),
            "Nov 1 – Nov 30, 2026 (UTC)",
        ),
        (
            datetime(2025, 12, 1, tzinfo=UTC),
            datetime(2026, 1, 1, tzinfo=UTC),
            "Dec 1 – Dec 31, 2025 (UTC)",
        ),
        (
            datetime(2025, 12, 15, tzinfo=UTC),
            datetime(2026, 1, 15, tzinfo=UTC),
            "Dec 15, 2025 – Jan 14, 2026 (UTC)",
        ),
        (datetime(2026, 11, 3, tzinfo=UTC), datetime(2026, 11, 4, tzinfo=UTC), "Nov 3, 2026 (UTC)"),
        (
            datetime(2026, 11, 30, 9, 0, tzinfo=UTC),
            datetime(2026, 12, 1, 21, 5, tzinfo=UTC),
            "Nov 30, 2026, 9:00 AM – Dec 1, 2026, 9:05 PM (UTC)",
        ),
    ],
)
def test_format_window(start: datetime, end: datetime, expected: str) -> None:
    assert format_window(start, end) == expected


@pytest.mark.parametrize(
    ("part", "total", "expected"),
    [
        (2, 215, "0.9%"),
        (207, 215, "96.3%"),
        (5, 5, "100%"),
        (1, 5000, "<0.1%"),
        (4999, 5000, ">99.9%"),
        (0, 10, "0%"),
        (0, 0, "0%"),
    ],
)
def test_format_share(part: int, total: int, expected: str) -> None:
    assert format_share(part, total) == expected


BASE_ENV = {
    "DATABASE_URL": "postgresql://localhost/reconciler",
    "STRIPE_WEBHOOK_SECRETS": "whsec_old, whsec_new",
}


def test_settings_parse_rolling_secrets_and_defaults() -> None:
    settings = Settings.from_env(BASE_ENV)
    assert settings.webhook_secrets == ("whsec_old", "whsec_new")
    assert settings.webhook_tolerance_seconds == 300
    assert settings.stripe_api_key is None
    assert settings.reconcile_livemode is False
    assert settings.report_business_name is None


def test_settings_business_name_is_trimmed_and_collapsed() -> None:
    settings = Settings.from_env({**BASE_ENV, "REPORT_BUSINESS_NAME": "  Driftwood   Supply Co. "})
    assert settings.report_business_name == "Driftwood Supply Co."


@pytest.mark.parametrize(
    "override",
    [
        {"DATABASE_URL": ""},
        {"STRIPE_WEBHOOK_SECRETS": ""},
        {"STRIPE_WEBHOOK_SECRETS": "sk_live_oops"},
        {"STRIPE_WEBHOOK_TOLERANCE_SECONDS": "0"},
        {"STRIPE_WEBHOOK_TOLERANCE_SECONDS": "abc"},
        {"RECONCILE_LIVEMODE": "maybe"},
        {"REPORT_BUSINESS_NAME": "x" * 121},
    ],
)
def test_invalid_settings_rejected(override: dict[str, str]) -> None:
    with pytest.raises(ConfigError):
        Settings.from_env({**BASE_ENV, **override})
