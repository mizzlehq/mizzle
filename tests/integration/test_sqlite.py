"""SQLite runs locally, without any external database."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from mizzle import Database, Table, eq, excluded, in_, many, one, placeholder, sql
from mizzle.core.errors import (
    DatabaseError,
    ForeignKeyViolation,
    QueryError,
    QueryTimeout,
    UniqueViolation,
)
from mizzle.sqlite import SQLiteDialect, blob, boolean, create_all, integer, json, real, text


class Authors(Table, name="authors"):
    id = integer().primary_key()
    name = text().not_null().unique()
    active = boolean().not_null().default(True)
    posts = many(lambda: Posts)


class Posts(Table, name="posts"):
    id = integer().primary_key()
    authorId = integer().not_null().references(lambda: Authors.id, on_delete="cascade")
    title = text().not_null()
    data = json[dict[str, int]]()
    image = blob()
    score = real()
    author = one(lambda: Authors, fields=lambda: [Posts.authorId], references=lambda: [Authors.id])


@pytest.fixture
async def lite() -> AsyncIterator[Database]:
    async with await Database.connect(
        "sqlite:///:memory:", schema=[Authors, Posts], casing="snake_case"
    ) as db:
        await create_all(db)
        yield db


async def test_sqlite_crud_and_returning(lite: Database) -> None:
    assert await lite.ping()
    assert lite.dialect.name == "sqlite"
    [author] = await lite.insert(Authors).values(name="O'Reilly").returning()
    assert author.id == 1 and author.active is True
    [post] = (
        await lite.insert(Posts)
        .values(authorId=author.id, title="Hello", data={"n": 42}, image=b"\x00", score=1.25)
        .returning()
    )
    assert post.data == {"n": 42} and post.image == b"\x00"
    assert await lite.select(Posts.title, Authors.name).from_(Posts).join(
        Authors, eq(Posts.authorId, Authors.id)
    ) == [("Hello", "O'Reilly")]
    assert await lite.update(Authors).set(active=False).where(eq(Authors.id, 1)) == 1
    assert await lite.select(Authors.active).from_(Authors) == [(False,)]
    assert await lite.delete(Authors).where(eq(Authors.id, 1)).returning(
        {"deleted": Authors.id}
    ) == [{"deleted": 1}]
    assert await lite.select().from_(Posts) == []


async def test_sqlite_upsert_and_bindings(lite: Database) -> None:
    await lite.insert(Authors).values(name="Ada")
    assert await lite.insert(Authors).values(name="Ada").on_conflict_do_nothing(Authors.name) == 0
    [author] = (
        await lite.insert(Authors)
        .values(name="Ada", active=False)
        .on_conflict_do_update(target=Authors.name, set_={"active": excluded(Authors.active)})
        .returning()
    )
    assert author.active is False
    prepared = (
        lite.select(Authors.name).from_(Authors).where(eq(Authors.id, placeholder("id"))).prepare()
    )
    assert await prepared.execute(id=1) == [("Ada",)]
    same = sql("{}", 42)
    assert await lite.execute(sql("select {} as a, {} as b", same, same)) == [{"a": 42, "b": 42}]
    high = 2**42
    await lite.insert(Authors).values(id=high, name="Lin")
    assert await prepared.execute(id=high) == [("Lin",)]
    assert await lite.select(Authors.id).from_(Authors).where(in_(Authors.id, [1, high])).order_by(
        Authors.id
    ).offset(1) == [(high,)]


async def test_sqlite_transactions(lite: Database) -> None:
    async with lite.transaction() as tx:
        await tx.insert(Authors).values(name="outer")
        with pytest.raises(UniqueViolation):
            async with tx.transaction() as nested:
                await nested.insert(Authors).values(name="nested")
                await nested.insert(Authors).values(name="outer")
        assert await tx.select(Authors.name).from_(Authors) == [("outer",)]
    with pytest.raises(ForeignKeyViolation):
        async with lite.transaction() as tx:
            await tx.insert(Authors).values(name="lost")
            await tx.insert(Posts).values(authorId=77, title="orphan")
    with pytest.raises(DatabaseError):
        async with lite.transaction(readonly=True) as tx:
            await tx.delete(Authors).all_rows()
    assert await lite.select(Authors.name).from_(Authors) == [("outer",)]
    assert await lite.delete(Authors).all_rows() == 1


async def test_sqlite_relations_and_streaming(lite: Database) -> None:
    await lite.insert_many(Authors, [{"name": "A"}, {"name": "B", "active": False}])
    await lite.insert_many(
        Posts,
        [
            {"authorId": 1, "title": s, "data": {"n": 3}, "image": b"xyz", "score": 1.25}
            for s in ("b", "a")
        ],
    )
    a, b = await lite.query(Authors).find_many(
        order_by=Authors.id,
        with_={"posts": {"order_by": Posts.title, "limit": 1, "with_": {"author": True}}},
    )
    assert not b.posts
    [p] = a.posts
    assert p.title == "a" and p.data == {"n": 3} and p.image == b"xyz" and p.score == 1.25
    assert p.author and p.author.name == "A"
    assert [r.name async for r in lite.select().from_(Authors).order_by(Authors.id).stream(1)] == [
        "A",
        "B",
    ]


async def test_sqlite_file(tmp_path: Path) -> None:
    path = tmp_path / "sample db.sqlite3"
    url = f"sqlite:///{path}"
    async with await Database.connect(url, schema=[Authors, Posts]) as db:
        await create_all(db)
        await asyncio.gather(*(db.insert(Authors).values(name=str(i)).execute() for i in range(10)))
    assert path.is_file()
    async with await Database.connect(url, schema=[Authors, Posts]) as db:
        await create_all(db)
        assert len(await db.select().from_(Authors)) == 10


async def test_sqlite_timeout_recovers(lite: Database) -> None:
    with pytest.raises(QueryTimeout):
        await lite.with_timeout(0.01).execute(
            sql(
                "WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL "
                "SELECT x+1 FROM n) SELECT sum(x) FROM n"
            )
        )
    assert await lite.ping()


def test_sqlite_compile_offline() -> None:
    db = Database(dialect=SQLiteDialect())
    query = db.select().from_(Authors).where(eq(Authors.name, "someone"))
    statement, params = query.to_sql()
    assert "?1" in statement and "someone" not in statement and params == ("someone",)
    with pytest.raises(QueryError, match="SQLite"):
        query.for_update().to_sql()


async def test_sqlite_implicit_rollback_cannot_commit_later_writes(lite: Database) -> None:
    with pytest.raises(DatabaseError):
        async with lite.transaction() as tx:
            await tx.insert(Authors).values(name="first")
            with pytest.raises(UniqueViolation):
                await tx.execute(sql("INSERT OR ROLLBACK INTO authors (name) VALUES ('first')"))
            await tx.insert(Authors).values(name="uncommitted")
    assert await lite.select().from_(Authors) == []


async def test_sqlite_cancel_rolls_back_and_unlocks(lite: Database) -> None:
    started = asyncio.Event()

    async def work() -> None:
        async with lite.transaction() as tx:
            await tx.insert(Authors).values(name="pending")
            started.set()
            await tx.execute(
                sql(
                    "WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL "
                    "SELECT x+1 FROM n) SELECT sum(x) FROM n"
                )
            )

    task = asyncio.create_task(work())
    await started.wait()
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await lite.select().from_(Authors) == []
    assert lite.pool_stats().idle == 1


async def test_sqlite_busy_timeout_cannot_land_late(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'lock.db'}"
    async with (
        await Database.connect(uri, schema=[Authors, Posts]) as first,
        await Database.connect(uri, connect_timeout=1) as second,
    ):
        await create_all(first)
        async with first.transaction() as tx:
            await tx.insert(Authors).values(name="locked")
            async with asyncio.timeout(0.6):
                with pytest.raises(QueryTimeout):
                    await second.with_timeout(0.03).insert(Authors).values(name="late")
        assert await second.select(Authors.name).from_(Authors) == [("locked",)]


async def test_sqlite_batch_atomicity(lite: Database) -> None:
    with pytest.raises(UniqueViolation):
        await lite.executemany(sql("INSERT INTO authors(name) VALUES (?1)"), [("dupe",), ("dupe",)])
    assert await lite.select().from_(Authors) == []
    assert await lite.copy_into(Authors, [{"name": "a"}, {"name": "b"}]) == 2
    with pytest.raises(UniqueViolation):
        await lite.insert_many(Authors, [{"name": "c"}, {"name": "b"}], batch_size=1)
    assert await lite.select(Authors.name).from_(Authors).order_by(Authors.id) == [("a",), ("b",)]


async def test_sqlite_schema_and_constraints() -> None:
    from mizzle import Constraint, check, gt, index
    from mizzle.core.errors import CheckViolation

    class Inventory(Table, name='order "items"'):
        id = integer().primary_key()
        count = integer().not_null().default(2)
        doubled = integer().generated_always_as(sql("count * 2"))
        preferences = json[list[int]]().default([2, 3])
        payload = blob().default(b"\x10")

        @classmethod
        def config(cls) -> list[Constraint]:
            return [check("positive", gt(cls.count, 0)), index("by_count").on(cls.count)]

    async with await Database.connect("sqlite:///:memory:", schema=[Inventory]) as db:
        await create_all(db)
        rows = await db.insert_many(Inventory, [{}, {}], returning=True)
        assert [(row.id, row.doubled, row.preferences, row.payload) for row in rows] == [
            (1, 4, [2, 3], b"\x10"),
            (2, 4, [2, 3], b"\x10"),
        ]
        with pytest.raises(CheckViolation):
            await db.insert(Inventory).values(count=-1)
        assert await db.execute(
            sql("SELECT name FROM sqlite_schema WHERE type='index' AND name='by_count'")
        ) == [{"name": "by_count"}]


async def test_sqlite_set_and_derived_queries(lite: Database) -> None:
    await lite.insert_many(Authors, [{"name": "Ada"}, {"name": "Bo"}])
    names = lite.select(Authors.name).from_(Authors)
    first = names.order_by(Authors.id).limit(1)
    assert await first.union_all(names).order_by(Authors.name).offset(1) == [("Ada",), ("Bo",)]
    active = lite.select(Authors.active).from_(Authors).cte("a")
    assert await lite.with_(active).select(active.c("active", bool)).from_(active) == [
        (True,),
        (True,),
    ]
    assert await lite.explain(first)


@pytest.mark.parametrize(
    "url", ["sqlite:///", "sqlite:///%FF", "sqlite://host/db", "sqlite:///file.db?cache=shared"]
)
async def test_bad_sqlite_url(url: str) -> None:
    with pytest.raises(QueryError):
        await Database.connect(url)


async def test_sqlite_list_placeholders(lite: Database) -> None:
    from mizzle import not_in

    await lite.insert_many(Authors, [{"name": "Ada"}, {"name": "Bo"}])
    by_id = (
        lite.select(Authors.name)
        .from_(Authors)
        .where(in_(Authors.id, placeholder("ids")))
        .prepare()
    )
    assert await by_id.execute(ids=[2]) == [("Bo",)]
    assert await by_id.execute(ids=[]) == []
    with pytest.raises(QueryError):
        await by_id.execute(ids=[None])
    with pytest.raises(QueryError):
        await by_id.execute(ids=[True])
    by_name = (
        lite.select(Authors.id)
        .from_(Authors)
        .where(not_in(Authors.name, placeholder("names")))
        .prepare()
    )
    assert await by_name.execute(names=["Ada", "'quoted'"]) == [(2,)]


async def test_sqlite_real_and_json(lite: Database) -> None:
    await lite.insert(Authors).values(name="Ada")
    n = 1.2345678901234567
    await lite.insert(Posts).values(authorId=1, title="precision", score=n)
    [author] = await lite.query(Authors).find_many(with_={"posts": True})
    assert author.posts[0].score == n
    with pytest.raises(QueryError):
        await lite.insert(Posts).values(authorId=1, title="NaN", score=float("nan"))
    with pytest.raises(QueryError):
        await lite.insert(Posts).values(authorId=1, title="invalid", data={"a": set()})


async def test_sqlite_duplicate_index_names() -> None:
    from mizzle import Constraint, index
    from mizzle.core.errors import SchemaError

    class First(Table, name="first"):
        num = integer()

        @classmethod
        def config(cls) -> list[Constraint]:
            return [index("same_name").on(cls.num)]

    class Second(Table, name="second"):
        num = integer()

        @classmethod
        def config(cls) -> list[Constraint]:
            return [index("SAME_NAME").on(cls.num)]

    async with await Database.connect("sqlite:///:memory:", schema=[First, Second]) as db:
        with pytest.raises(SchemaError):
            await create_all(db)


async def test_sqlite_insert_select_upsert(lite: Database) -> None:
    await lite.insert(Authors).values(name="Ada")
    source = lite.select(Authors.name).from_(Authors)
    assert (
        await lite.insert(Authors)
        .from_select(Authors.name, source)
        .on_conflict_do_nothing(Authors.name)
        == 0
    )


async def test_sqlite_cancelled_writer(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'lock2.db'}"
    async with (
        await Database.connect(uri, schema=[Authors, Posts]) as first,
        await Database.connect(uri, connect_timeout=1) as second,
    ):
        await create_all(first)
        async with first.transaction() as tx:
            await tx.insert(Authors).values(name="locked")
            writer = asyncio.create_task(second.insert(Authors).values(name="cancelled").execute())
            await asyncio.sleep(0.03)
            writer.cancel()
            await asyncio.sleep(0.04)
        with pytest.raises(asyncio.CancelledError):
            await writer
        assert await second.select(Authors.name).from_(Authors) == [("locked",)]


async def test_sqlite_temporal_types() -> None:
    from datetime import UTC, date, datetime, timedelta, timezone

    from mizzle.sqlite import date as date_column
    from mizzle.sqlite import timestamp

    class Events(Table, name="events"):
        id = integer().primary_key()
        day = date_column().not_null()
        created = timestamp().not_null().default(sql("CURRENT_TIMESTAMP"))
        starts = timestamp(tz=True)

    async with await Database.connect("sqlite:///:memory:", schema=[Events]) as db:
        await create_all(db)
        start = datetime(2026, 2, 14, 12, 30, 21, 123456, timezone(timedelta(hours=6)))
        day = date(2026, 2, 14)
        [event] = await db.insert(Events).values(day=day, starts=start).returning()
        assert event.starts == start.astimezone(UTC)
        assert isinstance(event.created, datetime) and event.created.tzinfo is None
        assert await db.select(Events.day).from_(Events).where(eq(Events.starts, start)) == [(day,)]
        with pytest.raises(QueryError):
            await db.insert(Events).values(day=day, starts=start.replace(tzinfo=None))


async def test_sqlite_migrations_unsupported(lite: Database, tmp_path: Path) -> None:
    from mizzle.core.errors import MigrationError
    from mizzle.kit import migrate

    with pytest.raises(MigrationError, match="sqlite"):
        await migrate(lite, tmp_path)
