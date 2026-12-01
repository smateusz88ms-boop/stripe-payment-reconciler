from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

DEFAULT_STRIPE_API_VERSION = "2025-03-31.basil"
MAX_BUSINESS_NAME_LENGTH = 120


class ConfigError(Exception):
    pass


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

        business_name = " ".join(source.get("REPORT_BUSINESS_NAME", "").split()) or None
        if business_name is not None and len(business_name) > MAX_BUSINESS_NAME_LENGTH:
            raise ConfigError(
                f"REPORT_BUSINESS_NAME must be at most {MAX_BUSINESS_NAME_LENGTH} characters"
            )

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
