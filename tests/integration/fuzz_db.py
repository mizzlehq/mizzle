"""The databases the random query tests run on. The Python model of SQL is the same for both,
so a test that passes on each also proves that PostgreSQL and SQLite agree."""

import os
import re
from collections.abc import Sequence
from typing import Literal

import pytest

from mizzle import Database

BACKENDS = ["postgres", "sqlite"]


def backend_url(backend: str) -> str:
    if backend == "sqlite":
        return "sqlite:///:memory:"
    url = os.environ.get("MIZZLE_TEST_URL")
    if not url:
        pytest.skip("set MIZZLE_TEST_URL to run integration tests")
    return url


DEFAULTS = {"nulls_small": False}  # set by run_ddl, for the database under test


def nulls_first(descending: bool, nulls: Literal["first", "last"] | None) -> bool:
    """Where NULLs go. Without ``nulls``, SQLite sorts them as the smallest value and
    PostgreSQL as the largest."""
    if nulls is not None:
        return nulls == "first"
    return descending != DEFAULTS["nulls_small"]


def is_sqlite(db: Database) -> bool:
    return db.dialect.name == "sqlite"


async def run_ddl(db: Database, ddl: str) -> None:
    """Run PostgreSQL ``ddl``, in SQLite's words when ``db`` is one."""
    DEFAULTS["nulls_small"] = is_sqlite(db)
    if is_sqlite(db):
        ddl = ddl.replace("serial PRIMARY KEY", "integer PRIMARY KEY AUTOINCREMENT")
        ddl = ddl.replace(' COLLATE "C"', "")
        ddl = re.sub(r"\b(timestamp|date)\b", "text", ddl)
        ddl = re.sub(r"\b(boolean|interval)\b", "integer", ddl)
    async with db.driver.acquire() as conn:
        for statement in filter(str.strip, ddl.split(";")):
            await conn.execute(statement, [])


async def empty(db: Database, tables: Sequence[str]) -> None:
    """Delete every row and start the ids at 1 again."""
    async with db.driver.acquire() as conn:
        if not is_sqlite(db):
            await conn.execute(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY", [])
            return
        for table in tables:
            await conn.execute(f"DELETE FROM {table}", [])
            schema, _, name = table.rpartition(".")
            sequence = f"{schema}.sqlite_sequence" if schema else "sqlite_sequence"
            await conn.execute(f"DELETE FROM {sequence} WHERE name = '{name}'", [])
