"""PostgreSQL adapter (psycopg 3 + psycopg_pool)."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from importlib import resources
from typing import Any
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from reconciler.domain.errors import ConsistencyError
from reconciler.domain.models import (
    Order,
    OrderStatus,
    PaymentState,
    ShippingAddress,
    StripeEvent,
)

_ORDER_COLUMN_NAMES = (
    "id",
    "livemode",
    "checkout_session_id",
    "payment_intent_id",
    "stripe_created",
    "currency",
    "amount_total",
    "amount_refunded",
    "payment_state",
    "dispute_status",
    "dispute_observed_at",
    "customer_email",
    "shipping_name",
    "shipping_line1",
    "shipping_line2",
    "shipping_city",
    "shipping_state",
    "shipping_postal_code",
    "shipping_country",
    "fulfilled_at",
    "status",
)
_COLS = sql.SQL(", ").join(sql.Identifier(name) for name in _ORDER_COLUMN_NAMES)

_FIND_FOR_UPDATE = sql.SQL(
    "SELECT {cols} FROM orders "
    "WHERE checkout_session_id = %(cs)s OR payment_intent_id = %(pi)s "
    "ORDER BY id FOR UPDATE"
).format(cols=_COLS)
_GET_FOR_UPDATE = sql.SQL("SELECT {cols} FROM orders WHERE id = %s FOR UPDATE").format(cols=_COLS)
_LIST_BY_CREATED = sql.SQL(
    "SELECT {cols} FROM orders "
    "WHERE livemode = %s AND stripe_created BETWEEN %s AND %s "
    "ORDER BY stripe_created, id"
).format(cols=_COLS)
_LIST_QUEUE = sql.SQL(
    "SELECT {cols} FROM fulfillment_queue ORDER BY stripe_created NULLS LAST, id LIMIT %s"
).format(cols=_COLS)


def _row_to_order(row: Mapping[str, Any]) -> Order:
    has_shipping = any(
        row[c] is not None
        for c in (
            "shipping_name",
            "shipping_line1",
            "shipping_city",
            "shipping_postal_code",
            "shipping_country",
        )
    )
    shipping = (
        ShippingAddress(
            name=row["shipping_name"],
            line1=row["shipping_line1"],
            line2=row["shipping_line2"],
            city=row["shipping_city"],
            state=row["shipping_state"],
            postal_code=row["shipping_postal_code"],
            country=row["shipping_country"],
        )
        if has_shipping
        else None
    )
    return Order(
        id=row["id"],
        livemode=row["livemode"],
        checkout_session_id=row["checkout_session_id"],
        payment_intent_id=row["payment_intent_id"],
        stripe_created=row["stripe_created"],
        currency=row["currency"],
        amount_total=row["amount_total"],
        amount_refunded=row["amount_refunded"],
        payment_state=PaymentState(row["payment_state"]),
        dispute_status=row["dispute_status"],
        dispute_observed_at=row["dispute_observed_at"],
        customer_email=row["customer_email"],
        shipping=shipping,
        fulfilled_at=row["fulfilled_at"],
        status=OrderStatus(row["status"]),
    )


class PostgresTransaction:
    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self._conn = conn

    def claim_event(self, event: StripeEvent, raw: Mapping[str, Any]) -> bool:
        row = self._conn.execute(
            """
            INSERT INTO stripe_events (id, type, livemode, stripe_created, api_version, payload)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO NOTHING
            RETURNING id
            """,
            (event.id, event.type, event.livemode, event.created, event.api_version, Jsonb(raw)),
        ).fetchone()
        return row is not None

    def find_order_for_update(
        self, checkout_session_id: str | None, payment_intent_id: str | None
    ) -> Order | None:
        if checkout_session_id is None and payment_intent_id is None:
            return None
        rows = self._conn.execute(
            _FIND_FOR_UPDATE,
            {"cs": checkout_session_id, "pi": payment_intent_id},
        ).fetchall()
        if len(rows) > 1:
            raise ConsistencyError(
                f"Ambiguous match for session={checkout_session_id} intent={payment_intent_id}"
            )
        return _row_to_order(rows[0]) if rows else None

    def get_order_for_update(self, order_id: UUID) -> Order | None:
        row = self._conn.execute(_GET_FOR_UPDATE, (order_id,)).fetchone()
        return _row_to_order(row) if row else None

    def save_order(self, order: Order) -> None:
        s = order.shipping
        self._conn.execute(
            """
            INSERT INTO orders (
                id, livemode, checkout_session_id, payment_intent_id, stripe_created, currency,
                amount_total, amount_refunded, payment_state, dispute_status, dispute_observed_at,
                customer_email, shipping_name, shipping_line1, shipping_line2, shipping_city,
                shipping_state, shipping_postal_code, shipping_country, fulfilled_at, status
            ) VALUES (
                %(id)s, %(livemode)s, %(cs)s, %(pi)s, %(stripe_created)s, %(currency)s,
                %(amount_total)s, %(amount_refunded)s, %(payment_state)s, %(dispute_status)s,
                %(dispute_observed_at)s, %(email)s, %(s_name)s, %(s_line1)s, %(s_line2)s,
                %(s_city)s, %(s_state)s, %(s_postal)s, %(s_country)s, %(fulfilled_at)s, %(status)s
            )
            ON CONFLICT (id) DO UPDATE SET
                checkout_session_id  = EXCLUDED.checkout_session_id,
                payment_intent_id    = EXCLUDED.payment_intent_id,
                stripe_created       = EXCLUDED.stripe_created,
                currency             = EXCLUDED.currency,
                amount_total         = EXCLUDED.amount_total,
                amount_refunded      = EXCLUDED.amount_refunded,
                payment_state        = EXCLUDED.payment_state,
                dispute_status       = EXCLUDED.dispute_status,
                dispute_observed_at  = EXCLUDED.dispute_observed_at,
                customer_email       = EXCLUDED.customer_email,
                shipping_name        = EXCLUDED.shipping_name,
                shipping_line1       = EXCLUDED.shipping_line1,
                shipping_line2       = EXCLUDED.shipping_line2,
                shipping_city        = EXCLUDED.shipping_city,
                shipping_state       = EXCLUDED.shipping_state,
                shipping_postal_code = EXCLUDED.shipping_postal_code,
                shipping_country     = EXCLUDED.shipping_country,
                fulfilled_at         = EXCLUDED.fulfilled_at,
                status               = EXCLUDED.status,
                updated_at           = now()
            """,
            {
                "id": order.id,
                "livemode": order.livemode,
                "cs": order.checkout_session_id,
                "pi": order.payment_intent_id,
                "stripe_created": order.stripe_created,
                "currency": order.currency,
                "amount_total": order.amount_total,
                "amount_refunded": order.amount_refunded,
                "payment_state": order.payment_state.value,
                "dispute_status": order.dispute_status,
                "dispute_observed_at": order.dispute_observed_at,
                "email": order.customer_email,
                "s_name": s.name if s else None,
                "s_line1": s.line1 if s else None,
                "s_line2": s.line2 if s else None,
                "s_city": s.city if s else None,
                "s_state": s.state if s else None,
                "s_postal": s.postal_code if s else None,
                "s_country": s.country if s else None,
                "fulfilled_at": order.fulfilled_at,
                "status": order.status.value,
            },
        )

    def list_orders_by_stripe_created(
        self, livemode: bool, created_from: int, created_to: int
    ) -> list[Order]:
        rows = self._conn.execute(
            _LIST_BY_CREATED,
            (livemode, created_from, created_to),
        ).fetchall()
        return [_row_to_order(r) for r in rows]

    def list_fulfillment_queue(self, limit: int) -> list[Order]:
        rows = self._conn.execute(
            _LIST_QUEUE,
            (limit,),
        ).fetchall()
        return [_row_to_order(r) for r in rows]


class PostgresTransactionFactory:
    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool

    @contextmanager
    def __call__(self) -> Iterator[PostgresTransaction]:
        with self._pool.connection() as conn, conn.transaction():
            yield PostgresTransaction(conn)


def create_pool(database_url: str, min_size: int = 1, max_size: int = 10) -> ConnectionPool:
    pool = ConnectionPool(
        database_url,
        min_size=min_size,
        max_size=max_size,
        kwargs={"row_factory": dict_row},
        open=False,
    )
    pool.open(wait=True, timeout=30)
    return pool


def apply_migrations(database_url: str) -> list[str]:
    """Applies bundled migrations in lexical order, each once. Returns names applied now."""
    migration_dir = resources.files("reconciler").joinpath("migrations")
    files = sorted(
        (p for p in migration_dir.iterdir() if p.name.endswith(".sql")), key=lambda p: p.name
    )
    applied_now: list[str] = []
    with psycopg.connect(database_url, autocommit=False) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(727274)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {r[0] for r in conn.execute("SELECT name FROM schema_migrations").fetchall()}
        for path in files:
            if path.name in done:
                continue
            conn.execute(path.read_bytes())
            conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,))
            applied_now.append(path.name)
        conn.commit()
    return applied_now
