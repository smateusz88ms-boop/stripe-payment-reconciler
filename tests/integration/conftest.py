from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")

from psycopg_pool import ConnectionPool  # noqa: E402

from reconciler.adapters.postgres import (  # noqa: E402
    PostgresTransactionFactory,
    apply_migrations,
    create_pool,
)

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")


@pytest.fixture(scope="session")
def database_url() -> str:
    if not DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    apply_migrations(DATABASE_URL)
    return DATABASE_URL


@pytest.fixture
def pool(database_url: str) -> Iterator[ConnectionPool]:
    pool = create_pool(database_url, min_size=1, max_size=12)
    with pool.connection() as conn:
        conn.execute("TRUNCATE orders, stripe_events")
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def pg(pool: ConnectionPool) -> PostgresTransactionFactory:
    return PostgresTransactionFactory(pool)
