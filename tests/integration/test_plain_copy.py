"""COPY from or to the client, sent as a plain statement."""

import asyncio
from collections.abc import AsyncGenerator

import pytest

from mizzle import Database, QueryError, sql
from mizzle.dialects.base import Connection

INTO = "COPY pc_rows (id) FROM stdin"


@pytest.fixture
async def db(pg_url: str) -> AsyncGenerator[Database]:
    async with await Database.connect(pg_url, pool_size=1, pool_min_size=1) as database:
        await database.execute(sql("DROP TABLE IF EXISTS pc_rows"))
        await database.execute(sql("CREATE TABLE pc_rows (id int)"))
        yield database
        await database.execute(sql("DROP TABLE pc_rows"))


async def run(conn: Connection, how: str, text: str) -> None:
    match how:
        case "fetch":
            await conn.fetch(text, [])
        case "fetch_dicts":
            await conn.fetch_dicts(text, [])
        case "execute":
            await conn.execute(text, [])
        case "executemany":
            await conn.executemany(text, [[]])
        case _:
            async with conn.transaction():
                async for _ in conn.cursor(text, [], 10):
                    pass


@pytest.mark.parametrize("how", ["fetch", "fetch_dicts", "execute", "executemany", "cursor"])
async def test_copy_as_a_plain_statement_is_an_error(db: Database, how: str) -> None:
    # It waited for rows for ever: the slot and the table's lock were lost.
    async with asyncio.timeout(10):
        async with db.driver.acquire() as conn:
            with pytest.raises(QueryError, match=r"copy_into\(\)"):
                await run(conn, how, INTO)
            with pytest.raises(QueryError, match=r"copy_to\(\)"):
                await run(conn, how, "COPY pc_rows TO STDOUT")
        assert await db.execute(sql("SELECT 1 AS one")) == [{"one": 1}]


@pytest.mark.parametrize(
    "text",
    [
        "-- load\n/* a /* nested */ one */ copy pc_rows from\nSTDIN with (format csv)",
        "SELECT 1; COPY pc_rows FROM STDIN",
        "COPY (SELECT ';' FROM pc_rows) TO /* here */ STDOUT",
        'COPY public."pc_rows" ("id") FROM STDOUT',  # PostgreSQL takes either word
    ],
)
async def test_every_form_of_it_is_found(db: Database, text: str) -> None:
    async with asyncio.timeout(10):
        async with db.driver.acquire() as conn:  # execute() takes several statements
            with pytest.raises(QueryError, match="plain statement"):
                await conn.execute(text, [])


async def test_other_statements_are_left_alone(db: Database) -> None:
    await db.execute(sql("COPY pc_rows FROM PROGRAM 'echo 8; # from stdin'"))
    await db.execute(sql("COPY (WITH stdin AS (SELECT 9) SELECT * FROM stdin) TO '/dev/null'"))
    text = "SELECT 'COPY pc_rows FROM STDIN' AS copy, $$; COPY t TO STDOUT$$ AS b -- copy to stdout"
    assert len(await db.execute(sql(text))) == 1
    assert await db.execute(sql("SELECT id FROM pc_rows")) == [{"id": 8}]
