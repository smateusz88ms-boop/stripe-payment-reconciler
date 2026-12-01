"""Column mapping for foreign ledgers: TOML parsing, the rule mini-DSL, Decimal amounts."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from reconciler.ledger_mapping import (
    AmountUnit,
    Condition,
    LedgerDataError,
    LedgerMapping,
    LivemodeSource,
    MappingError,
    Operator,
    Rule,
    load_mapping,
    parse_mapping,
    row_to_ledger_order,
    to_minor_units,
)

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "supabase-orders.toml"
CREATED = datetime(2026, 11, 3, 14, 5, tzinfo=UTC)


def row(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "8f1c0a52-0000-4000-8000-000000000001",
        "stripe_session_id": "cs_live_a1",
        "stripe_payment_intent_id": "pi_a1",
        "amount": 1295,
        "currency": "usd",
        "created_at": CREATED,
        "status": "paid",
    }
    base.update(overrides)
    return base


# --- mapping file ---------------------------------------------------------------------------


def test_example_mapping_spells_out_the_builtin_default() -> None:
    assert load_mapping(EXAMPLE) == LedgerMapping()
    assert load_mapping(None) == LedgerMapping()


def test_partial_mapping_keeps_defaults_and_rule_sections_replace_whole_rules() -> None:
    mapping = parse_mapping(
        {
            "table": {"schema": "shop", "name": "purchases"},
            "columns": {"amount": "total", "payment_intent_id": ""},
            "amount": {"unit": "major"},
            "in_fulfillment_queue": {"payment_status": ["paid"], "shipped_at": "is null"},
        }
    )
    assert (mapping.schema, mapping.table) == ("shop", "purchases")
    assert (mapping.amount, mapping.amount_unit) == ("total", AmountUnit.MAJOR)
    assert mapping.payment_intent_id is None
    assert mapping.checkout_session_id == "stripe_session_id"  # default kept
    assert mapping.claims_paid == LedgerMapping().claims_paid
    assert mapping.in_fulfillment_queue == Rule(
        (
            Condition("payment_status", Operator.IN, ("paid",)),
            Condition("shipped_at", Operator.IS_NULL),
        )
    )
    assert mapping.columns == (
        "id",
        "stripe_session_id",
        "total",
        "currency",
        "created_at",
        "status",
        "payment_status",
        "shipped_at",
    )


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"colums": {}}, "Unknown section(s): colums"),
        ({"columns": {"amout": "x"}}, "[columns] has unknown key(s) amout"),
        ({"columns": "id"}, "[columns] must be a table"),
        ({"columns": {"amount": ""}}, "[columns] amount must be a non-empty string"),
        ({"columns": {"amount": 5}}, "[columns] amount must be a non-empty string"),
        ({"columns": {"amount": "a\x00b"}}, "must not contain a NUL"),
        ({"table": {"name": "x" * 64}}, "longer than 63 bytes"),
        (
            {"columns": {"checkout_session_id": "", "payment_intent_id": ""}},
            "needs checkout_session_id or payment_intent_id",
        ),
        ({"amount": {"unit": "dollars"}}, '[amount] unit must be "cents" or "major"'),
        ({"currency": {"default": "dollar"}}, "[currency] default must be an ISO 4217 code"),
        ({"livemode": {"source": "guess"}}, "[livemode] source must be"),
        ({"livemode": {"source": "column"}}, "[livemode] column must be a non-empty string"),
        ({"livemode": {"source": "constant", "value": "yes"}}, "value must be true or false"),
        ({"livemode": {"source": "stripe_ids", "value": True}}, "value does not apply"),
        ({"livemode": {"source": "constant", "value": True, "column": "x"}}, "column does not"),
        ({"claims_paid": {}}, "[claims_paid] needs at least one condition"),
        ({"claims_paid": {"status": []}}, "must be a non-empty list"),
        ({"claims_paid": {"status": "paid"}}, 'must be a list of values, "is null"'),
        ({"claims_paid": {"total": [9.99]}}, "values must be strings, integers or booleans"),
        ({"claims_paid": {"status": [["paid"]]}}, "values must be strings, integers or booleans"),
        ({"claims_paid": {"status": {"in": ["paid"]}}}, "must be a non-empty list"),
    ],
)
def test_invalid_mapping_is_rejected_with_a_pointer_to_the_key(
    data: dict[str, Any], message: str
) -> None:
    with pytest.raises(MappingError) as exc:
        parse_mapping(data)
    assert message in str(exc.value)


def test_livemode_sources() -> None:
    by_column = parse_mapping({"livemode": {"source": "column", "column": "is_live"}})
    assert (by_column.livemode_source, by_column.livemode_column) == (
        LivemodeSource.COLUMN,
        "is_live",
    )
    assert "is_live" in by_column.columns
    constant = parse_mapping({"livemode": {"source": "constant", "value": False}})
    assert constant.livemode_value is False


def test_null_operators_are_normalized() -> None:
    rule = parse_mapping({"claims_paid": {"paid_at": "  IS   NOT null "}}).claims_paid
    assert rule == Rule((Condition("paid_at", Operator.IS_NOT_NULL),))


def test_mapping_file_errors_name_the_file(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("[columns\namount = 1", encoding="utf-8")
    with pytest.raises(MappingError, match="bad.toml is not valid TOML"):
        load_mapping(bad)
    with pytest.raises(MappingError, match="Cannot read mapping file"):
        load_mapping(tmp_path / "missing.toml")


# --- amounts: Decimal only -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "unit", "currency", "expected"),
    [
        (1295, AmountUnit.CENTS, "usd", 1295),
        (Decimal("1295.00"), AmountUnit.CENTS, "usd", 1295),
        (Decimal("12.95"), AmountUnit.MAJOR, "usd", 1295),
        (Decimal("99.99"), AmountUnit.MAJOR, "eur", 9999),
        (12, AmountUnit.MAJOR, "usd", 1200),
        ("12.95", AmountUnit.MAJOR, "usd", 1295),
        # float8 columns: 4.35 * 100 == 434.99999999999994 in float arithmetic
        (4.35, AmountUnit.MAJOR, "usd", 435),
        (19.99, AmountUnit.MAJOR, "usd", 1999),
        (0.07, AmountUnit.MAJOR, "usd", 7),
        (1500, AmountUnit.MAJOR, "jpy", 1500),
        (Decimal("1.234"), AmountUnit.MAJOR, "kwd", 1234),
        (Decimal("-5.00"), AmountUnit.MAJOR, "usd", -500),
        (None, AmountUnit.MAJOR, "usd", None),
    ],
)
def test_amounts_are_converted_to_minor_units_exactly(
    value: object, unit: AmountUnit, currency: str, expected: int | None
) -> None:
    result = to_minor_units(value, unit, currency)
    assert result == expected
    assert result is None or type(result) is int


def test_no_float_arithmetic_is_involved() -> None:
    assert int(4.35 * 100) == 434  # what a naive implementation would store
    assert to_minor_units(4.35, AmountUnit.MAJOR, "usd") == 435


@pytest.mark.parametrize(
    ("value", "unit", "currency", "message"),
    [
        (Decimal("12.955"), AmountUnit.MAJOR, "usd", "is not a whole minor unit"),
        (Decimal("1500.5"), AmountUnit.MAJOR, "jpy", "is not a whole minor unit"),
        (Decimal("12.5"), AmountUnit.CENTS, "usd", "is not whole minor units"),
        (True, AmountUnit.CENTS, "usd", "is a boolean"),
        ("12,95", AmountUnit.MAJOR, "usd", "is not a number"),
        (Decimal("NaN"), AmountUnit.MAJOR, "usd", "not a finite number"),
        (float("inf"), AmountUnit.MAJOR, "usd", "not a finite number"),
        ([12], AmountUnit.MAJOR, "usd", "type list is not supported"),
    ],
)
def test_amounts_that_cannot_be_exact_stop_the_audit(
    value: object, unit: AmountUnit, currency: str, message: str
) -> None:
    with pytest.raises(LedgerDataError, match=message):
        to_minor_units(value, unit, currency)


# --- rows -> LedgerOrder ---------------------------------------------------------------------


def test_default_mapping_reads_a_supabase_row() -> None:
    order = row_to_ledger_order(row(), LedgerMapping(), audited_livemode=False)
    assert order.order_id == "8f1c0a52-0000-4000-8000-000000000001"
    assert (order.checkout_session_id, order.payment_intent_id) == ("cs_live_a1", "pi_a1")
    assert order.livemode is True  # from the cs_live_ prefix, not from the audited mode
    assert (order.amount_total, order.currency) == (1295, "usd")
    assert order.created == int(CREATED.timestamp())
    assert (order.claims_paid, order.in_fulfillment_queue) == (True, True)


@pytest.mark.parametrize(
    ("status", "claims_paid", "queued"),
    [
        ("paid", True, True),
        ("shipped", True, False),
        ("pending", False, False),
        (None, False, False),
    ],
)
def test_default_rules(status: str | None, claims_paid: bool, queued: bool) -> None:
    order = row_to_ledger_order(row(status=status), LedgerMapping(), audited_livemode=True)
    assert (order.claims_paid, order.in_fulfillment_queue) == (claims_paid, queued)


def test_rules_combine_conditions_with_and() -> None:
    mapping = parse_mapping(
        {
            "claims_paid": {"payment_status": ["paid"]},
            "in_fulfillment_queue": {"payment_status": ["paid"], "shipped_at": "is null"},
        }
    )
    waiting = row(payment_status="paid", shipped_at=None)
    shipped = row(payment_status="paid", shipped_at=CREATED)
    assert row_to_ledger_order(waiting, mapping, True).in_fulfillment_queue is True
    assert row_to_ledger_order(shipped, mapping, True).in_fulfillment_queue is False


def test_boolean_and_integer_values_never_match_each_other() -> None:
    by_flag = parse_mapping({"claims_paid": {"is_paid": [True]}})
    by_code = parse_mapping({"claims_paid": {"state": [1]}})
    assert row_to_ledger_order(row(is_paid=True), by_flag, True).claims_paid is True
    assert row_to_ledger_order(row(is_paid=1), by_flag, True).claims_paid is False
    assert row_to_ledger_order(row(state=1), by_code, True).claims_paid is True
    assert row_to_ledger_order(row(state=True), by_code, True).claims_paid is False


@pytest.mark.parametrize(
    ("session_id", "audited", "expected"),
    [
        ("cs_live_x", False, True),
        ("cs_test_x", True, False),
        (None, True, True),  # unknown: audited in the requested mode, never skipped
        (None, False, False),
        ("cs_legacy", True, True),
    ],
)
def test_livemode_from_stripe_ids(session_id: str | None, audited: bool, expected: bool) -> None:
    order = row_to_ledger_order(row(stripe_session_id=session_id), LedgerMapping(), audited)
    assert order.livemode is expected


def test_livemode_from_column_and_constant() -> None:
    by_column = parse_mapping({"livemode": {"source": "column", "column": "is_live"}})
    assert row_to_ledger_order(row(is_live=False), by_column, True).livemode is False
    assert row_to_ledger_order(row(is_live=None), by_column, True).livemode is True
    with pytest.raises(LedgerDataError, match="livemode column must be boolean"):
        row_to_ledger_order(row(is_live="yes"), by_column, True)
    constant = parse_mapping({"livemode": {"source": "constant", "value": False}})
    assert row_to_ledger_order(row(stripe_session_id="cs_live_x"), constant, True).livemode is False


def test_blank_values_and_currency_fallback() -> None:
    mapping = parse_mapping({"currency": {"default": "EUR"}})
    order = row_to_ledger_order(
        row(stripe_payment_intent_id="  ", currency=None, amount=None), mapping, True
    )
    assert order.payment_intent_id is None
    assert (order.currency, order.amount_total) == ("eur", None)
    no_column = parse_mapping({"columns": {"currency": ""}, "amount": {"unit": "major"}})
    assert "currency" not in no_column.columns
    jpy = parse_mapping({"columns": {"currency": ""}, "currency": {"default": "jpy"}})
    assert row_to_ledger_order(row(amount=1500), jpy, True).currency == "jpy"
    upper = row_to_ledger_order(row(currency="USD", amount=Decimal("12.95")), no_column, True)
    assert (upper.currency, upper.amount_total) == ("usd", 1295)


def test_naive_timestamp_is_read_as_utc() -> None:
    naive = datetime(2026, 11, 3, 14, 5)
    order = row_to_ledger_order(row(created_at=naive), LedgerMapping(), True)
    assert order.created == int(CREATED.timestamp())


def test_row_errors_name_the_order() -> None:
    mapping = parse_mapping({"amount": {"unit": "major"}})
    with pytest.raises(LedgerDataError, match=r"order '8f1c0a52-.*': amount Decimal\('9.999'\)"):
        row_to_ledger_order(row(amount=Decimal("9.999")), mapping, True)
    with pytest.raises(LedgerDataError, match="must be timestamp or timestamptz"):
        row_to_ledger_order(row(created_at=1764000000), mapping, True)
    with pytest.raises(LedgerDataError, match="empty 'id' column"):
        row_to_ledger_order(row(id=None), mapping, True)
