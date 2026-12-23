"""MySQL connections: values, errors, transactions, timeouts, streams and the pool."""

import asyncio
import datetime as dt
import os
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from decimal import Decimal

import pytest

from mizzle import (
    CheckViolation,
    DatabaseError,
    ForeignKeyViolation,
    MizzleError,
    NotNullViolation,
    QueryError,
    QueryTimeout,
    SerializationFailure,
    UniqueViolation,
)
from mizzle import ConnectionError as DbConnectionError
from mizzle.dialects.base import Connection
from mizzle.dialects.mysql.driver import MySQLConnection, MySQLDriver, Target, check_server

DDL = """
DROP TABLE IF EXISTS my_child, my_rows;
CREATE TABLE my_rows (
    id bigint AUTO_INCREMENT PRIMARY KEY, email varchar(20) UNIQUE, n int NOT NULL,
    CONSTRAINT n_small CHECK (n < 1000)
);
CREATE TABLE my_child (id int PRIMARY KEY, row_id bigint,
    CONSTRAINT child_row FOREIGN KEY (row_id) REFERENCES my_rows (id))
"""


@pytest.fixture
def my_url() -> str:
    url = os.environ.get("MIZZLE_TEST_MYSQL_URL")
    if not url:
        pytest.skip("set MIZZLE_TEST_MYSQL_URL to run the MySQL tests")
    return url


@pytest.fixture
async def driver(my_url: str) -> AsyncGenerator[MySQLDriver]:
    drv = await MySQLDriver.connect(my_url, pool_size=3)
    async with drv.acquire() as conn:
        for statement in DDL.split(";"):
            await conn.execute(statement, [])
    yield drv
    await drv.close()


async def scalar(conn: Connection, sql: str, *params: object) -> object:
    [[value]] = await conn.fetch(sql, params)
    return value


# ProxySQL takes another connection to the server after a reset.
PROXY = bool(os.environ.get("MIZZLE_MYSQL_PROXY"))

VALUES: list[tuple[object, object]] = [
    ("it's \\ \" ; -- 😀 \0 %s ? $1", None),
    ("x" * 70_000, None),
    (None, None),
    (True, 1),
    (2**63 - 1, None),
    (-(2**63), None),
    (2**64 - 1, None),
    (5e-324, None),
    (Decimal("12345678901234567890.123456789"), None),
    (dt.datetime(2024, 1, 2, 3, 4, 5, 678901), None),
    (
        dt.datetime(2024, 1, 2, 3, tzinfo=dt.timezone(dt.timedelta(hours=6))),
        dt.datetime(2024, 1, 1, 21),
    ),
    (dt.date(2024, 1, 2), None),
    (dt.time(1, 2, 3, 4), dt.timedelta(hours=1, minutes=2, seconds=3, microseconds=4)),
    (dt.timedelta(days=-3, microseconds=5), None),
]


async def test_values_arrive_unchanged(my_url: str) -> None:
    drv = await MySQLDriver.connect(my_url, server_settings={"sql_mode": "STRICT_ALL_TABLES"})
    async with drv.acquire() as conn:
        for value, expected in VALUES:
            want = value if expected is None else expected
            assert await scalar(conn, "SELECT ?", value) == want
            assert await conn.fetch("SELECT ?, ?", (value, 1)) == [(want, 1)]
        blob = b"\x00\xff'\\"
        assert await scalar(conn, "SELECT CAST(? AS BINARY)", blob) == blob
    await drv.close()


async def test_a_statement_used_with_other_types(driver: MySQLDriver) -> None:
    # MySQL kept the types of the first run: a Decimal lost digits after a float, text was
    # NULL after a date.
    values: list[object] = [
        2**53 + 1, 1.5, Decimal("12345678901234567.12345"), "abc", dt.date(2024, 1, 2),
        dt.datetime(2024, 1, 2, 3), dt.timedelta(hours=1),
    ]  # fmt: skip
    async with driver.acquire() as conn:
        for first in values:
            for then in values:
                for value in (None, first, None, then):
                    got = await scalar(conn, "SELECT ?", value)
                    assert (type(got), got) == (type(value), value), (first, then)


async def test_values_that_cannot_be_sent(driver: MySQLDriver) -> None:
    async with driver.acquire() as conn:
        for bad in ([1], {"a": 1}, object(), dt.time(1, tzinfo=dt.UTC)):
            with pytest.raises(QueryError):
                await conn.fetch("SELECT ?", [bad])
        assert await scalar(conn, "SELECT 1") == 1
        with pytest.raises(DatabaseError, match="2 parameters, and 1 values"):
            await conn.fetch("SELECT ?, ?", [1])
        assert await scalar(conn, "SELECT 1") == 1


async def test_an_unreadable_value_closes_the_connection(driver: MySQLDriver) -> None:
    # The rest of the answer was read as the next statement's.
    async with driver.acquire() as conn:
        with pytest.raises(DatabaseError, match="could not be sent to MySQL or read"):
            await conn.fetch("SELECT ?", [b"\xff"])
        with pytest.raises(DbConnectionError):
            await conn.fetch("SELECT 1", [])
    async with driver.acquire() as conn:
        assert await scalar(conn, "SELECT 1") == 1


async def test_the_session_is_strict_and_in_utc(driver: MySQLDriver) -> None:
    async with driver.acquire() as conn:
        [row] = await conn.fetch("SELECT @@time_zone, @@autocommit, @@sql_mode", [])
        assert row[:2] == ("+00:00", 1) and "STRICT_TRANS_TABLES" in str(row[2])
        with pytest.raises(DatabaseError, match="too long for column 'email'"):
            await conn.execute("INSERT INTO my_rows (email, n) VALUES (?, 1)", ["x" * 21])


async def test_errors(driver: MySQLDriver) -> None:
    async with driver.acquire() as conn:
        insert = "INSERT INTO my_rows (email, n) VALUES (?, ?)"
        assert await conn.execute(insert, ["secret@x", 1]) == 1
        with pytest.raises(UniqueViolation) as unique:
            await conn.execute(insert, ["secret@x", 1])
        assert (unique.value.table, unique.value.constraint) == ("my_rows", "email")
        assert "secret" not in str(unique.value) and unique.value.sqlstate == "23000"
        with pytest.raises(NotNullViolation) as null:
            await conn.execute(insert, ["b", None])
        assert null.value.column == "n"
        with pytest.raises(NotNullViolation) as missing:
            await conn.execute("INSERT INTO my_rows (email) VALUES ('c')", [])
        assert missing.value.column == "n"
        with pytest.raises(CheckViolation) as check:
            await conn.execute(insert, ["b", 1000])
        assert check.value.constraint == "n_small"
        with pytest.raises(ForeignKeyViolation) as parent:
            await conn.execute("INSERT INTO my_child VALUES (1, 99)", [])
        assert (parent.value.table, parent.value.constraint) == ("my_child", "child_row")
        with pytest.raises(DatabaseError) as wrong:
            await conn.execute(insert, ["b", "secret"])
        assert "secret" not in str(wrong.value) and "'n'" in str(wrong.value)
        with pytest.raises(DatabaseError, match=r"'\w+\.nope' doesn't exist"):
            await conn.fetch("SELECT * FROM nope", [])


async def test_update_counts_matched_rows(driver: MySQLDriver) -> None:
    async with driver.acquire() as conn:
        await conn.execute("INSERT INTO my_rows (n) VALUES (1), (1)", [])
        assert await conn.execute("UPDATE my_rows SET n = 1", []) == 2
        assert await conn.fetch_dicts("SELECT n AS a, 'x' AS b FROM my_rows LIMIT 1", []) == [
            {"a": 1, "b": "x"}
        ]
        assert await conn.executemany("UPDATE my_rows SET n = ? WHERE n = ?", [(2, 1), (3, 2)]) == 2
        assert await conn.fetch("SELECT n FROM my_rows", []) == [(3,), (3,)]


async def count(conn: Connection) -> object:
    return await scalar(conn, "SELECT count(*) FROM my_rows")


ADD = "INSERT INTO my_rows (n) VALUES (1)"


async def test_transactions(driver: MySQLDriver) -> None:
    async with driver.acquire() as conn, driver.acquire() as other:
        async with conn.transaction():
            await conn.execute(ADD, [])
            with pytest.raises(ZeroDivisionError):
                async with conn.transaction():
                    await conn.execute(ADD, [])
                    raise ZeroDivisionError
            async with conn.transaction():
                await conn.execute(ADD, [])
            assert (await count(conn), await count(other)) == (2, 0)
        assert await count(other) == 2
        with pytest.raises(ZeroDivisionError):
            async with conn.transaction():
                await conn.execute(ADD, [])
                raise ZeroDivisionError
        assert await count(other) == 2
        with pytest.raises(DatabaseError, match="READ ONLY"):
            async with conn.transaction(readonly=True):
                await conn.execute(ADD, [])
        async with conn.transaction("read committed"):
            assert await count(conn) == 2
            await other.execute(ADD, [])
            assert await count(conn) == 3
        async with conn.transaction("repeatable read"):
            assert await count(conn) == 3
            await other.execute(ADD, [])
            assert await count(conn) == 3


@pytest.mark.parametrize(
    "end", ["COMMIT", "ROLLBACK", "CREATE TABLE IF NOT EXISTS my_rows (n int)"]
)
async def test_a_transaction_that_ended_early(driver: MySQLDriver, end: str) -> None:
    async with driver.acquire() as conn:
        with pytest.raises(DatabaseError, match="already ended inside its block"):
            async with conn.transaction():
                await conn.execute(end, [])
                await conn.execute(ADD, [])  # it would be saved at once
        with pytest.raises(DatabaseError, match="already ended inside its block"):
            async with conn.transaction():
                await conn.execute(end, [])
        assert await count(conn) == 0


async def test_a_swallowed_deadlock_ends_the_transaction(driver: MySQLDriver) -> None:
    async with driver.acquire() as conn, driver.acquire() as other:
        await conn.execute("INSERT INTO my_rows (id, n) VALUES (1, 1), (2, 1)", [])
        lock = "UPDATE my_rows SET n = n + 1 WHERE id = ?"

        async def both(c: MySQLConnection, first: int, second: int, met: asyncio.Barrier) -> str:
            try:
                async with c.transaction():
                    await c.execute(lock, [first])
                    await met.wait()
                    try:
                        await c.execute(lock, [second])
                    except SerializationFailure:
                        await c.execute(lock, [second])  # was saved without the first
            except DatabaseError as exc:
                return str(exc)
            return "ok"

        met = asyncio.Barrier(2)
        results = await asyncio.gather(both(conn, 1, 2, met), both(other, 2, 1, met))
        assert sorted("already ended" in r for r in results) == [False, True] and "ok" in results
        assert await conn.fetch("SELECT n FROM my_rows ORDER BY id", []) == [(2,), (2,)]


async def running(conn: Connection, text: str) -> object:
    query = "SELECT count(*) FROM information_schema.processlist WHERE info LIKE ? AND id <> ?"
    return await scalar(conn, query, text, await scalar(conn, "SELECT connection_id()"))


SLOW = """INSERT INTO my_rows (n)
    WITH RECURSIVE s (n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM s WHERE n < 900)
    SELECT sha2(a.n + b.n + c.n, 256) = 'x' FROM s a, s b, s c"""  # minutes


async def test_a_timeout_stops_the_statement_on_the_server(driver: MySQLDriver) -> None:
    # The server went on, and committed, without a client.
    async with driver.acquire() as conn:
        with pytest.raises(QueryTimeout):
            # Not SLEEP() or BENCHMARK(): stopped, they return a value, and it is saved.
            await conn.execute(SLOW, [], 0.2)
        with pytest.raises(DbConnectionError, match="cancelled or timed out"):
            await conn.fetch("SELECT 1", [])
    async with driver.acquire() as conn:
        left: object = None
        for _ in range(50):  # a busy server needs a moment to end it; alone it runs for minutes
            if not (left := await running(conn, "INSERT INTO my_rows%")):
                break
            await asyncio.sleep(0.2)
        assert left == 0
        assert await count(conn) == 0
    assert driver.stats().in_use == 0


async def test_a_cancelled_transaction_rolls_back(driver: MySQLDriver) -> None:
    async def work() -> None:
        async with driver.acquire() as conn, conn.transaction():
            await conn.execute(ADD, [])
            await conn.fetch("SELECT SLEEP(5)", [])

    task = asyncio.create_task(work())
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with driver.acquire() as conn:
        assert await count(conn) == 0
        with pytest.raises(DbConnectionError, match="transaction rolled back"):
            async with conn.transaction():
                await conn.execute(ADD, [])
                with pytest.raises(QueryTimeout):
                    await conn.fetch("SELECT SLEEP(5)", [], 0.1)
    async with driver.acquire() as conn:
        assert await count(conn) == 0


SERIES = (
    "WITH RECURSIVE s (n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM s WHERE n < ?) "
    "SELECT n, ? FROM s"
)


async def test_streams(driver: MySQLDriver) -> None:
    async with driver.acquire() as conn, conn.transaction():
        await conn.execute("SET cte_max_recursion_depth = 10000000", [])
        for sql, params in ((SERIES, [2500, "it's"]), ("SELECT 7, 'x'", [])):
            rows = [row async for batch in conn.cursor(sql, params, 1000) for row in batch]
            assert rows == ([(i, "it's") for i in range(1, 2501)] if params else [(7, "x")])
        await conn.execute(ADD, [])
        stream = conn.cursor(SERIES, [3_000_000, "x"], 10)
        assert len(await anext(stream)) == 10
        with pytest.raises(DatabaseError, match="stream"):
            await conn.fetch("SELECT 1", [])
        await stream.aclose()  # early: the transaction goes on
        assert await count(conn) == 1
        with pytest.raises(DatabaseError, match="nope"):
            await anext(conn.cursor("SELECT * FROM nope WHERE 1 = ?", [1], 10))
        assert await count(conn) == 1
    async with driver.acquire() as conn:
        assert await count(conn) == 1


async def test_a_prepared_statement_follows_the_table(driver: MySQLDriver) -> None:
    # Its result is read by the types of the first run.
    async with driver.acquire() as conn, driver.acquire() as other:
        await conn.execute("INSERT INTO my_rows (id, n, email) VALUES (1, 5, 'a')", [])
        query = "SELECT * FROM my_rows"
        assert await conn.fetch(query, []) == [(1, "a", 5)]
        await other.execute("ALTER TABLE my_rows DROP CHECK n_small", [])
        await other.execute("ALTER TABLE my_rows MODIFY n varchar(20)", [])
        assert await conn.fetch(query, []) == [(1, "a", "5")]
        await other.execute("ALTER TABLE my_rows ADD m int DEFAULT 9 FIRST", [])
        assert await conn.fetch(query, []) == [(9, 1, "a", "5")]
        await other.execute("ALTER TABLE my_rows DROP email", [])
        assert await conn.fetch(query, []) == [(9, 1, "5")]


async def test_the_statement_cache_is_bounded(my_url: str) -> None:
    for size in (0, 5):
        drv = await MySQLDriver.connect(my_url, statement_cache_size=size)
        async with drv.acquire() as conn:
            for i in range(30):
                assert await scalar(conn, f"SELECT {i} + ?", 1) == i + 1
            [row] = await conn.fetch(
                "SHOW SESSION STATUS LIKE 'Com_stmt_close'", [], session_safe=True
            )
            assert int(str(row[1])) >= 25
        await drv.close()


async def test_session_state_does_not_reach_the_next_user(my_url: str) -> None:
    hooks: list[int] = []

    async def hook(conn: Connection) -> None:
        hooks.append(1)
        await conn.execute("SET @mine = 7", [])

    drv = await MySQLDriver.connect(
        my_url, pool_size=1, on_connect=hook, server_settings={"max_execution_time": "9000"}
    )
    async with drv.acquire() as conn:
        first = await scalar(conn, "SELECT connection_id()")
        await conn.execute("SET @a = 5, sql_mode = ''", [])
        await conn.execute("CREATE TEMPORARY TABLE tmp_x (a int)", [])
        await conn.execute("START TRANSACTION", [])
        await conn.execute("INSERT INTO tmp_x VALUES (1)", [])
    async with drv.acquire() as conn:
        [row] = await conn.fetch(
            "SELECT @a, @mine, @@sql_mode <> '', @@max_execution_time, connection_id()",
            [],
            session_safe=True,
        )
        assert row[:4] == (None, 7, 1, 9000) and len(hooks) == 2
        assert row[4] == first or PROXY
        with pytest.raises(DatabaseError, match="tmp_x"):
            await conn.fetch("SELECT * FROM tmp_x", [], session_safe=True)
    async with drv.acquire() as conn:  # nothing to reset
        assert len(hooks) == 2
        kept = conn
    with pytest.raises(DatabaseError, match="released"):
        await kept.fetch("SELECT 1", [])
    await drv.close()


async def test_a_killed_connection_is_a_lost_one(driver: MySQLDriver) -> None:
    async with driver.acquire() as conn, driver.acquire() as other:
        await other.execute(f"KILL {await scalar(conn, 'SELECT connection_id()')}", [])
        with pytest.raises(DbConnectionError) as lost:
            await conn.fetch("SELECT 1", [])
        assert lost.value.lost and lost.value.retryable
    assert driver.stats().in_use == 0


async def test_connection_errors(my_url: str) -> None:
    head, _, tail = my_url.partition("@")
    for url, match in (
        (f"mysql://mizzle:wrong%40secret@{tail}", "1045"),
        (f"{head}@{tail.partition('/')[0]}/no_such_db_x", "no_such_db_x"),
    ):
        with pytest.raises(DbConnectionError, match=match) as failed:
            await MySQLDriver.connect(url)
        assert not failed.value.retryable and "secret" not in str(failed.value)
    with pytest.raises(DbConnectionError) as refused:
        await MySQLDriver.connect("mysql://a:b@127.0.0.1:1/x")
    assert refused.value.retryable
    with pytest.raises(DbConnectionError, match="TLS failed"):  # a self-signed certificate
        await MySQLDriver.connect(my_url + "?ssl-mode=VERIFY_IDENTITY")


@pytest.mark.parametrize(
    ("url", "match"),
    [
        ("mysql://u:sec#ret@h/d", "percent-encode"),
        ("mysql://u:secret@h:port/d", "percent-encode"),
        ("mysql://u:secret@h", "one database name"),
        ("mysql://u:secret@h/d?charset=x", "unknown option 'charset'"),
        ("mysql://u:secret@h/d?ssl-mode=maybe", "ssl-mode is one of"),
        ("mysql://u:secret@h/d?ssl-ca=/no/file", "TLS certificate"),
    ],
)
def test_bad_urls(url: str, match: str) -> None:
    with pytest.raises(DbConnectionError, match=match) as bad:
        Target(url, 5)
    assert "secret" not in str(bad.value) and not bad.value.retryable


def test_server_versions() -> None:
    for good in ("8.4.13", "9.7.0-log", "26.10.0"):
        check_server(good)
    for bad in ("8.0.40", "5.7.44-log", "11.4.2-MariaDB", "5.5.5-10.6.1-MariaDB", "?"):
        with pytest.raises(DbConnectionError):
            check_server(bad)


async def test_refused_features(driver: MySQLDriver) -> None:
    async with driver.acquire() as conn:
        with pytest.raises(MizzleError, match="COPY"):
            await conn.copy_records("t", None, [], [])
        with pytest.raises(MizzleError, match="LISTEN"):
            driver.listen(["a"], str)


async def test_the_values_of_a_stream_do_not_reach_the_next_user(my_url: str) -> None:
    # They are sent as session variables, which stayed on the pooled connection.
    drv = await MySQLDriver.connect(my_url, pool_size=1)
    try:
        for stop in (False, True):
            async with drv.acquire() as conn, conn.transaction():
                rows = conn.cursor(SERIES, [500, "secret"], 10, session_safe=True)
                async with aclosing(rows):
                    async for _ in rows:
                        if stop:
                            break
            async with drv.acquire() as conn:
                left = await conn.fetch("SELECT @mizzle_sql, @mizzle_1, @mizzle_2", [])
            assert [tuple(row) for row in left] == [(None, None, None)]
    finally:
        await drv.close()


async def test_the_next_user_has_the_database_of_the_url(my_url: str) -> None:
    driver = await MySQLDriver.connect(my_url, pool_size=1)
    try:
        async with driver.acquire() as conn:
            [(before, thread)] = await conn.fetch("SELECT DATABASE(), CONNECTION_ID()", [])
            await conn.execute("USE mysql", [])
        async with driver.acquire() as conn:
            [(after, same)] = await conn.fetch("SELECT DATABASE(), CONNECTION_ID()", [])
        assert after == before
        assert same == thread or PROXY
    finally:
        await driver.close()


async def test_one_text_is_one_statement(my_url: str) -> None:
    driver = await MySQLDriver.connect(my_url, pool_size=1)
    try:
        for _ in range(2):  # also after the pool has reset the connection
            async with driver.acquire() as conn:
                await conn.execute("SET @a = 1", [])
                with pytest.raises(DatabaseError, match="1064"):
                    async for _batch in conn.cursor("SELECT 1; SELECT 2", [], 10):
                        pass
    finally:
        await driver.close()


@pytest.mark.parametrize("fails", [False, True])
async def test_a_stream_left_open_ends_with_its_transaction(my_url: str, fails: bool) -> None:
    # Python closes a generator that nobody has any more some time later: that was in the
    # middle of the COMMIT, which then waited for ever.
    drv = await MySQLDriver.connect(my_url, pool_size=1)
    try:
        async with asyncio.timeout(20):
            for n in range(10):
                kept = None
                with suppress(KeyError):
                    async with drv.acquire() as conn, conn.transaction():
                        await conn.execute("CREATE TEMPORARY TABLE IF NOT EXISTS s (n int)", [])
                        await conn.execute("INSERT INTO s VALUES (?)", [n])
                        kept = conn.cursor(SERIES, [900, "x" * 10_000], 10)
                        assert len(await anext(kept)) == 10
                        if n % 2:
                            kept = None
                        if fails:
                            raise KeyError
                async with drv.acquire() as conn:
                    assert await scalar(conn, "SELECT 1") == 1
                    if kept is not None:
                        with pytest.raises(DatabaseError, match="ended with its transaction"):
                            await anext(kept)
                    assert await scalar(conn, "SELECT 2") == 2
            assert drv.stats().size == 1
    finally:
        await drv.close()


async def test_a_statement_after_break(driver: MySQLDriver) -> None:
    async with driver.acquire() as conn, conn.transaction():
        async for _ in conn.cursor(SERIES, [900, "x" * 10_000], 10):
            break
        assert await scalar(conn, "SELECT 1") == 1


async def test_a_cancelled_connect_does_not_break_the_next(my_url: str) -> None:
    # asyncmy closed the socket of a cancelled TLS handshake while asyncio still used it.
    drv = await MySQLDriver.connect(my_url, pool_size=5, pool_min_size=0)

    async def use() -> object:
        async with drv.acquire() as conn:
            return await scalar(conn, "SELECT 1")

    try:
        for n in range(60):
            tasks = [asyncio.create_task(use()) for _ in range(5)]
            await asyncio.sleep(0.0005 + n % 15 * 0.0005)
            for task in tasks:
                task.cancel()
            for result in await asyncio.gather(*tasks, return_exceptions=True):
                assert result == 1 or isinstance(result, asyncio.CancelledError)
            await drv.expire_connections()
        assert await asyncio.gather(*(use() for _ in range(5))) == [1] * 5
    finally:
        await drv.close()


async def test_connect_timeout(my_url: str) -> None:
    async def silent(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(1)
        writer.close()

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        with pytest.raises(DbConnectionError, match="connect_timeout"):
            await Target(f"mysql://u:p@127.0.0.1:{port}/d", 0.1).open()


async def test_a_reset_connection_keeps_its_character_set(my_url: str) -> None:
    drv = await MySQLDriver.connect(my_url, pool_size=1)
    names = "SELECT @@character_set_client, @@character_set_connection, @@character_set_results"
    async with drv.acquire() as conn:
        old = await scalar(conn, "SELECT @@GLOBAL.character_set_client")
        await conn.execute("SET GLOBAL character_set_client = latin1", [])
        await conn.execute("SET GLOBAL character_set_results = latin1", [])
    try:
        async with drv.acquire() as conn:
            assert await conn.fetch(names, []) == [("utf8mb4",) * 3]
            assert await scalar(conn, "SELECT ?", "é😀") == "é😀"
            assert await scalar(conn, "SELECT 'é😀'") == "é😀"
    finally:
        async with drv.acquire() as conn:
            await conn.execute(f"SET GLOBAL character_set_client = {old}", [])
            await conn.execute(f"SET GLOBAL character_set_results = {old}", [])
        await drv.close()


async def test_a_connection_closed_while_idle_is_not_used(my_url: str) -> None:
    drv = await MySQLDriver.connect(my_url, pool_size=1)
    other = await MySQLDriver.connect(my_url, pool_size=1)
    try:
        async with drv.acquire() as conn:
            thread = await scalar(conn, "SELECT CONNECTION_ID()")
        async with other.acquire() as conn:
            await conn.execute(f"KILL {thread}", [])
        await asyncio.sleep(0.2)
        async with drv.acquire() as conn:
            assert await scalar(conn, "SELECT CONNECTION_ID()") != thread
    finally:
        await drv.close()
        await other.close()


async def test_an_error_in_a_later_result_of_a_call(driver: MySQLDriver) -> None:
    async with driver.acquire() as conn:
        await conn.execute("DROP PROCEDURE IF EXISTS my_boom", [])
        body = "BEGIN SELECT 1 AS a; SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'boom'; END"
        await conn.execute(f"CREATE PROCEDURE my_boom() {body}", [])
        with pytest.raises(DatabaseError, match="boom") as failed:
            async for _ in conn.cursor("CALL my_boom()", [], 10):
                pass
        assert failed.value.sql == "CALL my_boom()"
        assert await scalar(conn, "SELECT 7") == 7
        await conn.execute("DROP PROCEDURE my_boom", [])


async def test_the_names_of_a_stream_with_parameters(driver: MySQLDriver) -> None:
    async with driver.acquire() as conn:
        assert isinstance(conn, MySQLConnection)
        names: list[str] = []
        async for _ in conn.cursor("SELECT ? AS one, 2 AS two", [1], 10, names=names):
            pass
        assert names == ["one", "two"]
