from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from reconciler.config import ConfigError, Settings
from reconciler.domain.reconcile import Finding, FindingKind
from reconciler.reporting import render_html, render_json
from reconciler.services.reconciliation import ReconciliationReport

T0 = datetime(2025, 11, 1, tzinfo=UTC)
T1 = datetime(2025, 12, 1, tzinfo=UTC)


def report(*findings: Finding) -> ReconciliationReport:
    return ReconciliationReport(T1, True, T0, T1, 10, 9, tuple(findings))


def test_html_report_escapes_untrusted_values() -> None:
    hostile = Finding(
        FindingKind.MISSING_ORDER, "<script>alert(1)</script>", None, (), "Paid in Stripe"
    )
    html = render_html(report(hostile))
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html
    assert "1 issue(s) found" in html


def test_clean_report() -> None:
    html = render_html(report())
    assert "All payments match" in html
    data = json.loads(render_json(report()))
    assert data["ok"] is True
    assert data["findings"] == []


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


@pytest.mark.parametrize(
    "override",
    [
        {"DATABASE_URL": ""},
        {"STRIPE_WEBHOOK_SECRETS": ""},
        {"STRIPE_WEBHOOK_SECRETS": "sk_live_oops"},
        {"STRIPE_WEBHOOK_TOLERANCE_SECONDS": "0"},
        {"STRIPE_WEBHOOK_TOLERANCE_SECONDS": "abc"},
        {"RECONCILE_LIVEMODE": "maybe"},
    ],
)
def test_invalid_settings_rejected(override: dict[str, str]) -> None:
    with pytest.raises(ConfigError):
        Settings.from_env({**BASE_ENV, **override})
