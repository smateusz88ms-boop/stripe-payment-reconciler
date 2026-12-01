"""Maps rows of a client's orders table (e.g. a Lovable/Supabase app) to `LedgerOrder`.

The mapping is a small TOML file (see `examples/supabase-orders.toml`). Every key is optional:
anything left out keeps the built-in default, which fits a typical Supabase `public.orders`
table. A rule section (`[claims_paid]`, `[in_fulfillment_queue]`) replaces the default rule
as a whole.

Rules are deliberately not SQL. Each key in a rule section is a column name, each value is a
condition, and all conditions must hold:

    status = ["paid", "shipped"]     # column value is one of these (strings, integers, booleans)
    shipped_at = "is null"           # or "is not null"

Rules are evaluated in Python on the fetched rows; column and table names only ever reach SQL
as quoted identifiers (`psycopg.sql.Identifier`).
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Any

from reconciler.domain.currency import minor_unit_digits
from reconciler.domain.reconcile import LedgerOrder

# Postgres truncates identifiers longer than 63 bytes; a longer name can only be a mistake.
MAX_IDENTIFIER_BYTES = 63


class MappingError(ValueError):
    """The mapping file is invalid. The message names the offending TOML key."""


class LedgerDataError(ValueError):
    """A ledger row cannot be read as an order (e.g. an amount with a fraction of a cent)."""


class AmountUnit(StrEnum):
    CENTS = "cents"  # integer minor units, Stripe's own format (1295 = $12.95)
    MAJOR = "major"  # numeric/decimal in whole currency units (12.95 = $12.95)


class LivemodeSource(StrEnum):
    STRIPE_IDS = "stripe_ids"  # cs_live_... / cs_test_... prefix of the Checkout Session id
    COLUMN = "column"  # a boolean column
    CONSTANT = "constant"  # the whole table is one mode


class Operator(StrEnum):
    IN = "in"
    IS_NULL = "is null"
    IS_NOT_NULL = "is not null"


def _same(a: object, b: object) -> bool:
    # In Python True == 1; a boolean column must not match the integer 1 or the other way round.
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    return a == b


@dataclass(frozen=True, slots=True)
class Condition:
    column: str
    operator: Operator
    values: tuple[str | int | bool, ...] = ()

    def holds(self, value: object) -> bool:
        if self.operator is Operator.IS_NULL:
            return value is None
        if self.operator is Operator.IS_NOT_NULL:
            return value is not None
        return value is not None and any(_same(value, v) for v in self.values)


@dataclass(frozen=True, slots=True)
class Rule:
    conditions: tuple[Condition, ...]

    def matches(self, row: Mapping[str, Any]) -> bool:
        return all(c.holds(row[c.column]) for c in self.conditions)

    @property
    def columns(self) -> tuple[str, ...]:
        return tuple(c.column for c in self.conditions)


DEFAULT_CLAIMS_PAID = Rule(
    (Condition("status", Operator.IN, ("paid", "shipped", "delivered", "completed")),)
)
DEFAULT_IN_FULFILLMENT_QUEUE = Rule((Condition("status", Operator.IN, ("paid",)),))


@dataclass(frozen=True, slots=True)
class LedgerMapping:
    """Where each `LedgerOrder` field comes from. Defaults = a typical Supabase orders table.

    `None` for `checkout_session_id`, `payment_intent_id` or `currency` means the table has no
    such column (written as `""` in TOML).
    """

    schema: str = "public"
    table: str = "orders"
    order_id: str = "id"
    checkout_session_id: str | None = "stripe_session_id"
    payment_intent_id: str | None = "stripe_payment_intent_id"
    amount: str = "amount"
    amount_unit: AmountUnit = AmountUnit.CENTS
    currency: str | None = "currency"
    default_currency: str = "usd"
    created_at: str = "created_at"
    livemode_source: LivemodeSource = LivemodeSource.STRIPE_IDS
    livemode_column: str | None = None
    livemode_value: bool | None = None
    claims_paid: Rule = field(default=DEFAULT_CLAIMS_PAID)
    in_fulfillment_queue: Rule = field(default=DEFAULT_IN_FULFILLMENT_QUEUE)

    @property
    def columns(self) -> tuple[str, ...]:
        """Every column the audit reads, each once, in a stable order."""
        names = [
            self.order_id,
            self.checkout_session_id,
            self.payment_intent_id,
            self.amount,
            self.currency,
            self.created_at,
            self.livemode_column,
            *self.claims_paid.columns,
            *self.in_fulfillment_queue.columns,
        ]
        return tuple(dict.fromkeys(n for n in names if n is not None))


# --- parsing ------------------------------------------------------------------------------------

_SECTIONS: dict[str, frozenset[str]] = {
    "table": frozenset({"schema", "name"}),
    "columns": frozenset(
        {"order_id", "checkout_session_id", "payment_intent_id", "amount", "currency", "created_at"}
    ),
    "amount": frozenset({"unit"}),
    "currency": frozenset({"default"}),
    "livemode": frozenset({"source", "column", "value"}),
    "claims_paid": frozenset(),  # keys are column names
    "in_fulfillment_queue": frozenset(),
}
_OPTIONAL_COLUMNS = frozenset({"checkout_session_id", "payment_intent_id", "currency"})


def _identifier(value: object, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise MappingError(f"{where} must be a non-empty string")
    if "\x00" in value:
        raise MappingError(f"{where} must not contain a NUL character")
    if len(value.encode("utf-8")) > MAX_IDENTIFIER_BYTES:
        raise MappingError(f"{where} is longer than {MAX_IDENTIFIER_BYTES} bytes")
    return value


def _section(data: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = data.get(name, {})
    if not isinstance(value, Mapping):
        raise MappingError(f"[{name}] must be a table")
    allowed = _SECTIONS[name]
    if allowed:
        unknown = sorted(set(value) - allowed)
        if unknown:
            raise MappingError(
                f"[{name}] has unknown key(s) {', '.join(unknown)}; "
                f"allowed: {', '.join(sorted(allowed))}"
            )
    return value


def _rule(section: Mapping[str, Any], name: str) -> Rule:
    if not section:
        raise MappingError(f"[{name}] needs at least one condition")
    conditions: list[Condition] = []
    for column, raw in section.items():
        where = f"[{name}] {column}"
        _identifier(column, f"[{name}] column name")
        if isinstance(raw, str):
            op = " ".join(raw.lower().split())
            if op not in (Operator.IS_NULL, Operator.IS_NOT_NULL):
                raise MappingError(
                    f'{where} must be a list of values, "is null" or "is not null" (got {raw!r})'
                )
            conditions.append(Condition(column, Operator(op)))
            continue
        if not isinstance(raw, list) or not raw:
            raise MappingError(f'{where} must be a non-empty list, "is null" or "is not null"')
        for item in raw:
            if not isinstance(item, str | int | bool):
                raise MappingError(f"{where} values must be strings, integers or booleans")
        conditions.append(Condition(column, Operator.IN, tuple(raw)))
    return Rule(tuple(conditions))


def parse_mapping(data: Mapping[str, Any]) -> LedgerMapping:
    """Builds a mapping from parsed TOML. Unknown sections or keys are errors (typo guard)."""
    unknown = sorted(set(data) - set(_SECTIONS))
    if unknown:
        raise MappingError(f"Unknown section(s): {', '.join(unknown)}")
    base = LedgerMapping()
    values: dict[str, Any] = {}

    table = _section(data, "table")
    if "schema" in table:
        values["schema"] = _identifier(table["schema"], "[table] schema")
    if "name" in table:
        values["table"] = _identifier(table["name"], "[table] name")

    for key, raw in _section(data, "columns").items():
        if key in _OPTIONAL_COLUMNS and raw == "":
            values[key] = None
        else:
            values[key] = _identifier(raw, f"[columns] {key}")
    if values.get("checkout_session_id", base.checkout_session_id) is None and (
        values.get("payment_intent_id", base.payment_intent_id) is None
    ):
        raise MappingError(
            "[columns] needs checkout_session_id or payment_intent_id: without a Stripe id "
            "no order can be matched"
        )

    amount = _section(data, "amount")
    if "unit" in amount:
        try:
            values["amount_unit"] = AmountUnit(amount["unit"])
        except ValueError:
            raise MappingError('[amount] unit must be "cents" or "major"') from None

    currency = _section(data, "currency")
    if "default" in currency:
        code = currency["default"]
        if not isinstance(code, str) or len(code) != 3 or not code.isascii() or not code.isalpha():
            raise MappingError('[currency] default must be an ISO 4217 code such as "usd"')
        values["default_currency"] = code.lower()

    livemode = _section(data, "livemode")
    if livemode:
        try:
            source = LivemodeSource(livemode.get("source", LivemodeSource.STRIPE_IDS))
        except ValueError:
            raise MappingError(
                '[livemode] source must be "stripe_ids", "column" or "constant"'
            ) from None
        values["livemode_source"] = source
        companion = {LivemodeSource.COLUMN: {"column"}, LivemodeSource.CONSTANT: {"value"}}
        stray = sorted(({"column", "value"} & set(livemode)) - companion.get(source, set()))
        if stray:
            raise MappingError(f'[livemode] {stray[0]} does not apply to source = "{source}"')
        if source is LivemodeSource.COLUMN:
            values["livemode_column"] = _identifier(livemode.get("column"), "[livemode] column")
        elif source is LivemodeSource.CONSTANT:
            if not isinstance(livemode.get("value"), bool):
                raise MappingError("[livemode] value must be true or false")
            values["livemode_value"] = livemode["value"]

    for name in ("claims_paid", "in_fulfillment_queue"):
        if name in data:
            values[name] = _rule(_section(data, name), name)

    return replace(base, **values)


def load_mapping(path: str | Path | None) -> LedgerMapping:
    """Reads a mapping file; `None` gives the built-in Supabase default."""
    if path is None:
        return LedgerMapping()
    path = Path(path)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise MappingError(f"Cannot read mapping file {path}: {exc.strerror}") from None
    except tomllib.TOMLDecodeError as exc:
        raise MappingError(f"{path} is not valid TOML: {exc}") from None
    return parse_mapping(data)


# --- row conversion -----------------------------------------------------------------------------


def to_minor_units(value: object, unit: AmountUnit, currency: str | None) -> int | None:
    """Converts a ledger amount to Stripe's integer minor units using `Decimal` only.

    `major`: 12.95 USD -> 1295, 1500 JPY -> 1500, 1.234 KWD -> 1234. A value that does not land
    on a whole minor unit (12.955 USD) is an error, never silently rounded.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise LedgerDataError(f"amount {value!r} is a boolean, not a number")
    if isinstance(value, Decimal | int):
        number = Decimal(value)
    elif isinstance(value, float):
        number = Decimal(repr(value))  # shortest exact round-trip text, no float arithmetic
    elif isinstance(value, str):
        try:
            number = Decimal(value.strip())
        except InvalidOperation:
            raise LedgerDataError(f"amount {value!r} is not a number") from None
    else:
        raise LedgerDataError(f"amount of type {type(value).__name__} is not supported")
    if not number.is_finite():
        raise LedgerDataError(f"amount {value!r} is not a finite number")
    if unit is AmountUnit.MAJOR:
        number = number.scaleb(minor_unit_digits(currency))
    if number != number.to_integral_value():
        expected = "whole minor units" if unit is AmountUnit.CENTS else "a whole minor unit"
        raise LedgerDataError(
            f"amount {value!r} ({unit} {(currency or '').upper()}) is not {expected}"
        )
    return int(number)


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _unix(value: object, column: str) -> int:
    if not isinstance(value, datetime):
        raise LedgerDataError(
            f"column {column!r} must be timestamp or timestamptz (got {type(value).__name__})"
        )
    # `timestamp without time zone` is read as UTC (the session time zone is set to UTC).
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return int(aware.timestamp())


def _livemode(
    mapping: LedgerMapping, row: Mapping[str, Any], session_id: str | None
) -> bool | None:
    if mapping.livemode_source is LivemodeSource.CONSTANT:
        return mapping.livemode_value
    if mapping.livemode_source is LivemodeSource.COLUMN:
        value = row[mapping.livemode_column]  # type: ignore[index]
        if value is None or isinstance(value, bool):
            return value
        raise LedgerDataError(f"livemode column must be boolean (got {value!r})")
    if session_id is not None:
        if session_id.startswith("cs_live_"):
            return True
        if session_id.startswith("cs_test_"):
            return False
    return None  # PaymentIntent ids carry no mode prefix


def row_to_ledger_order(
    row: Mapping[str, Any], mapping: LedgerMapping, audited_livemode: bool
) -> LedgerOrder:
    """One ledger row -> `LedgerOrder`.

    An order whose mode cannot be determined is audited in the requested mode: if it is really
    from the other mode it shows up as a finding to look at, instead of being silently skipped.
    """
    order_id = _text(row[mapping.order_id])
    if order_id is None:
        raise LedgerDataError(f"an order has an empty {mapping.order_id!r} column")
    session_id = _text(row[mapping.checkout_session_id]) if mapping.checkout_session_id else None
    intent_id = _text(row[mapping.payment_intent_id]) if mapping.payment_intent_id else None
    currency = (_text(row[mapping.currency]) if mapping.currency else None) or (
        mapping.default_currency
    )
    currency = currency.lower()
    try:
        amount = to_minor_units(row[mapping.amount], mapping.amount_unit, currency)
        livemode = _livemode(mapping, row, session_id)
        created = _unix(row[mapping.created_at], mapping.created_at)
    except LedgerDataError as exc:
        raise LedgerDataError(f"order {order_id!r}: {exc}") from None
    return LedgerOrder(
        order_id=order_id,
        checkout_session_id=session_id,
        payment_intent_id=intent_id,
        livemode=audited_livemode if livemode is None else livemode,
        amount_total=amount,
        claims_paid=mapping.claims_paid.matches(row),
        in_fulfillment_queue=mapping.in_fulfillment_queue.matches(row),
        currency=currency,
        created=created,
    )
