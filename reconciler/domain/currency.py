"""Minor units per currency. Stripe amounts are integers in the currency's smallest unit."""

from __future__ import annotations

# Stripe amounts are in the currency's smallest unit; these currencies have no or three decimals.
# https://docs.stripe.com/currencies#zero-decimal
ZERO_DECIMAL_CURRENCIES = frozenset(
    [
        "bif",
        "clp",
        "djf",
        "gnf",
        "jpy",
        "kmf",
        "krw",
        "mga",
        "pyg",
        "rwf",
        "ugx",
        "vnd",
        "vuv",
        "xaf",
        "xof",
        "xpf",
    ]
)
THREE_DECIMAL_CURRENCIES = frozenset(["bhd", "jod", "kwd", "omr", "tnd"])


def minor_unit_digits(currency: str | None) -> int:
    """Decimal places of the currency: 2 for USD (cents), 0 for JPY, 3 for KWD."""
    code = (currency or "").strip().lower()
    if code in ZERO_DECIMAL_CURRENCIES:
        return 0
    if code in THREE_DECIMAL_CURRENCIES:
        return 3
    return 2
