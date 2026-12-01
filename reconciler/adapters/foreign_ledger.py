"""Read-only access to a client's Postgres/Supabase orders table for `reconciler audit`.

Safety layers, each enough on its own to stop a write:
1. the session default `default_transaction_read_only = on`, set right after connecting;
2. every query runs inside `BEGIN READ ONLY` (`conn.read_only = True`).
On top: `statement_timeout` and a hard row limit, one parameterized SELECT whose table and
column names are quoted identifiers, and connection errors with the password masked.

The settings are applied with SQL after connecting, not as libpq startup `options`, because
connection poolers (e.g. PgBouncer) may reject startup options. The timeout and time zone are
also set with `SET LOCAL` inside the transaction, so they hold on a transaction pooler too.
Recommended anyway: a dedicated role with `SELECT` on the orders table only.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from reconciler.domain.reconcile import LedgerOrder
from reconciler.ledger_mapping import LedgerMapping, row_to_ledger_order

MAX_ROWS = 100_000
STATEMENT_TIMEOUT_MS = 30_000
CONNECT_TIMEOUT_SECONDS = 10
APPLICATION_NAME = "stripe-reconciler-audit"
MASK = "***"

_URL_PASSWORD = re.compile(r"(\b[a-z][a-z0-9+.-]*://[^:/?#@\s]*:)[^@\s]*@", re.IGNORECASE)
_KV_PASSWORD = re.compile(r"(\bpassword\s*=\s*)('(?:[^'\\]|\\.)*'|[^\s&]+)", re.IGNORECASE)


class LedgerAccessError(RuntimeError):
    """The ledger could not be read. The message never contains the password."""


class LedgerTooLargeError(LedgerAccessError):
    pass


def mask_dsn(dsn: str) -> str:
    """`postgresql://auditor:s3cret@db.example.com:5432/postgres?sslmode=require`
    -> `postgresql://auditor:***@db.example.com:5432/postgres?sslmode=require`.
    Also masks `password=` in key=value strings and query parameters."""
    masked = _KV_PASSWORD.sub(rf"\g<1>{MASK}", dsn)
    if "://" in masked:
        parts = urlsplit(masked)
        if parts.password is not None:
            host = parts.netloc.rsplit("@", 1)[1]
            netloc = f"{parts.username or ''}:{MASK}@{host}"
            masked = urlunsplit(parts._replace(netloc=netloc))
    return masked


def _passwords(dsn: str) -> set[str]:
    found: set[str] = set()
    try:
        password = conninfo_to_dict(dsn).get("password")
    except psycopg.Error:
        password = None
    if password:
        found.add(str(password))
    if "://" in dsn:
        try:
            raw = urlsplit(dsn).password
        except ValueError:
            raw = None
        if raw:
            found.update({raw, unquote(raw)})
    return {p for p in found if p}


def redact(text: str, dsn: str) -> str:
    """Removes the DSN's password from any text (e.g. a driver error message)."""
    for secret in sorted(_passwords(dsn), key=len, reverse=True):
        text = text.replace(secret, MASK)
    text = text.replace(dsn, mask_dsn(dsn))
    text = _URL_PASSWORD.sub(rf"\g<1>{MASK}@", text)
    return _KV_PASSWORD.sub(rf"\g<1>{MASK}", text)


def build_query(mapping: LedgerMapping) -> sql.Composed:
    created = sql.Identifier(mapping.created_at)
    return sql.SQL(
        "SELECT {columns} FROM {table} "
        "WHERE {created} >= %(start)s AND {created} <= %(end)s "
        "ORDER BY {created}, {order_id} LIMIT %(limit)s"
    ).format(
        columns=sql.SQL(", ").join(sql.Identifier(c) for c in mapping.columns),
        table=sql.Identifier(mapping.schema, mapping.table),
        created=created,
        order_id=sql.Identifier(mapping.order_id),
    )


def _utc(timestamp: int) -> datetime:
    return datetime.fromtimestamp(timestamp, UTC)


class ForeignLedgerSource:
    """`LedgerSource` over a client's database. Selects orders by the mapped `created_at`."""

    def __init__(
        self,
        dsn: str,
        mapping: LedgerMapping,
        *,
        max_rows: int = MAX_ROWS,
        statement_timeout_ms: int = STATEMENT_TIMEOUT_MS,
        connect_timeout_seconds: int = CONNECT_TIMEOUT_SECONDS,
    ) -> None:
        if max_rows < 1 or statement_timeout_ms < 1 or connect_timeout_seconds < 1:
            raise ValueError("max_rows and timeouts must be positive")
        self._dsn = dsn
        self._mapping = mapping
        self._max_rows = max_rows
        self._timeout_ms = statement_timeout_ms
        self._connect_timeout = connect_timeout_seconds
        self._query = build_query(mapping)

    @property
    def masked_dsn(self) -> str:
        return mask_dsn(self._dsn)

    def _error(self, exc: Exception) -> LedgerAccessError:
        if isinstance(exc, psycopg.errors.QueryCanceled):
            return LedgerAccessError(
                f"The ledger query ran longer than {self._timeout_ms / 1000:g} s and was "
                "cancelled. Audit a shorter window or ask for an index on the created_at column."
            )
        message = " ".join(redact(str(exc), self._dsn).split())
        return LedgerAccessError(f"Cannot read the ledger: {message}")

    @contextmanager
    def connect(self) -> Iterator[psycopg.Connection[dict[str, Any]]]:
        """A connection that refuses writes. Use `with conn.transaction():` for every query."""
        try:
            # kwargs are merged into the DSN: its own parameters (sslmode=require...) are kept.
            conn = psycopg.connect(
                self._dsn,
                autocommit=True,
                row_factory=dict_row,
                prepare_threshold=None,  # no server-side prepared statements (poolers)
                connect_timeout=self._connect_timeout,
                fallback_application_name=APPLICATION_NAME,
            )
        except psycopg.Error as exc:
            raise self._error(exc) from None
        try:
            conn.execute("SET default_transaction_read_only = on")
            conn.read_only = True
            yield conn
        except psycopg.Error as exc:
            raise self._error(exc) from None
        finally:
            conn.close()

    def fetch_rows(self, created_from: int, created_to: int) -> list[dict[str, Any]]:
        params = {
            "start": _utc(created_from),
            "end": _utc(created_to),
            "limit": self._max_rows + 1,
        }
        with self.connect() as conn, conn.transaction():
            conn.execute(
                "SELECT set_config('statement_timeout', %s, true), "
                "set_config('TimeZone', 'UTC', true)",
                (str(self._timeout_ms),),
            )
            rows = conn.execute(self._query, params).fetchall()
        if len(rows) > self._max_rows:
            raise LedgerTooLargeError(
                f"The ledger has more than {self._max_rows:,} orders in this window. "
                "Audit a shorter window (for example one month at a time)."
            )
        return rows

    def check(self) -> None:
        """Fails fast on a wrong table, column or permission, before Stripe is read."""
        with self.connect() as conn, conn.transaction():
            conn.execute(
                "SELECT set_config('statement_timeout', %s, true)", (str(self._timeout_ms),)
            )
            conn.execute(self._query, {"start": _utc(0), "end": _utc(0), "limit": 0})

    def __call__(self, created_from: int, created_to: int, livemode: bool) -> list[LedgerOrder]:
        orders = [
            row_to_ledger_order(row, self._mapping, livemode)
            for row in self.fetch_rows(created_from, created_to)
        ]
        return [o for o in orders if o.livemode == livemode]
