"""Timeouts, cancels, lost and frozen connections: what the server is left doing, and what
the pool does with the connection."""

import asyncio
import enum
import random
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Iterator
from contextlib import asynccontextmanager, suppress
from io import BytesIO
from typing import cast, final
from urllib.parse import quote, urlsplit

import asyncpg
import pytest

from mizzle import (
    ConnectionError,
    Database,
    DatabaseError,
    ForeignKeyViolation,
    QueryTimeout,
    Table,
    eq,
    sql,
)
from mizzle.dialects.postgres import driver as driver_module
from mizzle.dialects.postgres import pool as pool_module
from mizzle.dialects.postgres.driver import PostgresConnection, PostgresDriver
from mizzle.pg import integer, pg_enum, text

APP = "mizzle_failures"
DDL = """
DROP TABLE IF EXISTS df_child, df_rows, df_slow, df_big;
CREATE TABLE df_rows (id integer PRIMARY KEY, n integer NOT NULL);
INSERT INTO df_rows SELECT i, 0 FROM generate_series(1, 20) i;
CREATE TABLE df_child (id integer PRIMARY KEY,
    row_id integer CONSTRAINT df_child_fk REFERENCES df_rows(id) DEFERRABLE INITIALLY DEFERRED);
CREATE TABLE df_big (id integer, body text);
CREATE TABLE df_slow (id integer);
CREATE OR REPLACE FUNCTION df_add() RETURNS integer LANGUAGE plpgsql AS $$
BEGIN PERFORM pg_sleep(0.6); UPDATE df_rows SET n = n + 1 WHERE id = 1; RETURN 1; END $$;
CREATE OR REPLACE FUNCTION df_trigger() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN PERFORM df_add(); RETURN NEW; END $$;
CREATE TRIGGER df_slow_insert BEFORE INSERT ON df_slow
    FOR EACH ROW EXECUTE FUNCTION df_trigger();
"""


@final
class Rows(Table, name="df_rows"):
    id = integer().primary_key()
    n = integer().not_null()


@final
class Slow(Table, name="df_slow"):
    id = integer()


@final
class Big(Table, name="df_big"):
    id = integer()
    body = text()


TABLES = [Rows, Slow, Big]


def with_app(url: str) -> str:
    return url + ("&" if "?" in url else "?") + f"application_name={APP}"


@pytest.fixture
async def admin(pg_url: str) -> AsyncGenerator[asyncpg.Connection]:
    conn = await asyncpg.connect(pg_url)
    await conn.execute(DDL)
    yield conn
    await conn.execute(
        "DROP TABLE df_child, df_rows, df_slow, df_big; DROP FUNCTION df_trigger(), df_add()"
    )
    await conn.close()


async def backends(admin: asyncpg.Connection, where: str = "true") -> int:
    count = await admin.fetchval(
        f"SELECT count(*) FROM pg_stat_activity WHERE application_name = $1 AND {where}", APP
    )
    return cast(int, count)


async def kill(admin: asyncpg.Connection, query: str) -> None:
    """End the backend that runs ``query``, once it does."""
    async with asyncio.timeout(5):
        while not await admin.fetchval(
            "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity"
            " WHERE application_name = $1 AND query ILIKE $2 AND state = 'active'",
            APP,
            query,
        ):
            await asyncio.sleep(0.01)


class Proxy:
    """TCP to the test server that can freeze (nothing is answered, nothing is closed, as a
    dead host) and answer new connections late (a distant server)."""

    def __init__(self) -> None:
        self.url = ""
        self.late = 0.0
        self.running = asyncio.Event()
        self.running.set()
        self.tasks: set[asyncio.Task[None]] = set()

    async def pump(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                await self.running.wait()
                writer.write(data)
                await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()


@pytest.fixture
async def proxy(pg_url: str) -> AsyncGenerator[Proxy]:
    parts = urlsplit(pg_url)
    link = Proxy()

    async def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(link.late)
        await link.running.wait()
        up_reader, up_writer = await asyncio.open_connection(parts.hostname, parts.port or 5432)
        for ends in ((reader, up_writer), (up_reader, writer)):
            task = asyncio.create_task(link.pump(*ends))
            link.tasks.add(task)

    server = await asyncio.start_server(connected, "127.0.0.1", 0)
    port = cast(int, server.sockets[0].getsockname()[1])
    login = parts.netloc.rpartition("@")[0]
    link.url = with_app(parts._replace(netloc=f"{login}@127.0.0.1:{port}").geturl())
    yield link
    link.running.set()
    server.close()
    for task in link.tasks:
        task.cancel()


@pytest.fixture
def short_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pool_module, "ANSWER_TIMEOUT", 0.6)
    monkeypatch.setattr(driver_module, "ANSWER_TIMEOUT", 0.6)
    monkeypatch.setattr(pool_module, "CANCEL_WAIT", 0.2)
    monkeypatch.setattr(driver_module, "CANCEL_WAIT", 0.2)


def elapsed(start: float) -> float:
    return asyncio.get_running_loop().time() - start


# -- D1: a timeout or cancel outside a transaction ------------------------------------------


async def _stream(db: Database) -> None:
    async for _ in db.select(sql("df_add()")).from_(Rows).limit(1).stream():
        pass


WRITES: dict[str, Callable[[Database], Awaitable[object]]] = {
    "update": lambda db: db.update(Rows).set(n=sql("n + df_add()")).where(eq(Rows.id, 2)),
    "raw": lambda db: db.execute(sql("SELECT df_add()")),
    "executemany": lambda db: db.executemany(sql("INSERT INTO df_slow VALUES ($1)"), [(1,), (2,)]),
    "copy_into": lambda db: db.copy_into(Slow, [{"id": 1}]),
    "copy_to": lambda db: db.copy_to(sql("SELECT df_add()"), BytesIO()),
    "copy_to with values": lambda db: db.copy_to(sql("SELECT df_add() + {}::int", 1), BytesIO()),
    "stream": _stream,
}


async def written(admin: asyncpg.Connection) -> int:
    return cast(int, await admin.fetchval("SELECT sum(n)::int FROM df_rows"))


@pytest.mark.parametrize(
    ("name", "how"),
    [
        *((name, how) for name in WRITES for how in ("with_timeout", "cancel")),
        ("update", "query_timeout"),
        ("update", "two cancels"),
    ],
)
async def test_a_timed_out_write_does_not_commit(
    admin: asyncpg.Connection, pg_url: str, name: str, how: str
) -> None:
    # D1: the connection was closed before the cancel request was sent, so the statement
    # went on without a client and committed: a retry wrote twice.
    limit = 0.15 if how == "query_timeout" else None
    async with await Database.connect(
        with_app(pg_url), schema=TABLES, pool_size=1, query_timeout=limit
    ) as db:
        if "cancel" in how:
            task = asyncio.ensure_future(cast(Coroutine[object, object, object], run(name, db)))
            await asyncio.sleep(0.15)
            task.cancel()
            if how == "two cancels":
                await asyncio.sleep(0)
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(QueryTimeout):
                await run(name, db.with_timeout(0.15) if how == "with_timeout" else db)
        if how != "two cancels":  # those do not wait for the server's answer
            assert await backends(admin, "state = 'active'") == 0
        assert await db.execute(sql("SELECT 1 AS one")) == [{"one": 1}]  # the slot is free
        assert await backends(admin) == 1
        await asyncio.sleep(0.6)
        assert await written(admin) == 0


async def run(name: str, db: object) -> object:
    return await WRITES[name](cast(Database, db))


async def test_many_timeouts_stay_within_the_pool_size(
    admin: asyncpg.Connection, pg_url: str
) -> None:
    async with await Database.connect(with_app(pg_url), pool_size=3) as db:
        slow = [db.with_timeout(0.02).execute(sql("SELECT pg_sleep(1)")) for _ in range(30)]
        most = 0
        gathered = asyncio.gather(*slow, return_exceptions=True)
        while not gathered.done():
            most = max(most, await backends(admin))
        assert all(isinstance(r, QueryTimeout) for r in await gathered)
        assert most <= 3
        assert db.pool_stats().in_use == 0


async def test_a_short_query_timeout_still_reaches_a_distant_server(
    admin: asyncpg.Connection, proxy: Proxy
) -> None:
    # asyncpg gives the cancel request no longer than the query timeout.
    async with await Database.connect(proxy.url, pool_size=1, query_timeout=0.1) as db:
        proxy.late = 0.25
        with pytest.raises(QueryTimeout):
            await db.execute(sql("SELECT df_add()"))
        await asyncio.sleep(0.6)
        assert await written(admin) == 0


@pytest.mark.usefixtures("short_limits")
async def test_a_frozen_server_does_not_keep_the_caller_or_the_slot(proxy: Proxy) -> None:
    db = await Database.connect(proxy.url, pool_size=1)
    proxy.running.clear()
    start = asyncio.get_running_loop().time()
    with pytest.raises(QueryTimeout):
        await db.with_timeout(0.1).execute(sql("SELECT 1"))
    assert elapsed(start) < 0.5  # its own limit and CANCEL_WAIT
    assert db.pool_stats().in_use == 1  # the cancel goes on, in its slot
    closing = asyncio.create_task(db.close())
    await asyncio.sleep(0.05)
    assert not closing.done()  # close() waits for it
    await asyncio.wait_for(closing, 1)
    assert elapsed(start) < 1.5


@pytest.mark.parametrize("cancels", [1, 2])
async def test_a_cancel_at_any_step_leaves_one_whole_connection(
    admin: asyncpg.Connection, pg_url: str, cancels: int
) -> None:
    async with await Database.connect(with_app(pg_url), schema=TABLES, pool_size=1) as db:
        for steps in range(25):
            task = asyncio.ensure_future(run("raw", db))
            for _ in range(steps):
                await asyncio.sleep(0)
            for _ in range(cancels):
                task.cancel()
                await asyncio.sleep(0)
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await db.execute(sql("SELECT {}::int AS i", steps)) == [{"i": steps}]
        assert await backends(admin) == 1
        await asyncio.sleep(0.6)
        assert await written(admin) == 0


async def test_a_late_cancel_never_hits_the_next_statement(pg_url: str) -> None:
    # The statement ends about when its timeout does; the next one is on the same connection
    # inside a transaction, or on the pool's only one.
    async with (
        await Database.connect(with_app(pg_url), pool_size=1) as db,
    ):
        for i in range(60):
            with_limit = db.with_timeout(0.004 + (i % 5) / 1000)
            with suppress(QueryTimeout):
                await with_limit.execute(sql("SELECT pg_sleep(0.005)"))
            assert await db.execute(sql("SELECT {}::int AS i, pg_sleep(0.001)::text", i))
        async with db.transaction() as tx:
            for i in range(60):
                try:
                    async with tx.transaction() as sp:
                        await sp.with_timeout(0.004 + (i % 5) / 1000).execute(
                            sql("SELECT pg_sleep(0.005)")
                        )
                except QueryTimeout:
                    pass
                assert await tx.execute(sql("SELECT {}::int AS i, pg_sleep(0.001)::text", i))


async def test_a_failed_copy_to_output_keeps_the_connection(
    admin: asyncpg.Connection, pg_url: str
) -> None:
    # asyncpg waited for ever for the answer of a COPY that had already sent everything.
    async def broken(_: bytes) -> None:
        raise OSError("disk full")

    async with await Database.connect(with_app(pg_url), schema=TABLES, pool_size=1) as db:
        pid = await db.execute(sql("SELECT pg_backend_pid() AS pid"))
        for rows in (1, 200_000):
            start = asyncio.get_running_loop().time()
            source = sql(f"SELECT repeat('x', 500) FROM generate_series(1, {rows})")
            with pytest.raises(OSError, match="disk full"):
                await db.copy_to(source, broken)
            async with db.transaction() as tx:
                with pytest.raises(OSError, match="disk full"):
                    async with tx.transaction() as sp:
                        await sp.copy_to(source, broken)
                await tx.insert(Rows).values(id=1000 + rows, n=0)
            assert elapsed(start) < 0.9
        assert await db.execute(sql("SELECT pg_backend_pid() AS pid")) == pid
    assert await admin.fetchval("SELECT count(*) FROM df_rows WHERE id > 1000") == 2


@pytest.mark.parametrize("how", ["cancel", "asyncio", "with_timeout"])
async def test_a_copy_to_ends_while_its_output_waits(pg_url: str, how: str) -> None:
    # The server has sent everything already: nothing is left to cancel there.
    async def slow(_: bytes) -> None:
        await asyncio.sleep(10)

    async with await Database.connect(with_app(pg_url), pool_size=1) as db:
        pid = await db.execute(sql("SELECT pg_backend_pid() AS pid"))
        start = asyncio.get_running_loop().time()
        if how == "with_timeout":
            with pytest.raises(QueryTimeout):
                await db.with_timeout(0.1).copy_to(sql("SELECT 1"), slow)
        elif how == "asyncio":
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.1):
                    await db.copy_to(sql("SELECT 1"), slow)
        else:
            task = asyncio.create_task(copy_one(db, slow))
            await asyncio.sleep(0.1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert elapsed(start) < 0.6
        assert await db.execute(sql("SELECT pg_backend_pid() AS pid")) == pid


async def copy_one(db: Database, output: Callable[[bytes], Awaitable[None]]) -> int:
    return await db.copy_to(sql("SELECT 1"), output)


# -- D3: ending a transaction or a use of the connection on a frozen server -----------------


@pytest.mark.usefixtures("short_limits")
@pytest.mark.parametrize("how", ["with_timeout", "savepoint", "release", "asyncio", "error"])
async def test_a_rollback_on_a_frozen_server_ends(proxy: Proxy, how: str) -> None:
    # D3: ROLLBACK had no limit: the task and its connection were stuck for ever.
    async with await Database.connect(proxy.url, pool_size=1, connect_timeout=5) as db:

        async def body() -> None:
            async with db.transaction() as tx:
                await tx.execute(sql("SELECT 1"))
                if how == "savepoint":
                    async with tx.transaction() as sp:
                        proxy.running.clear()
                        await sp.with_timeout(0.1).execute(sql("SELECT 1"))
                elif how == "release":
                    async with tx.transaction():
                        proxy.running.clear()
                proxy.running.clear()
                if how == "error":
                    raise KeyError("mine")
                if how == "asyncio":
                    async with asyncio.timeout(0.1):
                        await tx.execute(sql("SELECT 1"))
                await tx.with_timeout(0.1).execute(sql("SELECT 1"))

        start = asyncio.get_running_loop().time()
        expected = {"error": KeyError, "asyncio": TimeoutError, "release": ConnectionError}
        with pytest.raises(expected.get(how, QueryTimeout)) as raised:
            await body()
        assert elapsed(start) < 1.5
        if how != "asyncio" and how != "release":
            assert "did not answer" in "".join(raised.value.__notes__)
        assert db.pool_stats().size == 0
        proxy.running.set()
        assert await db.execute(sql("SELECT 1 AS one")) == [{"one": 1}]


@pytest.mark.usefixtures("short_limits")
@pytest.mark.parametrize("reset", ["auto", "always"])
@pytest.mark.parametrize("left", ["SELECT 1", "BEGIN"])
async def test_a_reset_on_a_frozen_server_ends(proxy: Proxy, reset: str, left: str) -> None:
    async with await Database.connect(
        proxy.url,
        pool_size=1,
        reset_connections=reset,  # pyright: ignore[reportArgumentType]
    ) as db:
        start = asyncio.get_running_loop().time()
        async with cast(PostgresDriver, db.driver).acquire() as conn:
            await conn.execute(left, [])
            proxy.running.clear()
        assert elapsed(start) < 1.5
        assert db.pool_stats().size == 0
        proxy.running.set()
        assert await db.execute(sql("SELECT 1 AS one")) == [{"one": 1}]


async def test_a_slow_rollback_keeps_its_connection(proxy: Proxy) -> None:
    # Slower than the query timeout, but alive.
    async with await Database.connect(proxy.url, pool_size=1, query_timeout=0.2) as db:
        before = await db.execute(sql("SELECT pg_backend_pid() AS pid"))
        with pytest.raises(KeyError):
            async with db.transaction() as tx:
                await tx.execute(sql("SELECT 1"))
                proxy.running.clear()
                asyncio.get_running_loop().call_later(0.5, proxy.running.set)
                raise KeyError
        assert await db.execute(sql("SELECT pg_backend_pid() AS pid")) == before


# -- D4: a connection lost while a statement is being sent ----------------------------------


def big_rows() -> Iterator[tuple[int, str]]:
    return ((i, "x" * 200) for i in range(150_000))


@pytest.fixture
async def stuck(admin: asyncpg.Connection) -> AsyncGenerator[None]:
    """The server stops reading the rows of df_big at the 100th: the send buffer fills."""
    await admin.execute(
        "CREATE OR REPLACE FUNCTION df_wait() RETURNS trigger LANGUAGE plpgsql AS $$"
        " BEGIN IF NEW.id = 100 THEN PERFORM pg_sleep(5); END IF; RETURN NEW; END $$;"
        " CREATE TRIGGER df_wait BEFORE INSERT ON df_big FOR EACH ROW EXECUTE FUNCTION df_wait()"
    )
    yield
    await admin.execute("DROP TRIGGER df_wait ON df_big; DROP FUNCTION df_wait()")


@pytest.mark.usefixtures("stuck", "short_limits")
@pytest.mark.parametrize("end", ["kill", "cancel", "two cancels", "timeout"])
@pytest.mark.parametrize("name", ["copy_into", "executemany"])
async def test_a_statement_stuck_in_sending_can_end(
    admin: asyncpg.Connection, pg_url: str, name: str, end: str
) -> None:
    # D4: asyncpg waits for room in the send buffer for ever once the connection is lost,
    # and its executemany() ignored a cancel there.
    async with await Database.connect(with_app(pg_url), schema=TABLES, pool_size=1) as db:
        session = db.with_timeout(0.6) if end == "timeout" else db

        async def send() -> None:
            if name == "copy_into":
                await session.copy_into(Big, ({"id": i, "body": b} for i, b in big_rows()))
            else:
                await session.executemany(sql("INSERT INTO df_big VALUES ($1, $2)"), [*big_rows()])

        task = asyncio.create_task(send())
        if end != "timeout":
            await asyncio.sleep(0.6)
        if end == "kill":
            await kill(admin, "COPY%" if name == "copy_into" else "INSERT INTO df_big%")
        elif end != "timeout":
            task.cancel()
            if end == "two cancels":
                await asyncio.sleep(0)
                task.cancel()
        done, _ = await asyncio.wait([task], timeout=4)
        assert done, "stuck"
        if "cancel" in end:
            assert task.cancelled()
        else:
            error = task.exception()
            assert isinstance(error, ConnectionError if end == "kill" else QueryTimeout), error
        assert await db.select().from_(Big) == []


async def test_a_terminated_connection_is_a_mizzle_error(pg_url: str) -> None:
    # asyncpg raises a bare AttributeError ("'NoneType' object has no attribute ...").
    async with await Database.connect(with_app(pg_url), pool_size=1) as db:
        with pytest.raises(ConnectionError):
            async with db.transaction() as tx:
                await tx.execute(sql("SELECT 1"))
                assert tx._conn is not None
                cast(PostgresConnection, tx._conn)._conn.terminate()
                await tx.execute(sql("SELECT 1"))
        assert await db.execute(sql("SELECT 1 AS one")) == [{"one": 1}]


# -- D5: one pool, a schema per tenant ------------------------------------------------------


class DfStatus(enum.StrEnum):
    X = "x"
    Y = "y"


@final
class Items(Table, name="df_items"):
    id = integer().primary_key()
    status = pg_enum(DfStatus)


@asynccontextmanager
async def tenants(admin: asyncpg.Connection) -> AsyncGenerator[None]:
    names = ("df_ta", "df_tb")
    for name in names:
        await admin.execute(
            f"DROP SCHEMA IF EXISTS {name} CASCADE; CREATE SCHEMA {name};"
            f" CREATE TYPE {name}.df_status AS ENUM ('x', 'y');"
            f" CREATE TABLE {name}.df_items (id integer PRIMARY KEY, status {name}.df_status);"
            f" INSERT INTO {name}.df_items VALUES (1, 'x')"
        )
    try:
        yield
    finally:
        for name in names:
            await admin.execute(f"DROP SCHEMA {name} CASCADE")


@pytest.mark.parametrize("cache", [100, 0])
async def test_an_enum_of_the_same_name_in_two_schemas(
    admin: asyncpg.Connection, pg_url: str, cache: int
) -> None:
    # D5: asyncpg caches a statement by its text, with the types of the first schema. A cast
    # failed on every try, until the app restarted.
    queries: list[Callable[[Database], Awaitable[object]]] = [
        lambda tx: tx.select().from_(Items),
        lambda tx: tx.select(Items.id).from_(Items).where(eq(Items.status, DfStatus.X)),
        lambda tx: tx.execute(sql("SELECT {}::df_status::text AS s", DfStatus.X)),
        lambda tx: tx.update(Items).set(status=DfStatus.Y).where(eq(Items.id, 1)),
    ]
    async with (
        tenants(admin),
        await Database.connect(
            with_app(pg_url), schema=[Items], pool_size=1, statement_cache_size=cache
        ) as db,
    ):
        for query in queries:
            for schema in ("df_ta", "df_tb", "df_ta", "df_tb"):
                errors = 0
                while True:
                    try:
                        async with db.transaction() as tx:
                            await tx.execute(sql(f"SET LOCAL search_path = {schema}"))
                            await query(cast(Database, tx))
                        break
                    except DatabaseError:
                        errors += 1
                        assert errors <= (1 if cache else 0), "the next try must work"


# -- D2, D6, D7: errors and URLs ------------------------------------------------------------


async def test_every_error_names_what_the_server_names(
    admin: asyncpg.Connection, pg_url: str
) -> None:
    # D2: only unique, foreign key, check and not-null violations had these.
    await admin.execute(
        "CREATE TABLE df_ranges (r int4range, CONSTRAINT df_ranges_excl EXCLUDE USING gist"
        " (r WITH &&)); INSERT INTO df_ranges VALUES ('[1,5)')"
    )
    try:
        async with await Database.connect(with_app(pg_url)) as db:
            with pytest.raises(DatabaseError) as overlap:
                await db.execute(sql("INSERT INTO df_ranges VALUES ('[2,3)')"))
            with pytest.raises(DatabaseError) as raised:
                await db.execute(
                    sql(
                        "DO $$ BEGIN RAISE EXCEPTION 'no' USING ERRCODE = 'P0999',"
                        " CONSTRAINT = 'c', TABLE = 't', COLUMN = 'k'; END $$"
                    )
                )
    finally:
        await admin.execute("DROP TABLE df_ranges")
    assert (overlap.value.constraint, overlap.value.table) == ("df_ranges_excl", "df_ranges")
    error = raised.value
    assert (error.constraint, error.table, error.column) == ("c", "t", "k")


async def test_a_list_of_hosts_connects(pg_url: str) -> None:
    parts = urlsplit(pg_url)
    login, _, host = parts.netloc.rpartition("@")
    for hosts in (f"{host},127.0.0.1:1", f"127.0.0.1:1,{host}", f"[::1]:1,{host}"):
        url = parts._replace(netloc="").geturl().replace("//", f"//{login}@{hosts}", 1)
        if "//" not in url:  # urlunsplit() drops an empty netloc
            url = f"{parts.scheme}://{login}@{hosts}{parts.path}"
        url += "?target_session_attrs=any&connect_timeout=5&keepalives=1"
        async with await Database.connect(url) as db:
            assert await db.execute(sql("SELECT 1 AS one")) == [{"one": 1}]


async def test_an_unknown_setting_is_not_retried(pg_url: str) -> None:
    with pytest.raises(ConnectionError, match="df_nope") as bad:
        await Database.connect(f"{with_app(pg_url)}&df_nope=1", connect_retries=5)
    assert not bad.value.retryable


async def test_special_characters_in_the_login_and_database(
    admin: asyncpg.Connection, pg_url: str
) -> None:
    user, password, name = "df_u@s:/?#%", "p@ss:w/o?r#d% é+&='\"", "df db/é?#"
    quoted = password.replace("'", "''")
    await admin.execute(f"CREATE ROLE \"{user}\" LOGIN PASSWORD '{quoted}'")
    await admin.execute(f'CREATE DATABASE "{name}"')
    try:
        parts = urlsplit(pg_url)
        login = f"{quote(user, safe='')}:{quote(password, safe='')}"
        host = parts.netloc.rpartition("@")[2]
        url = f"postgresql://{login}@{host}/{quote(name, safe='')}"
        async with await Database.connect(url) as db:
            got = await db.execute(sql("SELECT current_user::text AS u, current_database() AS d"))
        assert got == [{"u": user, "d": name}]
    finally:
        await admin.execute(f'DROP DATABASE "{name}"')
        await admin.execute(f'DROP ROLE "{user}"')


# -- D8: another event loop -----------------------------------------------------------------


def test_another_event_loop_is_a_clear_error(pg_url: str) -> None:
    # D8: "attached to a different loop", then the slot was lost and close() never returned.
    db = asyncio.run(Database.connect(with_app(pg_url), pool_size=1, acquire_timeout=2))

    async def use() -> None:
        for _ in range(3):
            with pytest.raises(ConnectionError, match="another event loop"):
                await db.execute(sql("SELECT 1"))
        assert db.pool_stats().in_use == 0
        await asyncio.wait_for(db.close(), 2)
        assert driver.stats().size == 0

    driver = db.driver
    asyncio.run(use())


async def test_a_running_loop_keeps_its_connections(pg_url: str) -> None:
    async with await Database.connect(with_app(pg_url), pool_size=1) as db:
        errors: list[BaseException] = []

        async def use() -> None:
            for call in (db.execute(sql("SELECT 1")), db.driver.close()):
                try:
                    await call
                except ConnectionError as exc:
                    errors.append(exc)

        thread = threading.Thread(target=lambda: asyncio.run(use()))
        thread.start()
        await asyncio.to_thread(thread.join)
        assert ["another event loop" in str(e) for e in errors] == [True, True]
        assert await db.execute(sql("SELECT 1 AS one")) == [{"one": 1}]


async def test_a_pool_that_opened_nothing_works_in_the_next_loop(pg_url: str) -> None:
    def other() -> list[dict[str, object]]:
        db = asyncio.run(Database.connect(with_app(pg_url), pool_min_size=0))

        async def use() -> list[dict[str, object]]:
            async with db:
                return await db.execute(sql("SELECT 1 AS one"))

        return asyncio.run(use())

    assert await asyncio.to_thread(other) == [{"one": 1}]


# -- Scenarios that worked already ----------------------------------------------------------


async def test_concurrent_queries_get_their_own_results(pg_url: str) -> None:
    # As behind a pooler: no statement cache, far more queries than connections.
    async with await Database.connect(with_app(pg_url), pool_size=3, statement_cache_size=0) as db:

        async def one(i: int) -> None:
            if i % 3 == 0:
                rows = await db.execute(sql(f"SELECT {{}}::int AS a{i}", i))
                assert rows == [{f"a{i}": i}]
            elif i % 3 == 1:
                rows = await db.execute(sql(f"SELECT {{}}::text AS b{i}, {i} AS n", f"t{i}"))
                assert rows == [{f"b{i}": f"t{i}", "n": i}]
            else:
                rows = await db.execute(sql("SELECT generate_series(1, {}::int) AS g", i % 7))
                assert rows == [{"g": g} for g in range(1, i % 7 + 1)]

        await asyncio.gather(*(one(i) for i in range(300)))


async def test_random_cancels_leave_a_clean_pool(admin: asyncpg.Connection, pg_url: str) -> None:
    rng = random.Random(7)
    async with await Database.connect(with_app(pg_url), schema=TABLES, pool_size=4) as db:

        async def work(i: int) -> None:
            match i % 5:
                case 0:
                    assert len(await db.select().from_(Rows)) == 20
                case 1:
                    async with db.transaction() as tx:
                        await tx.update(Rows).set(n=Rows.n + 1).where(eq(Rows.id, 1))
                        await asyncio.sleep(0.002)
                        raise RuntimeError
                case 2:
                    async with db.transaction() as tx, tx.transaction() as sp:
                        await sp.select().from_(Rows)
                case 3:
                    async for _ in db.select().from_(Rows).stream(5):
                        await asyncio.sleep(0)
                case _:
                    await db.execute(sql("SELECT pg_sleep(0.003)"))

        tasks = [asyncio.create_task(work(i)) for i in range(400)]
        for task in tasks:
            if rng.random() < 0.6:
                asyncio.get_running_loop().call_later(rng.random() * 0.4, task.cancel)
        results = await asyncio.gather(*tasks, return_exceptions=True)
        kinds = {type(r) for r in results}
        assert kinds <= {type(None), asyncio.CancelledError, RuntimeError}, kinds
        async with asyncio.timeout(5):
            while db.pool_stats().in_use:
                await asyncio.sleep(0.01)
        assert await db.select(Rows.n).from_(Rows).where(eq(Rows.id, 1)) == [(0,)]
        assert await backends(admin) <= 4
        assert await backends(admin, "state <> 'idle'") == 0


async def test_a_deferred_foreign_key_fails_at_commit(
    admin: asyncpg.Connection, pg_url: str
) -> None:
    ran: list[str] = []

    async def committed() -> None:
        ran.append("commit")

    async def rolled_back() -> None:
        ran.append("rollback")

    async with await Database.connect(with_app(pg_url), pool_size=1) as db:
        with pytest.raises(ForeignKeyViolation) as bad:
            async with db.transaction(after_commit=committed, after_rollback=rolled_back) as tx:
                await tx.execute(sql("INSERT INTO df_child VALUES (1, 12345)"))
        assert (bad.value.constraint, bad.value.table) == ("df_child_fk", "df_child")
        assert ran == ["rollback"] and db.pool_stats().in_use == 0
    assert await admin.fetchval("SELECT count(*) FROM df_child") == 0


async def test_a_savepoint_timeout_keeps_the_outer_transaction(
    pg_url: str, admin: asyncpg.Connection
) -> None:
    async with (
        await Database.connect(with_app(pg_url), schema=TABLES, pool_size=1) as db,
        db.transaction() as tx,
    ):
        await tx.insert(Rows).values(id=100, n=1)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.1), tx.transaction() as sp:
                await sp.insert(Rows).values(id=101, n=1)
                await sp.execute(sql("SELECT pg_sleep(5)"))
        await tx.insert(Rows).values(id=102, n=1)
    ids = await admin.fetch("SELECT id FROM df_rows WHERE id >= 100 ORDER BY id")
    assert [row["id"] for row in ids] == [100, 102]
