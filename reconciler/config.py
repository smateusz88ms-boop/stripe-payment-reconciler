from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

DEFAULT_STRIPE_API_VERSION = "2025-03-31.basil"
MAX_BUSINESS_NAME_LENGTH = 120


class ConfigError(Exception):
    pass


def _business_name(source: Mapping[str, str]) -> str | None:
    business_name = " ".join(source.get("REPORT_BUSINESS_NAME", "").split()) or None
    if business_name is not None and len(business_name) > MAX_BUSINESS_NAME_LENGTH:
        raise ConfigError(
            f"REPORT_BUSINESS_NAME must be at most {MAX_BUSINESS_NAME_LENGTH} characters"
        )
    return business_name


def stripe_key_mode(key: str) -> bool | None:
    """True for live keys, False for test keys, None if the prefix is not recognized."""
    if key.startswith(("sk_live_", "rk_live_")):
        return True
    if key.startswith(("sk_test_", "rk_test_")):
        return False
    return None


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str
    webhook_secrets: tuple[str, ...]
    webhook_tolerance_seconds: int
    stripe_api_key: str | None
    stripe_api_version: str
    admin_api_token: str | None
    reconcile_livemode: bool
    # Shown as the title of the HTML report, e.g. "Driftwood Supply Co.". Optional.
    report_business_name: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        source = os.environ if env is None else env

        database_url = source.get("DATABASE_URL", "").strip()
        if not database_url:
            raise ConfigError("DATABASE_URL is required")

        # Comma-separated to support Stripe's secret rolling (old + new valid for a while).
        secrets = tuple(
            s.strip() for s in source.get("STRIPE_WEBHOOK_SECRETS", "").split(",") if s.strip()
        )
        if not secrets:
            raise ConfigError("STRIPE_WEBHOOK_SECRETS is required")
        if any(not s.startswith("whsec_") for s in secrets):
            raise ConfigError("STRIPE_WEBHOOK_SECRETS entries must start with whsec_")

        try:
            tolerance = int(source.get("STRIPE_WEBHOOK_TOLERANCE_SECONDS", "300"))
        except ValueError as exc:
            raise ConfigError("STRIPE_WEBHOOK_TOLERANCE_SECONDS must be an integer") from exc
        if tolerance <= 0:
            raise ConfigError("STRIPE_WEBHOOK_TOLERANCE_SECONDS must be positive")

        livemode_raw = source.get("RECONCILE_LIVEMODE", "false").strip().lower()
        if livemode_raw not in ("true", "false"):
            raise ConfigError("RECONCILE_LIVEMODE must be true or false")

        business_name = _business_name(source)

        return cls(
            database_url=database_url,
            webhook_secrets=secrets,
            webhook_tolerance_seconds=tolerance,
            stripe_api_key=source.get("STRIPE_API_KEY", "").strip() or None,
            stripe_api_version=source.get("STRIPE_API_VERSION", "").strip()
            or DEFAULT_STRIPE_API_VERSION,
            admin_api_token=source.get("ADMIN_API_TOKEN", "").strip() or None,
            reconcile_livemode=livemode_raw == "true",
            report_business_name=business_name,
        )


@dataclass(frozen=True, slots=True)
class AuditSettings:
    """Configuration for `reconciler audit` (a client's database, not ours).

    Needs only a Stripe key: no DATABASE_URL and no webhook secrets. The ledger DSN comes from
    `--ledger-url` or `AUDIT_LEDGER_URL` (the flag wins); the variable keeps the password out of
    shell history.
    """

    stripe_api_key: str
    stripe_api_version: str
    ledger_url: str | None = None
    report_business_name: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> AuditSettings:
        source = os.environ if env is None else env
        key = source.get("STRIPE_API_KEY", "").strip()
        if not key:
            raise ConfigError(
                "STRIPE_API_KEY is required for audit (a restricted read-only key, rk_live_...)"
            )
        return cls(
            stripe_api_key=key,
            stripe_api_version=source.get("STRIPE_API_VERSION", "").strip()
            or DEFAULT_STRIPE_API_VERSION,
            ledger_url=source.get("AUDIT_LEDGER_URL", "").strip() or None,
            report_business_name=_business_name(source),
        )

    def key_warning(self) -> str | None:
        if self.stripe_api_key.startswith("sk_live_"):
            return (
                "STRIPE_API_KEY is a full secret key (sk_live_...). An audit only reads data: "
                "use a restricted key (rk_live_...) with read access to Checkout Sessions, "
                "PaymentIntents and Charges."
            )
        return None

    def check_mode(self, livemode: bool) -> None:
        """A test key cannot see live payments and the other way round; the report would be
        nothing but false findings."""
        key_mode = stripe_key_mode(self.stripe_api_key)
        if key_mode is not None and key_mode != livemode:
            key_kind = "a live" if key_mode else "a test"
            wanted = "live mode (--livemode)" if livemode else "test mode (no --livemode)"
            raise ConfigError(f"STRIPE_API_KEY is {key_kind} key, but the audit is in {wanted}")
