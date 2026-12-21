"""Connections that stay open while a migration changes column types, parameters asyncpg would
cut to an integer, and what connect and statement errors may show."""

import asyncio
import enum
from collections.abc import AsyncGenerator
from decimal import Decimal
from fractions import Fraction
from typing import Any, NamedTuple, final

import pytest
from asyncpg import Range

from mizzle import Database, DatabaseError, QueryTimeout, Table, eq, func, placeholder, sql
from mizzle.core.errors import ConnectionError as DbConnectionError
from mizzle.dialects.base import Connection
from mizzle.pg import array, integer, macaddr, macaddr8, numeric, pg_enum


@final
class Items(Table, name="oc_items"):
    id = integer().primary_key()
    n = numeric()


@final
class OldItems(Table, name="oc_items"):  # as an app before the migration declares it
    id = integer().primary_key()
    n = integer()


class Kind(enum.Enum):
    X = "x"
    Y = "y"


@final
class Kinds(Table, name="oc_kinds"):
    id = integer()
    kind = pg_enum(Kind, type_name="oc_kind")


@final
class Macs(Table, name="oc_macs"):
    mac = macaddr()
    mac8 = macaddr8()
    macs = array(macaddr())
    macs8 = array(macaddr8())


@pytest.fixture
async def admin(pg_url: str) -> AsyncGenerator[Database]:
    async with await Database.connect(pg_url, pool_size=1) as database:
        for name in ("items", "kinds", "macs", "audit"):
            await database.execute(sql(f"DROP TABLE IF EXISTS oc_{name}"))
        await database.execute(sql("DROP TYPE IF EXISTS oc_kind, oc_kind_old, oc_pair"))
        await database.execute(sql("CREATE TABLE oc_items (id int PRIMARY KEY, n int)"))
        yield database
        for name in ("items", "kinds", "macs", "audit"):
            await database.execute(sql(f"DROP TABLE IF EXISTS oc_{name}"))
        await database.execute(sql("DROP TYPE IF EXISTS oc_kind, oc_kind_old, oc_pair"))


@pytest.fixture(params=[1, 0], ids=["cached", "pooler"])
async def db(pg_url: str, request: pytest.FixtureRequest) -> AsyncGenerator[Database]:
    # One connection, so the one used before the migration is used after it.
    cache = 100 if request.param else 0
    async with await Database.connect(pg_url, pool_size=1, statement_cache_size=cache) as database:
        yield database


async def change(admin: Database, to: str) -> None:
    await admin.execute(sql(f"ALTER TABLE oc_items ALTER n TYPE {to}"))


async def stored(admin: Database) -> dict[object, object]:
    return {r["id"]: r["n"] for r in await admin.execute(sql("SELECT id, n FROM oc_items"))}


async def test_copy_into_after_a_type_change_stores_the_values(
    admin: Database, db: Database
) -> None:
    # R1: the cached column type wrote the old type's bytes: 1500 became 7.4e-321.
    await change(admin, "bigint")
    await db.copy_into(OldItems, [{"id": 1, "n": 1500}])
    await change(admin, "double precision")
    await db.copy_into(OldItems, [{"id": 2, "n": 1500}])
    async with db.transaction() as tx:
        await tx.copy_into(OldItems, [{"id": 3, "n": 1500}])
    assert await stored(admin) == {1: 1500.0, 2: 1500.0, 3: 1500.0}


async def test_a_type_change_waits_for_a_running_copy(admin: Database, db: Database) -> None:
    # R1: the type cannot change between the lookup and the last row.
    await db.copy_into(OldItems, [{"id": 0, "n": 0}])
    altered: list[asyncio.Task[None]] = []

    from mizzle.dialects.postgres import driver as pg_driver

    lookup = pg_driver.PostgresConnection._reload_if_stale

    async def slow(
        self: pg_driver.PostgresConnection, text: str, timeout: float | None = None
    ) -> bool:
        stale = await lookup(self, text, timeout)
        altered.append(asyncio.create_task(change(admin, "double precision")))
        await asyncio.sleep(0.2)
        assert not altered[0].done()
        return stale

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pg_driver.PostgresConnection, "_reload_if_stale", slow)
        await db.copy_into(OldItems, [{"id": 1, "n": 1500}])
    await altered[0]
    assert await stored(admin) == {0: 0.0, 1: 1500.0}


async def test_copy_into_waiting_for_a_lock_times_out(admin: Database, db: Database) -> None:
    async with admin.transaction() as tx:
        await tx.execute(sql("LOCK TABLE oc_items IN ACCESS EXCLUSIVE MODE"))
        async with asyncio.timeout(5):
            with pytest.raises(QueryTimeout):
                await db.with_timeout(0.2).copy_into(OldItems, [{"id": 1, "n": 1}])
    assert await db.copy_into(OldItems, [{"id": 1, "n": 1}]) == 1


class Pair(NamedTuple):
    a: object
    b: object


@pytest.mark.parametrize(
    ("cast", "value"),
    [
        ("int", Decimal("2.5")),
        ("int", 2.5),
        ("bigint", Decimal("-0.5")),
        ("smallint", Fraction(5, 2)),
        ("int[]", [1, 2.5]),
        ("int[]", [[1, 2], [3, Decimal("2.5")]]),
        ("int[]", {2.5}),
        ("int[]", [*range(3000), 2.5]),
        ("int4range", Range(Decimal("1.5"), 9)),
        ("int4multirange", [Range(1, 2.5)]),
        ("oc_pair", Pair(2.5, 1)),
        ("oc_pair", {"a": 2.5, "b": 1}),
        ("oc_pair[]", [(1, 1.5), (1.5, 1)]),
    ],
)
async def test_a_fraction_is_never_cut_to_an_integer(
    admin: Database, db: Database, cast: str, value: object
) -> None:
    # R2: PostgreSQL infers an integer for the parameter and asyncpg sent int(2.5).
    await admin.execute(sql("CREATE TYPE oc_pair AS (a int, b numeric)"))
    with pytest.raises(DatabaseError, match="PostgreSQL expects an integer here") as bad:
        await db.execute(sql(f"SELECT {{}}::{cast} AS v", value))
    assert "2.5" not in str(bad.value) and "1.5" not in str(bad.value)


async def test_untyped_fractions_in_statements(admin: Database, db: Database) -> None:
    # R2: DELETE ... WHERE id < 2.5 left row 2, mod(n, 2.9) computed mod(n, 2).
    await admin.execute(sql("INSERT INTO oc_items VALUES (1, 1), (2, 2), (3, 3)"))
    half = Decimal("2.5")
    refused = pytest.raises(DatabaseError, match="expects an integer")
    with refused:
        await db.execute(sql("DELETE FROM oc_items WHERE id < {}", half))
    with refused:
        await db.select(func("mod", OldItems.n, half)).from_(OldItems)
    with refused:
        await db.executemany(sql("UPDATE oc_items SET n = $1 WHERE id = $2"), [(7, 1), (2.5, 2)])
    with refused:
        await (
            db.select()
            .from_(OldItems)
            .where(sql("{} > {}", OldItems.n, half))
            .stream(batch_size=2)
            .__anext__()
        )
    assert await stored(admin) == {1: 1, 2: 2, 3: 3}
    rows = await db.execute(sql("DELETE FROM oc_items WHERE id < {}::numeric RETURNING id", half))
    assert [r["id"] for r in rows] == [1, 2]


class Two(enum.IntEnum):
    TWO = 2


async def test_whole_numbers_and_other_types_are_sent_as_before(
    admin: Database, db: Database
) -> None:
    await admin.execute(sql("CREATE TYPE oc_pair AS (a int, b numeric)"))
    for cast, value, want in [
        ("int", Decimal("2.00"), 2),
        ("bigint", 3e9, 3_000_000_000),
        ("int", True, 1),
        ("int", Two.TWO, 2),
        ("int[]", [1.0, None, Decimal("3")], [1, None, 3]),
        ("numeric", Decimal("0.12345678901234567890123"), Decimal("0.12345678901234567890123")),
        ("numeric[]", [Decimal("1.5"), 2], [Decimal("1.5"), 2]),
        ("float8", 0.1, 0.1),
        ("float8[]", [i + 0.5 for i in range(2000)], [i + 0.5 for i in range(2000)]),
        ("jsonb", {"a": [1.5, {"b": Decimal("2.5")}]}, {"a": [1.5, {"b": 2.5}]}),
        ("jsonb", [1.5, [Decimal("2.5")]], [1.5, [2.5]]),
        ("numrange", Range(Decimal("1.5"), None), Range(Decimal("1.5"), None)),
        ("oc_pair", Pair(1.0, Decimal("2.5")), (1, Decimal("2.5"))),
    ]:
        [row] = await db.execute(sql(f"SELECT {{}}::{cast} AS v", value))
        got = tuple(row["v"]) if cast == "oc_pair" else row["v"]  # pyright: ignore[reportArgumentType]
        assert got == want, cast


async def test_parameters_after_a_type_change(admin: Database, db: Database) -> None:
    # R3: the cached integer parameter cut 7.75 to 7. R6: it refused 2**40.
    await db.insert(OldItems).values(id=1, n=5)
    await db.update(OldItems).set(n=6).where(eq(OldItems.id, 1))
    prepared = db.update(Items).set(n=placeholder("n")).where(eq(Items.id, 1)).prepare()
    await prepared.execute(n=Decimal(4))
    await db.executemany(sql("INSERT INTO oc_items VALUES ($1, $2)"), [(20, 1)])
    await change(admin, "numeric")
    await prepared.execute(n=Decimal("7.75"))
    await db.insert(Items).values(id=2, n=Decimal(2**40))
    await db.executemany(
        sql("INSERT INTO oc_items VALUES ($1, $2)"), [(21, Decimal("0.5")), (22, 2**40)]
    )
    assert await stored(admin) == {
        1: Decimal("7.75"),
        2: 2**40,
        20: 1,
        21: Decimal("0.5"),
        22: 2**40,
    }


async def test_parameters_after_a_type_change_in_a_transaction(
    admin: Database, db: Database
) -> None:
    await db.insert(OldItems).values(id=1, n=5)
    await change(admin, "numeric")
    async with db.transaction() as tx:
        await tx.insert(Items).values(id=2, n=Decimal("0.5"))
        async with tx.transaction() as savepoint:
            await savepoint.insert(Items).values(id=3, n=Decimal("1.5"))
    assert await stored(admin) == {1: 5, 2: Decimal("0.5"), 3: Decimal("1.5")}


async def test_a_partly_sent_executemany_is_not_run_again(admin: Database, pg_url: str) -> None:
    # The first sets may have reached the server: an error, and the next call works.
    text = sql("INSERT INTO oc_items VALUES ($1, $2)")
    sets = [(i, 1) for i in range(9000)] + [(9000, Decimal("0.5"))]
    async with await Database.connect(pg_url, pool_size=1) as db:
        await db.executemany(text, [(-1, 1)])
        await change(admin, "numeric")
        async with db.transaction() as tx:
            with pytest.raises(DatabaseError, match="expects an integer"):
                await tx.executemany(text, sets)
            await tx.execute(sql("DELETE FROM oc_items"))
            assert await tx.executemany(text, sets) == 9001
    assert len(await stored(admin)) == 9001


async def test_text_column_that_became_an_enum(admin: Database, db: Database) -> None:
    # The server refuses the cached text parameter before the statement runs.
    await admin.execute(sql("CREATE TABLE oc_kinds (id int, kind text)"))
    insert = sql("INSERT INTO oc_kinds VALUES (1, {})", "y")
    await db.execute(insert)
    await admin.execute(sql("CREATE TYPE oc_kind AS ENUM ('x', 'y')"))
    await admin.execute(sql("ALTER TABLE oc_kinds ALTER kind TYPE oc_kind USING kind::oc_kind"))
    await db.execute(insert)
    assert await db.select(Kinds.kind).from_(Kinds) == [(Kind.Y,), (Kind.Y,)]


async def test_stream_after_a_type_change(admin: Database, db: Database) -> None:
    # R4: "cached plan must not change result type", on every stream() of the connection.
    await db.insert(OldItems).values([{"id": i, "n": i} for i in range(5)])

    async def read() -> list[object]:
        return [r.n async for r in db.select().from_(Items).order_by(Items.id).stream(batch_size=2)]

    assert await read() == [0, 1, 2, 3, 4]
    await change(admin, "numeric")
    assert await read() == [0, 1, 2, 3, 4]
    await change(admin, "int")
    async with db.transaction() as tx:
        rows = tx.select().from_(Items).order_by(Items.id).stream(batch_size=2)
        assert [r.n async for r in rows] == [0, 1, 2, 3, 4]


async def test_copy_to_after_an_enum_is_created_again(admin: Database, db: Database) -> None:
    # R5: copy_to() with a value failed on the connection until the app restarted.
    for text in (
        "CREATE TYPE oc_kind AS ENUM ('x', 'y')",
        "CREATE TABLE oc_kinds (id int, kind oc_kind)",
        "INSERT INTO oc_kinds VALUES (1, 'y')",
    ):
        await admin.execute(sql(text))
    chunks: list[bytes] = []

    async def write(chunk: bytes) -> None:
        chunks.append(chunk)

    query = db.select(Kinds.id).from_(Kinds).where(eq(Kinds.kind, Kind.Y))
    assert await db.copy_to(query, write) == 1
    for text in (
        "ALTER TYPE oc_kind RENAME TO oc_kind_old",
        "CREATE TYPE oc_kind AS ENUM ('y', 'x')",
        "ALTER TABLE oc_kinds ALTER kind TYPE oc_kind USING kind::text::oc_kind",
        "DROP TYPE oc_kind_old",
    ):
        await admin.execute(sql(text))
    assert await db.copy_to(query, write) == 1
    assert b"".join(chunks) == b"1\n1\n"


async def test_copy_into_mac_addresses(admin: Database, db: Database) -> None:
    # R7: asyncpg has no binary codec for them.
    await admin.execute(
        sql("CREATE TABLE oc_macs (mac macaddr, mac8 macaddr8, macs macaddr[], macs8 macaddr8[])")
    )
    six, eight = "08:00:2b:01:02:03", "08:00:2b:01:02:03:04:05"
    row = {"mac": six, "mac8": eight, "macs": [six], "macs8": [eight]}
    assert await db.copy_into(Macs, [row]) == 1
    [got] = await db.select().from_(Macs)
    assert (got.mac, got.mac8, got.macs, got.macs8) == (six, eight, [six], [eight])


@pytest.mark.parametrize("min_size", [0, 1])
@pytest.mark.parametrize("query", ["password=ab&Zq9secretPW", "foo;Zq9secretPW"])
async def test_a_bad_url_shows_no_password_at_the_first_query(min_size: int, query: str) -> None:
    # R8: with pool_min_size=0 asyncpg's own error, with a piece of the URL, reached the user.
    with pytest.raises(DbConnectionError, match="malformed") as bad:
        async with await Database.connect(
            f"postgresql://u@localhost/db?{query}", pool_min_size=min_size
        ) as db:
            await db.execute(sql("SELECT 1"))
    error: BaseException | None = bad.value
    while error is not None:
        assert "Zq9secretPW" not in str(error)
        error = error.__cause__ or error.__context__


@pytest.mark.parametrize("min_size", [0, 1])
@pytest.mark.parametrize(
    "error", [ValueError("no tenant"), OSError("no secrets file"), TimeoutError("vault")]
)
async def test_an_on_connect_error_is_raised_as_it_is(
    pg_url: str, min_size: int, error: Exception
) -> None:
    # R9: a ValueError was "the database URL is malformed", a TimeoutError a busy pool.
    async def hook(_: Connection) -> None:
        raise error

    with pytest.raises(type(error)) as raised:
        async with await Database.connect(pg_url, on_connect=hook, pool_min_size=min_size) as db:
            await db.execute(sql("SELECT 1"))
    assert raised.value is error


async def test_errors_hide_text_parameters(db: Database) -> None:
    # R10: these server messages quote the value, whole or in part.
    for text, value in [
        ("SELECT to_tsquery({}::text)", "Hunter2 word"),
        ("SELECT {}::text::regclass", "Hunter2"),  # quoted in lower case
        ("SELECT {}::text::regclass", "hunter2.items"),
        ("SELECT {}::text::regtype", "integer hunter2"),
    ]:
        with pytest.raises(DatabaseError) as bad:
            await db.execute(sql(text, value))
        assert "hunter2" not in str(bad.value).lower(), text
        assert "value hidden" in str(bad.value), text


async def test_errors_keep_names_in_the_sql(db: Database) -> None:
    for value in ("oc_missing", "a", "table", "relation"):
        with pytest.raises(DatabaseError, match='"oc_missing" does not exist'):
            await db.execute(sql("SELECT {}::text FROM oc_missing", value))


async def test_the_first_error_is_the_one_raised(db: Database) -> None:
    # Looking for a changed type prepares the SQL again; its error must not replace this one.
    async with db.driver.acquire() as conn:
        with pytest.raises(DatabaseError, match="function oc_nosuch"):
            await conn.execute("SELECT 1; SELECT oc_nosuch(1)", [])


async def test_server_settings_may_be_numbers(pg_url: str) -> None:
    settings: Any = {"statement_timeout": 5000}
    async with await Database.connect(pg_url, server_settings=settings) as db:
        assert await db.execute(sql("SHOW statement_timeout")) == [{"statement_timeout": "5s"}]
