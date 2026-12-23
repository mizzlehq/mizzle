"""What production does to MySQL connections: load, cancels, timeouts, deadlocks, killed and
frozen connections, restarts, a replica, TLS and big data. After each test the pool holds no
leaked connection and still works.

The replica and restart tests need the servers of ``tests/infra/compose.yml``.
"""

import asyncio
import gc
import itertools
import os
import random
import tracemalloc
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import cast, final
from urllib.parse import urlsplit

import pytest

from mizzle import (
    ConnectionError,
    Database,
    DatabaseError,
    QueryError,
    QueryTimeout,
    SerializationFailure,
    Session,
    Table,
    UniqueViolation,
    asc,
    eq,
    excluded,
    like,
    many,
    one,
    sql,
    string_agg,
)
from mizzle.dialects import pool as pool_module
from mizzle.dialects.mysql import driver as driver_module
from mizzle.mysql import (
    create_all,
    integer,
    json,
    longblob,
    longtext,
    serial,
    timestamp,
    varchar,
)
from tests.integration.test_driver_failures import Proxy, elapsed
from tests.integration.test_production_env import restart

NAME = "mizzle_production"


@final
class Accounts(Table, name="accounts"):
    id = serial().primary_key()
    key = varchar(50).not_null().unique()
    value = integer().not_null()
    items = many(lambda: Items)


@final
class Items(Table, name="items"):
    id = serial().primary_key()
    account_id = integer(unsigned=False).not_null()
    body = longtext()
    blob = longblob()
    doc = json[dict[str, list[int]]]()
    at = timestamp()
    account = one(
        lambda: Accounts, fields=lambda: [Items.account_id], references=lambda: [Accounts.id]
    )


TABLES = [Accounts, Items]


def env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        pytest.skip(f"set {name} (see tests/infra/compose.yml)")
    return value


@pytest.fixture
async def admin() -> AsyncGenerator[Database]:
    async with await Database.connect(env("MIZZLE_TEST_MYSQL_URL"), pool_size=2) as db:
        await db.execute(sql(f"DROP DATABASE IF EXISTS {NAME}"))
        await db.execute(sql(f"CREATE DATABASE {NAME} CHARACTER SET utf8mb4"))
        yield db
        await db.execute(sql(f"DROP DATABASE {NAME}"))


@pytest.fixture
async def url(admin: Database) -> str:
    parts = urlsplit(env("MIZZLE_TEST_MYSQL_URL"))
    made = parts._replace(path=f"/{NAME}").geturl()
    async with await Database.connect(made, schema=TABLES) as db:
        await create_all(db)
    return made


@pytest.fixture
async def db(url: str) -> AsyncGenerator[Database]:
    async with await Database.connect(url, schema=TABLES, pool_size=4) as database:
        yield database
        assert_no_leak(database)


def assert_no_leak(db: Database) -> None:
    stats = db.pool_stats()
    assert stats.in_use == 0 and stats.idle == stats.size, "a connection was not returned"


async def healthy(db: Database) -> None:
    assert await db.execute(sql("SELECT 1 AS one")) == [{"one": 1}]
    assert_no_leak(db)


async def threads(admin: Database, where: str = "TRUE") -> list[int]:
    """The connections of the tested pool, on the server."""
    rows = await admin.execute(
        sql(
            "SELECT id AS i FROM performance_schema.processlist"
            f" WHERE db = {{}} AND command <> 'Killed' AND {where}",
            NAME,
        )
    )
    return [cast(int, r["i"]) for r in rows]


async def at_most(admin: Database, count: int) -> None:
    """The server drops a closed connection a moment later."""
    if os.environ.get("MIZZLE_MYSQL_PROXY"):  # it keeps the connections of its own pool
        return
    for _ in range(100):
        if len(await threads(admin)) <= count:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(await threads(admin))


async def kill_all(admin: Database) -> None:
    found = await threads(admin)
    assert found
    for thread in found:
        with suppress(DatabaseError):
            await admin.execute(sql(f"KILL {thread}"))
    async with asyncio.timeout(5):
        while await threads(admin):
            await asyncio.sleep(0.01)


async def fill_pool(db: Database) -> None:
    await asyncio.gather(*(db.execute(sql("SELECT SLEEP(0.05)")) for _ in range(4)))


async def total(db: Database) -> int:
    [row] = await db.execute(sql("SELECT CAST(COALESCE(SUM(value), 0) AS SIGNED) n FROM accounts"))
    return cast(int, row["n"])


# -- load, cancels and timeouts -------------------------------------------------------------


async def test_cancelled_queries_free_their_connections(db: Database, admin: Database) -> None:
    tasks = [asyncio.create_task(db.execute(sql("SELECT SLEEP(5)"))) for _ in range(8)]
    await asyncio.sleep(0.3)
    for task in tasks:
        task.cancel()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(r, asyncio.CancelledError) for r in results)
    async with asyncio.timeout(3):
        await healthy(db)
    assert await threads(admin, "info LIKE '%SLEEP(5)%'") == []


async def test_overload_queues_instead_of_failing(db: Database) -> None:
    results = await asyncio.gather(
        *(db.execute(sql("SELECT SLEEP(0.005), {} AS i", i)) for i in range(200))
    )
    assert [r[0]["i"] for r in results] == list(range(200))
    await healthy(db)


async def test_timeouts_under_load_leave_the_pool_healthy(db: Database, admin: Database) -> None:
    fast = db.with_timeout(0.1)
    results = await asyncio.gather(
        *(fast.execute(sql("SELECT SLEEP({})", 0.5 if i % 2 else 0)) for i in range(40)),
        return_exceptions=True,
    )
    assert sum(isinstance(r, QueryTimeout) for r in results) == 20
    assert all(isinstance(r, list | QueryTimeout) for r in results), results
    await healthy(db)
    await at_most(admin, 4)


WRITES: dict[str, Callable[[Database], Awaitable[object]]] = {
    "update": lambda db: (
        db.update(Accounts).set(value=sql("value + 1 + SLEEP(0.6)")).where(eq(Accounts.key, "a"))
    ),
    "raw": lambda db: db.execute(sql("UPDATE accounts SET value = value + 1 + SLEEP(0.6)")),
    # These wait for the lock of another transaction.
    "insert": lambda db: db.insert(Accounts).values(key="locked", value=1),
    "returning": lambda db: (
        db.insert(Accounts).values(key="b", value=sql("1 + SLEEP(0.6)")).returning()
    ),
    "executemany": lambda db: db.executemany(
        sql("INSERT INTO accounts (`key`, value) VALUES (?, 1 + SLEEP(0.3))"), [("b",), ("c",)]
    ),
    "transaction": lambda db: _transaction(db),
}


async def _transaction(db: Database) -> None:
    async with db.transaction() as tx:
        await tx.insert(Accounts).values(key="b", value=1)
        await tx.execute(sql("SELECT SLEEP(0.6)"))


@pytest.mark.parametrize("how", ["with_timeout", "cancel", "two cancels"])
@pytest.mark.parametrize("name", WRITES)
async def test_a_stopped_write_does_not_commit(
    url: str, admin: Database, name: str, how: str
) -> None:
    async with await Database.connect(url, schema=TABLES, pool_size=1) as db:
        await db.insert(Accounts).values(key="a", value=0)

        locked, release = asyncio.Event(), asyncio.Event()

        async def hold() -> None:
            with suppress(RuntimeError):
                async with admin.transaction() as tx:
                    await tx.execute(
                        sql(f"INSERT INTO {NAME}.accounts (`key`, value) VALUES ('locked', 1)")
                    )
                    locked.set()
                    await release.wait()
                    raise RuntimeError

        holding = asyncio.create_task(hold())
        await locked.wait()

        async def write(on: object) -> None:
            await WRITES[name](cast(Database, on))

        try:
            if how == "with_timeout":
                with pytest.raises(QueryTimeout):
                    await write(db.with_timeout(0.2))
            else:
                task = asyncio.create_task(write(db))
                await asyncio.sleep(0.2)
                task.cancel()
                if how == "two cancels":
                    await asyncio.sleep(0)
                    task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            await healthy(db)
        finally:  # else DROP DATABASE waits for this lock forever
            release.set()
            await holding
        await asyncio.sleep(0.7)
        assert await total(db) == 0
        await at_most(admin, 1)


async def test_a_cancel_at_any_step_leaves_one_whole_connection(url: str, admin: Database) -> None:
    async with await Database.connect(url, schema=TABLES, pool_size=1) as db:
        for steps in range(40):
            task = asyncio.create_task(_transaction(db))
            for _ in range(steps):
                await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await db.execute(sql("SELECT {} AS i", steps)) == [{"i": steps}]
            assert_no_leak(db)
        await at_most(admin, 1)
        assert await total(db) == 0


async def test_random_traffic_loses_no_money(db: Database, admin: Database) -> None:
    """Transfers between accounts, while tasks are cancelled, time out and lose their
    connections at random moments. The sum stays, and each read gets its own answer."""
    rng = random.Random(7)
    await db.insert(Accounts).values([{"key": f"k{i}", "value": 100} for i in range(10)])
    done = 0

    async def transfer(give: int, take: int) -> None:
        nonlocal done
        async with db.transaction() as tx:
            await tx.update(Accounts).set(value=Accounts.value - 1).where(eq(Accounts.id, give))
            await tx.update(Accounts).set(value=Accounts.value + 1).where(eq(Accounts.id, take))
        done += 1

    async def read(i: int) -> None:
        [row] = await db.execute(sql("SELECT {} AS i, SLEEP({}) AS s", i, rng.random() / 100))
        assert row["i"] == i
        rows = [r async for r in db.select().from_(Accounts).order_by(asc(Accounts.id)).stream()]
        assert [r.key for r in rows] == [f"k{i}" for i in range(10)]
        assert sum(r.value for r in rows) == 1000

    async def one_task(i: int) -> None:
        work = transfer(*rng.sample(range(1, 11), 2)) if i % 3 else read(i)
        limit = rng.choice([None, None, rng.random() / 20])
        with suppress(SerializationFailure, ConnectionError, TimeoutError):
            async with asyncio.timeout(limit):
                await work

    async def killer() -> None:
        while True:
            await asyncio.sleep(0.2)
            for thread in (await threads(admin))[:1]:
                with suppress(DatabaseError):
                    await admin.execute(sql(f"KILL {thread}"))

    killing = asyncio.create_task(killer())
    for start in range(0, 2000, 40):
        async with asyncio.TaskGroup() as tasks:
            for i in range(start, start + 40):
                tasks.create_task(one_task(i))
    killing.cancel()
    with suppress(asyncio.CancelledError):
        await killing
    assert done > 300
    assert await total(db) == 1000
    await healthy(db)
    await at_most(admin, 4)


async def test_random_nested_transactions(db: Database, admin: Database) -> None:
    """Random blocks inside blocks that fail, time out, are cancelled or go well. The table
    holds what a plain Python dict says it holds."""
    rng, names, expected = random.Random(11), itertools.count(), set[str]()

    class Undo(Exception):
        pass

    async def fill(tx: Session, depth: int, kept: set[str]) -> None:
        for _ in range(rng.randint(1, 4)):
            key = f"r{next(names)}"
            step = rng.random()
            if step < 0.45:
                await tx.insert(Accounts).values(key=key, value=1)
                kept.add(key)
            elif step < 0.55 and kept:
                gone = rng.choice(sorted(kept))
                assert await tx.delete(Accounts).where(eq(Accounts.key, gone)) == 1
                kept.remove(gone)
            elif step < 0.65:
                with suppress(UniqueViolation):  # only this statement is undone
                    rows = [{"key": key, "value": 1}, {"key": key, "value": 2}]
                    await tx.insert(Accounts).values(rows)
            elif depth < 3:
                inner = set(kept)
                with suppress(Undo):
                    async with tx.transaction() as nested:
                        await fill(nested, depth + 1, inner)
                        if rng.random() < 0.4:
                            raise Undo
                    kept.clear()
                    kept.update(inner)
            if rng.random() < 0.03:
                async with asyncio.timeout(0.01):
                    await tx.execute(sql("SELECT SLEEP(1)"))

    for _ in range(250):
        kept = set(expected)
        with suppress(Undo, TimeoutError):
            async with db.transaction() as tx:
                await fill(tx, 0, kept)
                if rng.random() < 0.3:
                    raise Undo
            expected = kept
        assert {r.key for r in await db.select().from_(Accounts)} == expected
    assert len(expected) > 50
    await healthy(db)


async def test_text_with_backslashes(url: str) -> None:
    # Whatever the server's own sql_mode is ("mysql-odd" has NO_BACKSLASH_ESCAPES).
    text = "a\\b'c\n%_"
    async with await Database.connect(url, schema=TABLES) as db:
        await db.insert(Accounts).values([{"key": k, "value": 1} for k in ("x", "y")])
        [row] = await db.select({"all": string_agg(Accounts.key, text)}).from_(Accounts)
        assert sorted(str(row["all"]).split(text)) == ["x", "y"]
        await db.insert(Accounts).values(key=text, value=1)
        found = await db.select().from_(Accounts).where(like(Accounts.key, "a\\\\b'%"))
        assert [r.key for r in found] == [text]
    with pytest.raises(QueryError, match="NO_BACKSLASH_ESCAPES"):
        await Database.connect(url, server_settings={"sql_mode": "no_backslash_escapes"})


# -- conflicts ------------------------------------------------------------------------------


@pytest.mark.parametrize("isolation", ["serializable", "for update"])
async def test_conflicts_retry_to_the_right_total(db: Database, isolation: str) -> None:
    await db.insert(Accounts).values(key="hits", value=0)

    async def increment() -> None:
        async with db.transaction("serializable" if isolation == "serializable" else None) as tx:
            query = tx.select().from_(Accounts).where(eq(Accounts.key, "hits"))
            [row] = await (query if isolation == "serializable" else query.for_update())
            await asyncio.sleep(0.001)
            await tx.update(Accounts).set(value=row.value + 1).where(eq(Accounts.id, row.id))

    await asyncio.gather(*(db.retry(increment, attempts=100, backoff=0.001) for _ in range(20)))
    assert await total(db) == 20
    await healthy(db)


async def test_a_deadlock_can_be_retried(db: Database) -> None:
    await db.insert(Accounts).values([{"key": "a", "value": 0}, {"key": "b", "value": 0}])
    both = asyncio.Barrier(2)

    async def lock(first: str, second: str) -> None:
        async with db.transaction() as tx:
            await tx.update(Accounts).set(value=1).where(eq(Accounts.key, first))
            await both.wait()
            await tx.update(Accounts).set(value=2).where(eq(Accounts.key, second))

    results = await asyncio.gather(lock("a", "b"), lock("b", "a"), return_exceptions=True)
    assert [type(r) for r in results if r is not None] == [SerializationFailure]
    await healthy(db)


async def test_racing_upserts(db: Database) -> None:
    async def bump() -> None:
        await (
            db.insert(Accounts)
            .values(key="race", value=1)
            .on_duplicate_key_update({"value": Accounts.value + excluded(Accounts.value)})
        )

    # MySQL can end one of two racing upserts as a deadlock.
    await asyncio.gather(*(db.retry(bump, attempts=20, backoff=0.001) for _ in range(100)))
    assert await total(db) == 100
    await healthy(db)


async def test_racing_plain_inserts(db: Database) -> None:
    results = await asyncio.gather(
        *(db.insert(Accounts).values(key="once", value=1) for _ in range(20)),
        return_exceptions=True,
    )
    assert sum(r == 1 for r in results) == 1
    assert all(isinstance(r, UniqueViolation | SerializationFailure) for r in results if r != 1)
    await healthy(db)


async def test_racing_inserts_get_their_own_keys(db: Database) -> None:
    async def insert(i: int) -> None:
        rows = await (
            db.insert(Accounts)
            .values([{"key": f"{i}-{j}", "value": i} for j in range(5)])
            .returning()
        )
        assert [r.key for r in rows] == [f"{i}-{j}" for j in range(5)]
        assert len({r.id for r in rows}) == 5

    await asyncio.gather(*(insert(i) for i in range(60)))
    await healthy(db)


# -- lost and frozen connections ------------------------------------------------------------


async def test_reads_survive_killed_connections(db: Database, admin: Database) -> None:
    await db.insert(Accounts).values(key="a", value=1)
    for _ in range(5):
        await fill_pool(db)
        await kill_all(admin)
        for _ in range(6):
            assert len(await db.select().from_(Accounts)) == 1
    await healthy(db)


async def test_writes_after_killed_connections(db: Database, admin: Database) -> None:
    await fill_pool(db)
    await kill_all(admin)
    outcomes: list[str] = []
    for i in range(6):
        try:
            await db.insert(Accounts).values(key=f"w{i}", value=1)
            outcomes.append("ok")
        except ConnectionError:  # never sent again: it may have run
            outcomes.append("lost")
    assert outcomes.count("lost") <= 1 and outcomes[-1] == "ok"
    assert await total(db) == outcomes.count("ok")
    await healthy(db)


async def test_a_connection_killed_in_a_transaction(db: Database, admin: Database) -> None:
    with pytest.raises(ConnectionError):
        async with db.transaction() as tx:
            await tx.insert(Accounts).values(key="a", value=1)
            await kill_all(admin)
            await tx.insert(Accounts).values(key="b", value=1)
    assert await total(db) == 0
    await healthy(db)


@pytest.fixture
async def proxy(url: str) -> AsyncGenerator[Proxy]:
    parts = urlsplit(url)
    link = Proxy()

    async def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await link.running.wait()
        up_reader, up_writer = await asyncio.open_connection(parts.hostname, parts.port or 3306)
        for ends in ((reader, up_writer), (up_reader, writer)):
            link.tasks.add(asyncio.create_task(link.pump(*ends)))

    server = await asyncio.start_server(connected, "127.0.0.1", 0)
    port = cast(int, server.sockets[0].getsockname()[1])
    login = parts.netloc.rpartition("@")[0]
    link.url = parts._replace(netloc=f"{login}@127.0.0.1:{port}").geturl()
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


@pytest.mark.usefixtures("short_limits")
@pytest.mark.parametrize("what", ["query", "transaction", "commit", "stream", "reset", "acquire"])
async def test_a_frozen_server_does_not_keep_the_caller(proxy: Proxy, what: str) -> None:
    db = await Database.connect(
        proxy.url, schema=TABLES, pool_size=1, query_timeout=0.3, acquire_timeout=1
    )
    await db.insert(Accounts).values([{"key": f"k{i}", "value": i} for i in range(50)])
    if what == "acquire":
        await db.driver.expire_connections()
    start = asyncio.get_running_loop().time()
    with pytest.raises(DatabaseError):
        if what in ("query", "acquire"):
            proxy.running.clear()
            await db.select().from_(Accounts)
        elif what == "transaction":
            async with db.transaction() as tx:
                await tx.insert(Accounts).values(key="a", value=1)
                proxy.running.clear()
                await tx.insert(Accounts).values(key="b", value=1)
        elif what == "commit":
            async with db.transaction() as tx:
                await tx.insert(Accounts).values(key="a", value=1)
                proxy.running.clear()
        elif what == "stream":
            async for _ in db.select().from_(Accounts).stream(batch_size=1):
                proxy.running.clear()
                raise DatabaseError("left early")
        else:
            await db.execute(sql("SET @x = 1"))  # its reset is due, or was done already
            proxy.running.clear()
            await db.execute(sql("SELECT @x"))
    assert elapsed(start) < 3
    await asyncio.wait_for(db.close(), 3)


async def test_a_server_that_comes_back(proxy: Proxy) -> None:
    async with await Database.connect(proxy.url, schema=TABLES, pool_size=2) as db:
        proxy.running.clear()
        with pytest.raises(QueryTimeout):
            await db.with_timeout(0.2).select().from_(Accounts)
        proxy.running.set()
        await asyncio.sleep(0.2)
        for _ in range(3):
            assert await db.select().from_(Accounts) == []
        await healthy(db)


async def test_an_idle_server_timeout(url: str) -> None:
    # The server closes connections that were idle for wait_timeout seconds.
    async with await Database.connect(
        url, schema=TABLES, pool_size=2, pool_min_size=2, server_settings={"wait_timeout": "1"}
    ) as db:
        for i in range(2):
            await asyncio.sleep(1.5)
            await db.insert(Accounts).values(key=f"k{i}", value=1)  # also a write just works
        assert await total(db) == 2


async def test_too_many_connections(url: str, admin: Database) -> None:
    [row] = await admin.execute(sql("SELECT @@global.max_connections AS n"))
    in_use = len(await admin.execute(sql("SELECT id FROM performance_schema.processlist")))
    await admin.execute(sql(f"SET GLOBAL max_connections = {in_use + 2}"))
    try:
        async with await Database.connect(url, schema=TABLES, pool_size=8) as db:
            results = await asyncio.gather(
                *(db.execute(sql("SELECT SLEEP(0.2)")) for _ in range(12)), return_exceptions=True
            )
            refused = [r for r in results if not isinstance(r, list)]
            assert refused and all(isinstance(r, ConnectionError) for r in refused), refused
            assert "Too many connections" in str(refused[0])
            await healthy(db)
    finally:
        await admin.execute(sql(f"SET GLOBAL max_connections = {row['n']}"))


# -- restarts and a replica -----------------------------------------------------------------


async def wait_up(url: str) -> None:
    async with asyncio.timeout(60):
        while True:
            with suppress(ConnectionError):
                async with await Database.connect(url, connect_timeout=2):
                    return
            await asyncio.sleep(0.2)


async def test_a_server_restart(url: str) -> None:
    command = env("MIZZLE_MYSQL_RESTART_CMD")
    async with await Database.connect(url, schema=TABLES, pool_size=4, pool_min_size=4) as db:
        await db.insert(Accounts).values(key="n", value=0)
        stop, errors, done = asyncio.Event(), list[Exception](), 0

        async def load() -> None:
            nonlocal done
            while not stop.is_set():
                try:
                    async with db.transaction() as tx:
                        await tx.update(Accounts).set(value=Accounts.value + 1).all_rows()
                    done += 1
                    await db.query(Accounts).find_many(with_={"items": True})
                    await db.execute(sql("SELECT SLEEP(0.1)"))
                except Exception as exc:
                    errors.append(exc)
                    await asyncio.sleep(0.05)

        workers = [asyncio.create_task(load()) for _ in range(4)]
        await asyncio.sleep(0.5)
        await restart(command)
        await wait_up(url)
        before = done
        await asyncio.sleep(1)
        stop.set()
        await asyncio.gather(*workers)
        assert done > before > 0 and errors
        assert all(isinstance(e, ConnectionError) for e in errors), errors
        # A COMMIT whose answer was lost may have been done; no other one was.
        assert done <= await total(db) <= done + 4
        assert_no_leak(db)

        await restart(command)  # every idle connection is dead, and reads just work
        await wait_up(url)
        results = await asyncio.gather(*(db.select().from_(Accounts) for _ in range(8)))
        assert all(len(r) == 1 for r in results)
        assert_no_leak(db)


async def test_a_real_replica(url: str, admin: Database) -> None:
    host = urlsplit(env("MIZZLE_MYSQL_REPLICA_URL"))
    replica = host._replace(path=f"/{NAME}").geturl()
    # It can be behind, with the database of an earlier test.
    [done] = await admin.execute(sql("SELECT @@global.gtid_executed AS ids"))
    async with await Database.connect(env("MIZZLE_MYSQL_REPLICA_URL")) as there:
        wait = sql("SELECT WAIT_FOR_EXECUTED_GTID_SET({}, 120) AS late", done["ids"])
        assert await there.execute(wait) == [{"late": 0}]
    server = {"id": sql("@@server_id")}
    async with await Database.connect(url, schema=TABLES, replicas=[replica]) as db:
        [made] = await db.insert(Accounts).values(key="a", value=1).returning()
        assert made.key == "a"  # returning() reads the primary
        async with asyncio.timeout(10):
            while not await db.select().from_(Accounts):
                await asyncio.sleep(0.02)
        assert await db.select(server).from_(Accounts) == [{"id": 2}]
        assert await db.primary.select(server).from_(Accounts) == [{"id": 1}]
        assert await db.select(server).from_(Accounts).for_update() == [{"id": 1}]
        async with db.transaction() as tx:
            assert await tx.select(server).from_(Accounts) == [{"id": 1}]
        [loaded] = await db.query(Accounts).find_many(with_={"items": True})
        assert loaded.items == []
    async with await Database.connect(replica, schema=TABLES) as there:
        with pytest.raises(DatabaseError, match="read-only"):
            await there.insert(Accounts).values(key="b", value=1)


# -- TLS ------------------------------------------------------------------------------------


async def test_tls(url: str, admin: Database, tmp_path: Path) -> None:
    await admin.execute(sql("CREATE USER IF NOT EXISTS tls_only IDENTIFIED BY 'p' REQUIRE SSL"))
    await admin.execute(sql(f"GRANT ALL ON {NAME}.* TO tls_only"))
    parts = urlsplit(url)
    base = parts._replace(netloc=f"tls_only:p@{parts.hostname}:{parts.port}").geturl()
    try:
        for mode in ("PREFERRED", "REQUIRED"):
            async with await Database.connect(f"{base}?ssl-mode={mode}", schema=TABLES) as db:
                [row] = await db.execute(sql("SHOW STATUS LIKE 'Ssl_cipher'"))
                assert row["Value"]
                results = await asyncio.gather(*(db.select().from_(Accounts) for _ in range(20)))
                assert results == [[]] * 20
        with pytest.raises(ConnectionError, match="Access denied"):
            await Database.connect(f"{base}?ssl-mode=DISABLED")
        for mode in ("VERIFY_CA", "VERIFY_IDENTITY"):  # the server signed its own certificate
            with pytest.raises(ConnectionError, match="certificate verify failed"):
                await Database.connect(f"{base}?ssl-mode={mode}")
    finally:
        await admin.execute(sql("DROP USER tls_only"))


# -- big data -------------------------------------------------------------------------------


@pytest.mark.parametrize("megabytes", [1, 10, 17, 33, 50])  # one packet holds 16 MB
async def test_huge_values(db: Database, megabytes: int) -> None:
    body = "é🙂x" * (megabytes * 2**20 // 7)
    blob = os.urandom(megabytes * 2**20)
    doc = {f"k{i}": list(range(i % 50)) for i in range(20_000)}
    [account] = await db.insert(Accounts).values(key="a", value=1).returning()
    [item] = await db.insert(Items).values(account_id=account.id, body=body, doc=doc).returning()
    assert (item.body, item.doc) == (body, doc)
    await db.update(Items).set(blob=blob).where(eq(Items.id, item.id))
    [got] = await db.select().from_(Items)
    assert (got.body, got.blob, got.doc) == (body, blob, doc)
    streamed = [r async for r in db.select().from_(Items).where(eq(Items.id, item.id)).stream()]
    assert [(r.body, r.blob) for r in streamed] == [(body, blob)]
    if megabytes <= 10:
        [loaded] = await db.query(Accounts).find_many(with_={"items": True})
        assert [(i.body, i.blob, i.doc) for i in loaded.items] == [(body, blob, doc)]
    await healthy(db)


async def test_a_value_over_max_allowed_packet(db: Database) -> None:
    for megabytes in (64, 70, 130):
        with pytest.raises(DatabaseError, match="max_allowed_packet") as caught:
            await db.insert(Items).values(account_id=1, blob=bytes(megabytes * 2**20))
        assert len(str(caught.value)) < 1000
        await healthy(db)


async def test_a_small_max_allowed_packet(url: str, admin: Database) -> None:
    [row] = await admin.execute(sql("SELECT @@global.max_allowed_packet AS n"))
    await admin.execute(sql("SET GLOBAL max_allowed_packet = 1048576"))
    try:
        async with await Database.connect(url, schema=TABLES, pool_size=1) as db:
            for size in (2**20 - 40, 2**20, 2**21, 2**23, 20 * 2**20):
                with pytest.raises(DatabaseError, match="max_allowed_packet"):
                    await db.insert(Items).values(account_id=1, blob=bytes(size))
                await healthy(db)
            for size in (2**19, 2**20 - 60):
                await db.insert(Items).values(account_id=1, blob=bytes(size))
    finally:
        await admin.execute(sql(f"SET GLOBAL max_allowed_packet = {row['n']}"))


@pytest.mark.parametrize("values", [[], [1]])
async def test_a_statement_over_max_allowed_packet(db: Database, values: list[object]) -> None:
    # With a value, it was a lost connection.
    text = f"SELECT LENGTH('{'x' * 70_000_000}')" + ", ?" * len(values)
    async with db.driver.acquire() as conn:
        with pytest.raises(DatabaseError, match="more than max_allowed_packet") as large:
            await conn.fetch(text, values)
    assert not isinstance(large.value, ConnectionError)
    await healthy(db)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("autocommit", "0"),  # each write outside a transaction was lost
        ("AUTOCOMMIT", "OFF"),
        ("completion_type", "RELEASE"),
        ("time_zone", "+06:00"),  # moments were stored 6 hours early
        ("character_set_client", "latin1"),
        ("sql_mode", "1048576"),  # NO_BACKSLASH_ESCAPES
    ],
)
async def test_settings_that_mizzle_needs(url: str, name: str, value: str) -> None:
    with pytest.raises(QueryError, match="server_settings"):
        await Database.connect(url, server_settings={name: value})


async def test_a_server_that_chains_transactions(url: str, admin: Database) -> None:
    # After the first COMMIT, a write outside a transaction was rolled back without an error.
    [row] = await admin.execute(sql("SELECT @@global.completion_type AS t"))
    await admin.execute(sql("SET GLOBAL completion_type = 'CHAIN'"))
    try:
        async with await Database.connect(url, schema=TABLES, pool_size=1) as db:
            async with db.transaction("serializable") as tx:
                await tx.insert(Accounts).values(key="a", value=1)
            await db.insert(Accounts).values(key="b", value=1)
            async with db.transaction("read committed") as tx:
                await tx.insert(Accounts).values(key="c", value=1)
        async with await Database.connect(url, schema=TABLES) as db:
            assert await total(db) == 3
    finally:
        await admin.execute(sql(f"SET GLOBAL completion_type = '{row['t']}'"))


async def test_200k_rows(db: Database) -> None:
    await db.insert(Accounts).values([{"key": f"p{i}", "value": i} for i in range(10)])
    for start in range(0, 200_000, 20_000):
        await db.insert_many(
            Items,
            [
                {"account_id": 1 + i % 10, "body": f"row {i}", "at": datetime(2026, 1, 1)}
                for i in range(start, start + 20_000)
            ],
        )
    rows = await db.select().from_(Items)
    assert {r.body for r in rows} == {f"row {i}" for i in range(200_000)}
    count = 0
    async for _ in db.select().from_(Items).stream():
        count += 1
    assert count == 200_000
    accounts = await db.query(Accounts).find_many(
        order_by=Accounts.id, with_={"items": {"order_by": Items.id}}
    )
    assert [len(a.items) for a in accounts] == [20_000] * 10
    assert accounts[0].items[1].body == "row 10"


async def test_the_parameter_limit(db: Database) -> None:
    rows = [{"key": f"n{i}", "value": sql("1")} for i in range(65_535)]
    assert await db.insert(Accounts).values(rows) == 65_535
    with pytest.raises(QueryError, match=r"65536 parameters.*65535"):
        await db.insert(Accounts).values([*rows, {"key": "more", "value": sql("1")}])
    assert await total(db) == 65_535


async def test_no_memory_leak(db: Database, admin: Database) -> None:
    async def mixed(i: int) -> None:
        [row] = await db.insert(Accounts).values(key=f"k{i}", value=i).returning()
        await db.update(Accounts).set(value=1).where(eq(Accounts.id, row.id))
        await db.query(Accounts).find_many(where=eq(Accounts.id, row.id), with_={"items": True})
        async for _ in db.select().from_(Accounts).where(eq(Accounts.id, row.id)).stream():
            pass
        async with db.transaction() as tx:
            await tx.delete(Accounts).where(eq(Accounts.id, row.id))

    async def batch(start: int) -> None:
        await asyncio.gather(*(mixed(i) for i in range(start, start + 50)))

    async def statements() -> int:
        [row] = await admin.execute(sql("SHOW GLOBAL STATUS LIKE 'Prepared_stmt_count'"))
        return int(cast(str, row["Value"]))

    for start in range(0, 500, 50):
        await batch(start)
    gc.collect()
    prepared = await statements()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for start in range(0, 1000, 50):
            await batch(start)
        gc.collect()
        grown = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()
    assert grown < 2 * 2**20, f"memory grew by {grown / 2**20:.1f} MB"
    assert await statements() <= prepared + 40  # none is left open on the server
