from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from importlib import resources

from jinja2 import Environment, select_autoescape

from reconciler.services.reconciliation import UNKNOWN_CURRENCY, ReconciliationReport
from reconciler.stripe_links import dashboard_base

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
CURRENCY_SYMBOLS = {"usd": "$", "eur": "€", "gbp": "£"}
# Shown as "$0.00" when nothing is at risk and the report therefore has no currency of its own.
EMPTY_TOTAL_CURRENCY = "usd"

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def format_money(amount: int | None, currency: str | None, *, signed: bool = False) -> str:
    """12345, "usd" -> "$123.45"; 500, "jpy" -> "500 JPY"; unknown currency -> bare number."""
    if amount is None:
        return "—"
    code = (currency or "").lower()
    decimals = (
        0 if code in ZERO_DECIMAL_CURRENCIES else 3 if code in THREE_DECIMAL_CURRENCIES else 2
    )
    number = f"{Decimal(abs(amount)).scaleb(-decimals):,.{decimals}f}"
    sign = "-" if amount < 0 else "+" if signed and amount > 0 else ""
    symbol = CURRENCY_SYMBOLS.get(code)
    if symbol:
        return f"{sign}{symbol}{number}"
    if code and code != UNKNOWN_CURRENCY:
        return f"{sign}{number} {code.upper()}"
    return f"{sign}{number}"


def format_totals(totals: Mapping[str, int]) -> list[str]:
    """One formatted amount per currency; never a cross-currency sum."""
    if not totals:
        return [format_money(0, EMPTY_TOTAL_CURRENCY)]
    return [format_money(amount, currency) for currency, amount in totals.items()]


def _parse(value: str | datetime) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return parsed.astimezone(UTC)


def _day(dt: datetime, *, year: bool = True) -> str:
    text = f"{_MONTHS[dt.month - 1]} {dt.day}"
    return f"{text}, {dt.year}" if year else text


def _clock(dt: datetime) -> str:
    hour = dt.hour % 12 or 12
    return f"{hour}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"


def format_day(value: str | datetime | None) -> str:
    return "—" if value is None else _day(_parse(value))


def format_timestamp(value: str | datetime) -> str:
    dt = _parse(value)
    return f"{_day(dt)} at {_clock(dt)} UTC"


def format_window(start: str | datetime, end: str | datetime) -> str:
    """Whole days read like a calendar: [Nov 1 00:00, Dec 1 00:00] -> "Nov 1 – Nov 30, 2026 (UTC)".
    Otherwise both bounds are shown with their times."""
    a, b = _parse(start), _parse(end)
    midnight = all((d.hour, d.minute, d.second, d.microsecond) == (0, 0, 0, 0) for d in (a, b))
    if not midnight:
        return f"{_day(a)}, {_clock(a)} – {_day(b)}, {_clock(b)} (UTC)"
    b = max(a, b - timedelta(days=1))
    if a == b:
        return f"{_day(a)} (UTC)"
    if a.year == b.year:
        return f"{_day(a, year=False)} – {_day(b)} (UTC)"
    return f"{_day(a)} – {_day(b)} (UTC)"


def format_share(part: int, total: int) -> str:
    if total <= 0 or part <= 0:
        return "0%"
    value = 100 * part / total
    if value < 0.1:
        return "<0.1%"
    if part < total and value > 99.9:
        return ">99.9%"
    return f"{value:.1f}%".replace(".0%", "%")


def format_percent(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:.1f}".removesuffix(".0")


_SMALL_NUMBERS = ("Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine")


def spell(count: int) -> str:
    """Sentence-initial count, US style: 2 -> "Two", 12 -> "12"."""
    return _SMALL_NUMBERS[count] if 0 <= count < len(_SMALL_NUMBERS) else str(count)


def plural(count: int, noun: str, plural_form: str | None = None) -> str:
    return f"{count} {noun if count == 1 else plural_form or noun + 's'}"


_env = Environment(autoescape=select_autoescape(default=True, default_for_string=True))
_env.filters.update(
    money=format_money,
    totals=format_totals,
    day=format_day,
    timestamp=format_timestamp,
    share=format_share,
    percent=format_percent,
    plural=plural,
    spell=spell,
)
_env.globals.update(window=format_window)


def render_json(report: ReconciliationReport) -> str:
    return json.dumps(report.to_dict(), indent=2, sort_keys=True)


def render_html(report: ReconciliationReport) -> str:
    template_source = (
        resources.files("reconciler").joinpath("templates/report.html").read_text(encoding="utf-8")
    )
    template = _env.from_string(template_source)
    return template.render(report=report.to_dict(), dashboard=dashboard_base(report.livemode))
