"""How COPY, executemany() and connecting end when something stops them half way."""

import asyncio
import gc
import os
import shutil
import socket
import ssl
import subprocess
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from contextlib import suppress
from contextvars import ContextVar
from io import BytesIO
from pathlib import Path
from typing import cast, override
from urllib.parse import urlsplit

import asyncpg
import pytest

from mizzle import (
    CheckViolation,
    ConnectionError,
    Database,
    DatabaseError,
    QueryError,
    QueryTimeout,
    Reconnected,
    Table,
    sql,
)
from mizzle.db import Session
from mizzle.dialects.base import Connection
from mizzle.dialects.postgres import driver as driver_module
from mizzle.pg import integer, text
from tests.integration.test_driver_failures import APP, Proxy, elapsed, proxy, short_limits

__all__ = ["proxy", "short_limits"]  # fixtures


class Rows(Table, name="de_rows"):
    id = integer()
    body = text()


@pytest.fixture
async def admin(pg_url: str) -> AsyncGenerator[asyncpg.Connection]:
    conn = await asyncpg.connect(pg_url)
    await conn.execute(
        "DROP TABLE IF EXISTS de_rows; CREATE TABLE de_rows (id int CHECK (id <> 5), body text);"
        "CREATE OR REPLACE FUNCTION de_wait() RETURNS trigger LANGUAGE plpgsql AS $$"
        " BEGIN IF NEW.id = 100 THEN PERFORM pg_sleep(8); END IF; RETURN NEW; END $$;"
        "CREATE TRIGGER de_wait BEFORE INSERT ON de_rows FOR EACH ROW EXECUTE FUNCTION de_wait()"
    )
    yield conn
    await conn.execute("DROP TABLE de_rows; DROP FUNCTION de_wait()")
    await conn.close()


@pytest.fixture
def link(proxy: Proxy) -> Proxy:
    proxy.url = proxy.url.replace(APP, "mizzle_endings")  # those tests count their backends
    return proxy


@pytest.fixture
async def db(admin: asyncpg.Connection, pg_url: str) -> AsyncGenerator[Database]:
    del admin
    async with await Database.connect(pg_url, schema=[Rows], pool_size=1) as database:
        yield database


async def pid(session: Session) -> object:
    return await session.execute(sql("SELECT pg_backend_pid() AS pid"))


async def give_way(_: bytes) -> None:
    await asyncio.sleep(0)


MANY = sql("SELECT g, repeat('x', 200) FROM generate_series(1, 200000) g")


def big(start: int, fail_at: int | None = None) -> Iterator[dict[str, object]]:
    """Far more than the send buffers hold."""
    for i in range(start, 100_000):
        if i == fail_at:
            raise OSError("no such file") from KeyError("mine")
        yield {"id": i, "body": "x" * 300}


# -- COPY TO ------------------------------------------------------------------------------


@pytest.mark.parametrize("nested", [False, True])
async def test_a_copy_to_cancelled_at_any_moment_keeps_the_connection(
    db: Database, nested: bool
) -> None:
    # Cancelled with its next chunk already there, asyncpg sent no cancel: the connection
    # went back to the pool, or to the outer transaction, in the middle of the COPY.
    before = await pid(db)
    for i in range(300):
        after = (i % 60) * 0.0003
        if nested:
            async with db.transaction() as tx:
                await tx.insert(Rows).values(id=1000 + i, body="outer")
                try:
                    async with tx.transaction() as sp, asyncio.timeout(after):
                        await sp.copy_to(MANY, give_way)
                except TimeoutError:
                    pass
                assert await pid(tx) == before
        else:
            task = asyncio.create_task(db.copy_to(MANY, give_way))
            await asyncio.sleep(after)
            task.cancel()
            await asyncio.wait([task])
            assert await pid(db) == before
    assert len(await db.select().from_(Rows)) == (300 if nested else 0)


@pytest.mark.parametrize("rows", [1, 1000, 200_000])
async def test_a_copy_to_that_times_out_keeps_the_transaction(db: Database, rows: int) -> None:
    # Once the server had sent everything, asyncpg's timeout waited 5 s for an answer that
    # never came, and the transaction was lost.
    async def slow(_: bytes) -> None:
        await asyncio.sleep(0.5)

    start = asyncio.get_running_loop().time()
    async with db.transaction() as tx:
        before = await pid(tx)
        for output in (slow, BytesIO()):
            for limit in (0.003, 0.7):
                source = sql(f"SELECT repeat('x', 9) FROM generate_series(1, {rows})")
                try:
                    async with tx.transaction() as sp:
                        await sp.with_timeout(limit).copy_to(source, output)
                except QueryTimeout:
                    pass
                assert await pid(tx) == before
    assert elapsed(start) < 4


async def test_the_output_may_take_its_time_to_clean_up(db: Database) -> None:
    ended: list[str] = []

    async def output(_: bytes) -> None:
        try:
            await asyncio.sleep(10)
        finally:
            await asyncio.sleep(1.3)  # longer than the wait for the server
            ended.append("clean")

    before = await pid(db)
    with pytest.raises(QueryTimeout):
        await db.with_timeout(0.1).copy_to(MANY, output)
    assert ended == ["clean"]
    assert await pid(db) == before


seen: ContextVar[int] = ContextVar("seen", default=0)


async def test_the_output_runs_in_the_callers_task(db: Database, pg_url: str) -> None:
    # In a task of its own, the caller's savepoint was refused and the ContextVar was lost.
    async def output(chunk: bytes) -> None:
        seen.set(seen.get() + 1)
        await sp.insert(Rows).values(id=seen.get(), body=chunk.decode())

    async with (
        await Database.connect(pg_url) as source,
        db.transaction() as tx,
        tx.transaction() as sp,
    ):
        await source.copy_to(sql("SELECT 'a'"), output)
    assert seen.get() == 1
    assert [(row.id, row.body) for row in await db.select().from_(Rows)] == [(1, "a\n")]


@pytest.mark.parametrize("nested", [False, True])
async def test_the_output_cannot_use_the_transaction_of_the_copy(
    db: Database, nested: bool
) -> None:
    async def output(_: bytes) -> None:
        await tx.execute(sql("SELECT 1"))  # waited for the COPY, which waited for it

    async with asyncio.timeout(10), db.transaction() as tx:
        with pytest.raises(QueryError, match="its output cannot run statements"):
            if nested:
                async with tx.transaction() as sp:
                    await sp.copy_to(sql("SELECT 1"), output)
            else:
                await tx.copy_to(sql("SELECT 1"), output)
        assert await tx.execute(sql("SELECT 1 AS one")) == [{"one": 1}]


async def test_an_output_that_catches_the_cancel_does_not_undo_it(db: Database) -> None:
    async def output(_: bytes) -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            caught.append(1)

    async def limited(_: bytes) -> None:
        with suppress(TimeoutError):
            async with asyncio.timeout(0):
                await asyncio.sleep(10)

    caught: list[int] = []
    before = await pid(db)
    with pytest.raises(QueryTimeout):
        await db.with_timeout(0.1).copy_to(MANY, output)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            await db.copy_to(MANY, output)
    assert caught == [1, 1]
    assert await db.copy_to(sql("SELECT 1"), limited) == 1  # its own timeout is no cancel
    assert await pid(db) == before


async def test_a_copy_to_that_fails_as_it_is_cancelled_is_not_logged(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    # asyncio logged the server's error, which quotes the value.
    copy = asyncpg.Connection.copy_from_query

    async def fails(conn: asyncpg.Connection, query: str, **options: object) -> str:
        try:
            return await cast(Callable[..., Awaitable[str]], copy)(conn, query, **options)
        finally:
            tasks[0].cancel()

    monkeypatch.setattr(asyncpg.Connection, "copy_from_query", fails)
    logged: list[object] = []
    asyncio.get_running_loop().set_exception_handler(lambda _, context: logged.append(context))
    tasks = [asyncio.create_task(db.copy_to(sql("SELECT {}::text::int", "s3cret"), give_way))]
    await asyncio.wait(tasks)
    assert tasks.pop().cancelled()
    gc.collect()  # asyncio logs an error nobody read once its task is gone
    assert logged == []


async def test_an_error_of_close_hides_no_other(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Full(BytesIO):
        @override
        def close(self) -> None:
            if not self.closed:
                super().close()
                raise OSError("disk full")

    def opened(*_: object) -> BytesIO:
        return Full()

    monkeypatch.setattr(driver_module, "open", opened, raising=False)
    with pytest.raises(OSError, match="disk full"):
        await db.copy_to(sql("SELECT 1"), "x")
    with pytest.raises(DatabaseError, match="DivisionByZero"):
        await db.copy_to(sql("SELECT 1/0"), "x")
    with pytest.raises(QueryTimeout):
        await db.with_timeout(0.2).copy_to(sql("SELECT pg_sleep(8)"), "x")
    task = asyncio.create_task(db.copy_to(sql("SELECT pg_sleep(8)"), "x"))
    await asyncio.sleep(0.2)
    task.cancel()
    await asyncio.wait([task])
    assert task.cancelled()


@pytest.mark.usefixtures("short_limits")
@pytest.mark.parametrize("nested", [False, True])
async def test_a_copy_to_on_a_frozen_server_ends(link: Proxy, nested: bool) -> None:
    async def freeze(_: bytes) -> None:
        link.running.clear()

    async with await Database.connect(link.url, pool_size=1) as db:
        start = asyncio.get_running_loop().time()
        with pytest.raises(QueryTimeout):
            if nested:
                async with db.transaction() as tx:
                    await tx.with_timeout(0.3).copy_to(MANY, freeze)
            else:
                await db.with_timeout(0.3).copy_to(MANY, freeze)
        assert elapsed(start) < 3
        link.running.set()
        assert await db.execute(sql("SELECT 1 AS one")) == [{"one": 1}]


# -- COPY FROM and executemany() ------------------------------------------------------------

SENDS: dict[str, Callable[[Session], Awaitable[object]]] = {
    "copy_into": lambda s: s.copy_into(Rows, big(6)),
    "executemany": lambda s: s.executemany(
        sql("INSERT INTO de_rows VALUES ($1, $2)"), [(i, "x" * 300) for i in range(6, 100_000)]
    ),
}


@pytest.mark.parametrize("how", ["cancel", "timeout"])
@pytest.mark.parametrize("name", SENDS)
async def test_a_stopped_send_keeps_the_outer_transaction(
    db: Database, name: str, how: str
) -> None:
    # A cancelled executemany() never told the server that no more rows come: the connection
    # was closed after 5 s, and the transaction with it.
    async with db.transaction() as tx:
        before = await pid(tx)
        await tx.insert(Rows).values(id=1, body="outer")
        with pytest.raises(TimeoutError if how == "cancel" else QueryTimeout):
            async with asyncio.timeout(0.5 if how == "cancel" else None), tx.transaction() as sp:
                await SENDS[name](sp.with_timeout(0.5) if how == "timeout" else sp)
        assert await pid(tx) == before
    assert [row.id for row in await db.select().from_(Rows)] == [1]


async def test_copy_into_reads_its_rows_in_the_callers_context(db: Database) -> None:
    def rows() -> Iterator[dict[str, object]]:
        for i in range(6, 9):
            seen.set(i)
            yield {"id": i, "body": "x"}

    await db.copy_into(Rows, rows())
    assert seen.get() == 8


async def test_rows_that_fail_after_the_server_refused_one(db: Database) -> None:
    # asyncpg waited 5 s for an answer it already had, and the transaction was lost.
    async with db.transaction() as tx:
        before = await pid(tx)
        with pytest.raises(OSError, match="no such file") as raised:
            async with tx.transaction() as sp:
                await sp.copy_into(Rows, big(5, fail_at=60_000))
        assert isinstance(raised.value.__cause__, KeyError)  # the user's own: it was cleared
        assert await pid(tx) == before
    with pytest.raises(CheckViolation):
        await db.copy_into(Rows, big(5, fail_at=None))


@pytest.mark.usefixtures("short_limits")
async def test_copy_into_on_a_frozen_server_times_out(
    admin: asyncpg.Connection, link: Proxy
) -> None:
    # It was a ConnectionError, 5 s after the limit.
    del admin
    async with await Database.connect(link.url, schema=[Rows], pool_size=1) as db:

        def rows() -> Iterator[dict[str, object]]:
            for row in big(200):
                if row["id"] == 5000:
                    link.running.clear()
                yield row

        start = asyncio.get_running_loop().time()
        with pytest.raises(QueryTimeout):
            await db.with_timeout(0.5).copy_into(Rows, rows())
        assert elapsed(start) < 3


@pytest.mark.parametrize("many", [False, True])
async def test_copy_into_says_why_the_server_ended_it(
    db: Database, admin: asyncpg.Connection, pg_url: str, many: bool
) -> None:
    async def end() -> None:
        async with asyncio.timeout(5):
            while not await admin.fetchval(
                "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity WHERE datname ="
                " current_database() AND query ILIKE 'COPY %de_rows%'"
                " AND state = 'active' AND wait_event = 'PgSleep'"
            ):
                await asyncio.sleep(0.05)

    def rows() -> Iterator[dict[str, object]]:
        return big(6) if many else ({"id": i, "body": "x"} for i in range(6, 130))

    def check(error: BaseException, reason: str) -> None:
        # The network can lose the reason when the server closes with rows unread: asyncpg then
        # has its own words for it. Ours, in their place, hid a reason that had arrived.
        assert reason in str(error) or many
        assert driver_module._LOST not in str(error)

    async with asyncio.TaskGroup() as group:
        group.create_task(end())
        with pytest.raises(ConnectionError) as ended:
            await db.copy_into(Rows, rows())
    check(ended.value, "administrator command")
    if admin.get_server_version().major < 17:
        return
    async with await Database.connect(
        pg_url, schema=[Rows], pool_size=1, server_settings={"transaction_timeout": "400"}
    ) as limited:
        # A ConnectionError hid the reason, so a retry looked right.
        with pytest.raises((QueryTimeout, ConnectionError) if many else QueryTimeout) as late:
            await limited.copy_into(Rows, rows())
    check(late.value, "transaction timeout")


async def test_a_failed_rollback_keeps_the_cause_of_the_error(db: Database) -> None:
    cause = KeyError("mine")
    with pytest.raises(RuntimeError) as raised:
        async with db.transaction() as tx:
            await tx.execute(sql("SELECT 1"))
            cast(driver_module.PostgresConnection, tx._conn)._conn.terminate()
            raise RuntimeError from cause
    assert raised.value.__cause__ is cause


# -- connecting -----------------------------------------------------------------------------


def with_hosts(url: str, first: str) -> str:
    parts = urlsplit(url)
    login, _, host = parts.netloc.rpartition("@")
    return f"{parts.scheme}://{login}@{first},{host}{parts.path}"


@pytest.mark.parametrize("attrs", ["any", "primary", "prefer-standby"])
async def test_a_host_that_does_not_answer_leaves_time_for_the_next(
    pg_url: str, attrs: str
) -> None:
    tries: list[asyncio.StreamWriter] = []

    async def silent(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        tries.append(writer)  # never answers

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = cast(int, server.sockets[0].getsockname()[1])
    url = f"{with_hosts(pg_url, f'127.0.0.1:{port}')}?target_session_attrs={attrs}"
    try:
        async with await Database.connect(url, connect_timeout=3) as db:
            assert await db.execute(sql("SELECT 1 AS one")) == [{"one": 1}]
    finally:
        server.close()
        for writer in tries:
            writer.close()
    assert len(tries) == 1  # "prefer-standby" tried it again, and waited twice


async def test_no_host_fits(pg_url: str) -> None:
    url = f"{with_hosts(pg_url, '127.0.0.1:1')}?target_session_attrs=standby"
    with pytest.raises(ConnectionError, match="could not connect"):
        await Database.connect(url)
    url = with_hosts(pg_url, "127.0.0.1:1").replace("//", "//nobody_", 1)
    with pytest.raises(ConnectionError, match="nobody_") as refused:  # the same everywhere
        await Database.connect(url)
    assert not refused.value.retryable


@pytest.mark.parametrize("hosts", [1, 2])
async def test_no_host_has_the_wanted_attributes(pg_url: str, hosts: int) -> None:
    # During a failover: asyncpg's own error came through, and nothing tried again.
    host = urlsplit(pg_url).netloc.rpartition("@")[2]
    url = f"{with_hosts(pg_url, host) if hosts == 2 else pg_url}?target_session_attrs=standby"
    with pytest.raises(ConnectionError, match="could not connect") as raised:
        await Database.connect(url)
    assert raised.value.retryable
    async with await Database.connect(pg_url, replicas=[url], pool_min_size=0) as db:
        assert await db.fetch(db.compile(sql("SELECT 1 AS one")), read_only=True)
        with pytest.raises(ConnectionError, match="could not connect"):
            async with db.listen("c", url=url):
                pass


async def test_a_hook_that_is_too_slow_ends_in_the_server_too(
    db: Database, pg_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(driver_module, "_HOOK_TIMEOUT", 0.3)

    async def hook(conn: Connection) -> None:
        await conn.execute("SELECT pg_sleep(5) /* slow hook */", [])

    with pytest.raises(ConnectionError, match="on_connect hook did not finish"):
        await Database.connect(pg_url, on_connect=hook)
    left = "SELECT 1 FROM pg_stat_activity WHERE query LIKE 'SELECT pg_sleep(5) /* slow%'"
    rows: object = None
    for _ in range(20):  # the server ends the session a moment later
        if not (rows := await db.execute(sql(left))):
            break
        await asyncio.sleep(0.05)
    assert rows == []


@pytest.mark.parametrize("where", ["connect", "listen"])
async def test_a_hook_on_a_frozen_server_ends(
    link: Proxy, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    monkeypatch.setattr(driver_module, "_HOOK_TIMEOUT", 0.4)
    frozen = where == "connect"

    async def hook(conn: Connection) -> None:
        if frozen:
            link.running.clear()
        await conn.execute("SELECT 1", [])

    async def use() -> None:
        nonlocal frozen
        async with await Database.connect(link.url, on_connect=hook) as db:
            frozen = True
            async with db.listen("c"):
                pass

    async with asyncio.timeout(10):
        with pytest.raises(ConnectionError, match="on_connect hook did not finish"):
            await use()


async def test_a_slow_hook_may_take_longer_than_connect_timeout(pg_url: str) -> None:
    async def hook(conn: Connection) -> None:
        await conn.execute("SELECT pg_sleep(1)", [])

    async with await Database.connect(pg_url, on_connect=hook, connect_timeout=0.9) as db:
        assert await db.execute(sql("SELECT 1 AS one")) == [{"one": 1}]


async def test_listen_on_a_frozen_server_ends(link: Proxy) -> None:
    async def hook(_: Connection) -> None:
        if listening:
            link.running.clear()

    listening = False
    async with await Database.connect(link.url, on_connect=hook, connect_timeout=1) as db:
        listening = True
        async with asyncio.timeout(10):
            with pytest.raises(ConnectionError, match="LISTEN") as raised:
                async with db.listen("c"):
                    pass
        assert raised.value.retryable  # so a reconnect tries again
        link.running.set()


async def test_close_in_the_wrong_loop_changes_nothing(pg_url: str) -> None:
    # The database lost its pools: it could not be used or closed any more.
    db = await Database.connect(pg_url, replicas=[pg_url], pool_size=1)

    def other() -> None:
        with pytest.raises(ConnectionError, match="another event loop"):
            asyncio.run(db.close())

    await asyncio.to_thread(other)
    drivers = [db.driver, *db._replicas]
    assert await db.execute(sql("SELECT 1 AS one")) == [{"one": 1}]
    await db.close()
    assert [driver.stats().size for driver in drivers] == [0, 0]


# -- TLS ------------------------------------------------------------------------------------


@pytest.fixture
def certificate(tmp_path: Path) -> Path:
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("needs the openssl command")
    subprocess.run(
        f"{openssl} req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=localhost"
        " -addext subjectAltName=DNS:localhost -keyout key -out crt".split(),
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    return tmp_path / "crt"


async def test_the_system_trust_store(
    pg_url: str, certificate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parts = urlsplit(pg_url)
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(certificate, certificate.with_name("key"))
    link = Proxy()

    async def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readexactly(8)  # SSLRequest
        writer.write(b"S")
        try:
            await writer.start_tls(context)
        except OSError:  # the client refused the certificate
            writer.close()
            return
        up_reader, up_writer = await asyncio.open_connection(parts.hostname, parts.port or 5432)
        for ends in ((reader, up_writer), (up_reader, writer)):
            link.tasks.add(asyncio.create_task(link.pump(*ends)))

    server = await asyncio.start_server(connected, "localhost", 0, family=socket.AF_INET)
    port = cast(int, server.sockets[0].getsockname()[1])
    login = parts.netloc.rpartition("@")[0]
    url = f"{parts.scheme}://{login}@localhost:{port}{parts.path}?sslrootcert="
    for name in ("PGSSLMODE", "PGSSLROOTCERT"):
        monkeypatch.delenv(name, raising=False)
    try:
        with pytest.raises(ConnectionError, match="CERTIFICATE_VERIFY_FAILED"):
            await Database.connect(url + "system")
        monkeypatch.setenv("SSL_CERT_FILE", str(certificate))  # OpenSSL's: the system's store
        for tail in ("system", "system&sslmode=verify-full", f"{certificate}&sslmode=verify-ca"):
            async with await Database.connect(url + tail) as db:
                assert await db.execute(sql("SELECT 1 AS one")) == [{"one": 1}]
        with pytest.raises(ConnectionError, match=r"not valid for|mismatch"):  # the name is checked
            await Database.connect(url.replace("@localhost", "@127.0.0.1") + "system")
    finally:
        server.close()
        for task in link.tasks:
            task.cancel()


async def test_a_listener_read_with_short_timeouts_notices_a_dead_network(link: Proxy) -> None:
    async with (
        await Database.connect(link.url) as db,
        db.listen("polled", keepalive=0.5) as events,
    ):
        for task in link.tasks:  # its connection goes silent; new ones work
            task.cancel()
        async with asyncio.timeout(10):
            while True:
                try:
                    async with asyncio.timeout(0.1):
                        event = await anext(events)
                    break
                except TimeoutError:
                    pass
        assert isinstance(event, Reconnected)


async def test_a_copy_to_a_file_that_hangs_keeps_its_timeout(db: Database, tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    reader = await asyncio.to_thread(os.open, fifo, os.O_RDONLY | os.O_NONBLOCK)
    began = time.monotonic()
    try:
        with pytest.raises(QueryTimeout):
            await db.with_timeout(0.3).copy_to(MANY, fifo)
        assert time.monotonic() - began < 3
    finally:
        os.close(reader)  # ends the write that hangs


async def test_a_copy_to_output_cannot_use_its_transaction_in_a_child_task(db: Database) -> None:
    async with asyncio.timeout(5), db.transaction() as tx:

        async def output(_: bytes) -> None:
            await asyncio.gather(tx.execute(sql("SELECT 1")))

        with pytest.raises(QueryError, match="still running"):
            await tx.copy_to(sql("SELECT 1"), output)
        assert await tx.execute(sql("SELECT 1 AS one")) == [{"one": 1}]


async def test_a_nested_copy_to_output_cannot_use_the_outer_transaction(pg_url: str) -> None:
    async with (
        asyncio.timeout(5),
        await Database.connect(pg_url, pool_size=2) as db,
        db.transaction() as tx,
    ):

        async def inner(_: bytes) -> None:
            await tx.execute(sql("SELECT 1"))

        async def outer(_: bytes) -> None:
            await db.copy_to(sql("SELECT 1"), inner)

        with pytest.raises(QueryError, match="still running"):
            await tx.copy_to(sql("SELECT 1"), outer)


async def test_a_listener_closed_during_its_check_ends_the_reader(link: Proxy) -> None:
    async def read() -> str:
        try:
            await anext(events)
        except asyncio.CancelledError:
            return "cancelled"
        except Exception as exc:
            return type(exc).__name__
        return "read"

    async with await Database.connect(link.url) as db:
        async with db.listen("closing", keepalive=0.5) as events:
            for task in link.tasks:
                task.cancel()
            reader = asyncio.create_task(read())
            await asyncio.sleep(0.8)  # the check runs now
        async with asyncio.timeout(5):
            assert await reader != "cancelled"


async def test_a_listener_read_with_short_timeouts_reconnects_to_a_distant_server(
    link: Proxy,
) -> None:
    # Each short read cancelled the reconnect and the next one started it again.
    async with await Database.connect(link.url) as db, db.listen("far", keepalive=0.5) as events:
        link.late = 0.4
        for task in link.tasks:
            task.cancel()
        async with asyncio.timeout(10):
            while True:
                try:
                    async with asyncio.timeout(0.1):
                        event = await anext(events)
                    break
                except TimeoutError:
                    pass
        assert isinstance(event, Reconnected)


@pytest.mark.parametrize("how", ["transaction", "stream"])
async def test_with_timeout_covers_begin(link: Proxy, how: str) -> None:
    async with await Database.connect(link.url, pool_size=1) as db:
        await db.ping()
        link.running.clear()
        short = db.with_timeout(0.3)
        async with asyncio.timeout(5):
            with pytest.raises(QueryTimeout):
                if how == "transaction":
                    async with short.transaction():
                        pass
                else:
                    async for _ in short.select().from_(Rows).stream():
                        pass
        link.running.set()


async def test_with_timeout_covers_a_slow_commit(admin: asyncpg.Connection, pg_url: str) -> None:
    await admin.execute(
        "DROP TABLE IF EXISTS de_commit; CREATE TABLE de_commit (id integer); "
        "CREATE OR REPLACE FUNCTION de_slow() RETURNS trigger LANGUAGE plpgsql AS "
        "$$ BEGIN PERFORM pg_sleep(0.6); RETURN NULL; END $$; "
        "CREATE CONSTRAINT TRIGGER slow AFTER INSERT ON de_commit DEFERRABLE INITIALLY DEFERRED "
        "FOR EACH ROW EXECUTE FUNCTION de_slow()"
    )
    async with await Database.connect(pg_url, query_timeout=0.3) as db:
        async with db.with_timeout(20).transaction() as tx:  # was cut at the pool's 0.3 s
            await tx.execute(sql("INSERT INTO de_commit VALUES (1)"))
        assert await db.execute(sql("SELECT id FROM de_commit")) == [{"id": 1}]
    await admin.execute("DROP TABLE de_commit; DROP FUNCTION de_slow")


async def test_a_task_of_an_earlier_copy_to_may_use_the_transaction(db: Database) -> None:
    async with asyncio.timeout(5), db.transaction() as tx:
        go = asyncio.Event()
        tasks: list[asyncio.Task[object]] = []

        async def later() -> object:
            await go.wait()
            return await tx.execute(sql("SELECT 1 AS one"))

        async def first(_: bytes) -> None:
            if not tasks:
                tasks.append(asyncio.create_task(later()))

        async def second(_: bytes) -> None:
            go.set()
            await asyncio.sleep(0.05)

        await tx.copy_to(sql("SELECT 1"), first)
        await tx.copy_to(sql("SELECT 1"), second)
        assert await tasks[0] == [{"one": 1}]  # it waited for the second copy
