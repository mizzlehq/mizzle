"""SQLite runs locally, without any external database."""

import asyncio
import sqlite3
import time
from collections.abc import AsyncIterator, Awaitable, Callable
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
    values = [1.2345678901234567, 1e300, 2.2790121708605243e274]
    await lite.insert_many(
        Posts, [{"authorId": 1, "title": "precision", "score": n} for n in values]
    )
    [author] = await lite.query(Authors).find_many(with_={"posts": {"order_by": Posts.id}})
    assert [repr(p.score) for p in author.posts] == [repr(n) for n in values]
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


async def test_empty_in_cannot_match_boolean_named_columns(lite: Database) -> None:
    from mizzle import not_in

    class Flags(Table, name="flags"):
        id = integer().primary_key()
        on = integer("false")
        off = integer("true")

    await lite.execute(sql('CREATE TABLE flags(id INTEGER PRIMARY KEY, "false" INT, "true" INT)'))
    await lite.insert(Flags).values(on=1, off=0)
    assert await lite.delete(Flags).where(in_(Flags.id, [])) == 0
    assert await lite.select(Flags.id).from_(Flags).where(not_in(Flags.id, [])) == [(1,)]


@pytest.mark.parametrize("ids", [None, [[1]], ["1"]])
async def test_invalid_not_in_cannot_delete_rows(lite: Database, ids: object) -> None:
    from mizzle import not_in

    await lite.insert(Authors).values(name="Ada")
    remove = lite.delete(Authors).where(not_in(Authors.id, placeholder("ids"))).prepare()
    with pytest.raises(QueryError):
        await remove.execute(ids=ids)
    assert await lite.select(Authors.name).from_(Authors) == [("Ada",)]


async def test_sqlite_prepared_writes_validate_types(lite: Database) -> None:
    write = lite.insert(Authors).values(name="Ada", active=placeholder("flag")).prepare()
    with pytest.raises(QueryError):
        await write.execute(flag="false")
    assert await write.execute(flag=False) == 1
    assert await lite.select(Authors.active).from_(Authors) == [(False,)]


async def test_sqlite_returning_keeps_table_qualifiers(lite: Database) -> None:
    with pytest.raises(DatabaseError):
        await lite.insert(Authors).values(name="Ada").returning(Posts.id)
    assert await lite.select().from_(Authors) == []


async def test_sqlite_boolean_check_ignores_true_column() -> None:
    from mizzle import Constraint, check
    from mizzle.core.errors import CheckViolation

    class Flags(Table, name="flags"):
        other = integer("true")
        required = boolean().not_null()

        @classmethod
        def config(cls) -> list[Constraint]:
            return [check("must_be_true", eq(cls.required, True))]

    async with await Database.connect("sqlite:///:memory:", schema=[Flags]) as db:
        await create_all(db)
        with pytest.raises(CheckViolation):
            await db.insert(Flags).values(other=0, required=False)
        assert await db.insert(Flags).values(other=0, required=True) == 1


@pytest.mark.parametrize("field", ["flag", "day", "stamp", "payload", "amount"])
async def test_sqlite_malformed_stored_values(field: str) -> None:
    from mizzle.sqlite import date, timestamp

    class Data(Table, name="data"):
        flag = boolean()
        day = date()
        stamp = timestamp()
        payload = json[object]()
        amount = real()

    async with await Database.connect("sqlite:///:memory:", schema=[Data]) as db:
        await create_all(db)
        await db.execute(sql(f"INSERT INTO data({field}) VALUES('invalid-private-data')"))
        with pytest.raises(DatabaseError) as exc:
            await db.select().from_(Data)
        assert "invalid-private-data" not in str(exc.value)


async def test_sqlite_real_overflow_is_a_query_error(lite: Database) -> None:
    with pytest.raises(QueryError):
        await lite.insert(Posts).values(authorId=1, title="overflow", score=10**400)


async def test_sqlite_integer_default_cannot_round_to_real() -> None:
    class Numbers(Table, name="numbers"):
        value = integer().default(2**63 + 1)

    async with await Database.connect("sqlite:///:memory:", schema=[Numbers]) as db:
        with pytest.raises(QueryError):
            await create_all(db)


async def test_sqlite_busy_timeout_persists_under_query_deadline() -> None:
    async with await Database.connect(
        "sqlite:///:memory:", query_timeout=0.25, connect_timeout=5
    ) as db:
        assert await db.execute(sql("PRAGMA busy_timeout")) == [{"timeout": 5000}]
        await db.execute(sql("; /* configure */ PRAGMA main.busy_timeout = 137"))
        assert await db.ping()
        assert await db.execute(sql("PRAGMA busy_timeout")) == [{"timeout": 137}]


async def test_sqlite_table_level_integer_key_is_generated() -> None:
    from mizzle import Constraint, primary_key

    class Data(Table, name="data"):
        number = integer().not_null()
        value = text()

        @classmethod
        def config(cls) -> list[Constraint]:
            return [primary_key(cls.number, name="custom_pk")]

    async with await Database.connect("sqlite:///:memory:", schema=[Data]) as db:
        await create_all(db)
        [row] = await db.insert(Data).values(value="generated").returning()
        assert row.number == 1


async def test_sqlite_without_rowid_rejects_autoincrement() -> None:
    from mizzle.core.errors import SchemaError
    from mizzle.sqlite import serial

    class Data(Table, name="data", storage={"without_rowid": True}):
        number = serial().primary_key()

    async with await Database.connect("sqlite:///:memory:", schema=[Data]) as db:
        with pytest.raises(SchemaError, match="WITHOUT ROWID"):
            await create_all(db)


async def test_sqlite_executemany_binds_numbered_parameters_by_position(lite: Database) -> None:
    await lite.executemany(
        sql("INSERT INTO authors(name, id) VALUES ($2 || '$1', $1) -- $3"),
        [(10, "Ada"), (20, "Bo")],
    )
    assert await lite.select(Authors.id, Authors.name).from_(Authors).order_by(Authors.id) == [
        (10, "Ada$1"),
        (20, "Bo$1"),
    ]


async def test_sqlite_default_only_upserts() -> None:
    class Items(Table, name="items"):
        id = integer().primary_key()
        label = text().unique().default("sample")

    async with await Database.connect("sqlite:///:memory:", schema=[Items]) as db:
        await create_all(db)
        skip = db.insert(Items).on_conflict_do_nothing(Items.label)
        assert await db.insert_many(Items, [{}, {}, {"label": "other"}], on_conflict=skip) == 2
        [updated] = (
            await db.insert(Items)
            .values({})
            .on_conflict_do_update(target=Items.label, set_={"label": "changed"})
            .returning()
        )
        assert (updated.id, updated.label) == (1, "changed")


async def test_sqlite_typed_predicate_results(lite: Database) -> None:
    [(matches, missing)] = (
        await lite.insert(Authors)
        .values(name="Ada")
        .returning(eq(Authors.name, "Ada"), in_(Authors.id, []))
    )
    assert matches is True and missing is False
    [row] = await lite.select({"same": eq(Authors.id, 1)}).from_(Authors)
    assert row["same"] is True


async def test_sqlite_cast_temporal_columns(lite: Database) -> None:
    from datetime import date, datetime

    from mizzle import cast
    from mizzle.sqlite import date as day
    from mizzle.sqlite import timestamp

    await lite.insert(Authors).values(name="2025-06-21")
    [(d, dt)] = await lite.select(cast(Authors.name, day()), cast(Authors.name, timestamp())).from_(
        Authors
    )
    assert d == date(2025, 6, 21) and dt == datetime(2025, 6, 21)


async def test_sqlite_string_functions(lite: Database) -> None:
    from mizzle import concat, trim

    await lite.insert(Authors).values(name="  Ada  ")
    assert await lite.select(concat(trim(Authors.name), "!", sql("NULL"))).from_(Authors) == [
        ("Ada!",)
    ]


async def test_sqlite_current_time_defaults_and_selection() -> None:
    from datetime import UTC, date, datetime

    from mizzle import current_date, now
    from mizzle.sqlite import timestamp

    class Events(Table, name="events"):
        id = integer().primary_key()
        created = timestamp(tz=True).default(now())

    async with await Database.connect("sqlite:///:memory:", schema=[Events]) as db:
        await create_all(db)
        [event] = await db.insert(Events).values({}).returning()
        [(d, stamp)] = await db.select(current_date(), now()).from_(Events)
        assert isinstance(d, date) and isinstance(stamp, datetime)
        assert event.created and event.created.tzinfo is UTC
        assert stamp.tzinfo is UTC and d == stamp.date()


async def test_sqlite_aggregates_preserve_nulls_and_types(lite: Database) -> None:
    from mizzle import bool_and, bool_or, every, string_agg

    await lite.insert_many(Authors, [{"name": "Ada"}, {"name": "Bo", "active": False}])
    q = lite.select(
        bool_and(Authors.active),
        bool_or(Authors.active),
        every(Authors.active).filter(eq(Authors.id, 1)),
        string_agg(Authors.name, ","),
    ).from_(Authors)
    [(all_active, any_active, first, names)] = await q
    assert all_active is False and any_active is True and first is True
    assert names and sorted(names.split(",")) == ["Ada", "Bo"]
    assert await q.where(eq(Authors.id, -1)) == [(None, None, None, None)]


async def test_sqlite_on_update_now() -> None:
    from datetime import UTC

    from mizzle.sqlite import timestamp

    class Item(Table, name="item"):
        id = integer().primary_key()
        title = text()
        updated = timestamp(tz=True).on_update_now()

    async with await Database.connect("sqlite:///:memory:", schema=[Item]) as db:
        await create_all(db)
        await db.insert(Item).values(title="A")
        [item] = await db.update(Item).set(title="B").all_rows().returning()
        assert item.updated and item.updated.tzinfo is UTC


async def test_sqlite_extrema_ignore_nulls(lite: Database) -> None:
    from mizzle import greatest, least

    await lite.insert(Authors).values(name="A")
    await lite.insert_many(
        Posts, [{"title": "a", "authorId": 1}, {"title": "b", "authorId": 1, "score": 2.5}]
    )
    assert await lite.select(
        greatest(Posts.score, 1.0), least(Posts.score, 1.0), greatest(Posts.score)
    ).from_(Posts).order_by(Posts.id) == [(1.0, 1.0, None), (2.5, 1.0, 2.5)]


async def test_sqlite_temporary_table_cannot_redirect_model_writes(lite: Database) -> None:
    from mizzle import alias

    await lite.insert(Authors).values(name="main")
    await lite.execute(sql("CREATE TEMP TABLE authors AS SELECT * FROM main.authors"))
    await lite.execute(sql("UPDATE temp.authors SET name='temp'"))
    await lite.update(Authors).set(name="changed").where(eq(Authors.id, 1))
    assert await lite.execute(sql("SELECT name FROM temp.authors")) == [{"name": "temp"}]
    a = alias(Authors, "a")
    assert await lite.select(a.name).from_(a) == [("changed",)]
    assert await lite.delete(Authors).where(eq(Authors.name, "changed")).returning(Authors.id) == [
        (1,)
    ]
    assert await lite.execute(sql("SELECT name FROM main.authors")) == []


async def test_sqlite_computed_cte_column_names(lite: Database) -> None:
    from mizzle import cast, first_value, max_

    await lite.insert(Authors).values(name="Ada")
    q = (
        lite.select(cast(Authors.id, text()), first_value(Authors.active).over())
        .from_(Authors)
        .cte("c")
    )
    [(name, active)] = await lite.with_(q).select(q.c("id", str), q.c("first_value", bool)).from_(q)
    assert name == "1" and active is True
    sub = lite.select(max_(Authors.active)).from_(Authors).subquery("s")
    [(highest,)] = await lite.select(sub.c("max", bool)).from_(sub)
    assert highest is True


async def test_sqlite_json_field_text_is_text_in_queries(lite: Database) -> None:
    from mizzle import get_field_text

    await lite.insert(Authors).values(name="A")
    await lite.insert(Posts).values(
        authorId=1, title="T", data={"n": 12, "active": True, "label": "a", "empty": None}
    )
    numeric = get_field_text(Posts.data, "n")
    rows = (
        await lite.select(
            numeric,
            get_field_text(Posts.data, "active"),
            get_field_text(Posts.data, "label"),
            get_field_text(Posts.data, "empty"),
        )
        .from_(Posts)
        .where(eq(numeric, "12"))
    )
    assert rows == [("12", "true", "a", None)]


async def test_sqlite_computed_types_survive_named_subqueries(lite: Database) -> None:
    from datetime import date

    from mizzle import current_date

    await lite.insert(Authors).values(name="Ada")
    source = (
        lite.select({"matched": eq(Authors.id, 1), "today": current_date()})
        .from_(Authors)
        .subquery("s")
    )
    [(matched, today)] = await lite.select(
        source.c("matched", bool), source.c("today", date)
    ).from_(source)
    assert matched is True
    assert isinstance(today, date)


@pytest.mark.parametrize("command", ["COMMIT", "/* close */ END TRANSACTION", "; -- end\nCOMMIT"])
async def test_sqlite_raw_commit_cannot_escape_rollback(lite: Database, command: str) -> None:
    with pytest.raises(DatabaseError, match="raw SQL"):
        async with lite.transaction() as tx:
            await tx.insert(Authors).values(name="early")
            await tx.execute(sql(command))
    assert await lite.select().from_(Authors) == []


async def test_sqlite_raw_savepoint_cannot_release_managed_savepoint(lite: Database) -> None:
    async with lite.transaction() as tx:
        await tx.insert(Authors).values(name="outer")
        with pytest.raises(DatabaseError, match="raw SQL"):
            async with tx.transaction() as sp:
                await sp.insert(Authors).values(name="inner")
                await sp.execute(sql("RELEASE mizzle_1"))
    assert await lite.select(Authors.name).from_(Authors) == [("outer",)]


async def test_sqlite_readonly_transaction_keeps_query_only(lite: Database) -> None:
    async with lite.transaction(readonly=True) as tx:
        assert await tx.execute(sql("PRAGMA query_only")) == [{"query_only": 1}]
        with pytest.raises(DatabaseError):
            await tx.execute(sql("PRAGMA main.query_only(OFF)"))
        with pytest.raises(DatabaseError):
            await tx.insert(Authors).values(name="unwanted")
    assert await lite.insert(Authors).values(name="after") == 1


async def test_sqlite_count_changes_does_not_break_write_counts(lite: Database) -> None:
    await lite.execute(sql("PRAGMA count_changes = ON"))
    assert await lite.insert_many(Authors, [{"name": "A"}, {"name": "B"}]) == 2
    assert await lite.update(Authors).set(active=False).all_rows() == 2
    assert await lite.delete(Authors).where(eq(Authors.name, "A")) == 1


async def test_sqlite_executemany_keeps_count_changes(lite: Database) -> None:
    await lite.execute(sql("PRAGMA count_changes=ON"))
    assert (
        await lite.executemany(sql("INSERT INTO authors(name) VALUES(?1)"), [("A",), ("B",)]) == 2
    )
    assert await lite.execute(sql("PRAGMA count_changes")) == [{"count_changes": 1}]
    assert await lite.select(Authors.name).from_(Authors).order_by(Authors.id) == [("A",), ("B",)]


@pytest.mark.parametrize(
    "key", ["$", "$.name", "", "[0]", 'a."b', "a\\b", "end\\", "a.b", "0", "☕"]
)
async def test_sqlite_json_keys_are_literal(lite: Database, key: str) -> None:
    from mizzle import get_field, get_field_text

    await lite.insert(Authors).values(name="Ada")
    await lite.insert(Posts).values(authorId=1, title="a", data={key: 7, "name": 12})
    assert await lite.select(get_field(Posts.data, key), get_field_text(Posts.data, key)).from_(
        Posts
    ) == [(7, "7")]


async def test_sqlite_json_large_index_cannot_wrap_to_first_item(lite: Database) -> None:
    from mizzle import get_field, get_field_text

    await lite.insert(Authors).values(name="Ada")
    await lite.insert(Posts).values(authorId=1, title="a", data=[7, 9])
    assert await lite.select(
        get_field(Posts.data, 2**32),
        get_field_text(Posts.data, -(2**32 + 1)),
        get_field(Posts.data, -1),
    ).from_(Posts) == [(None, None, 9)]


async def test_sqlite_json_nested_paths_use_container_type(lite: Database) -> None:
    from mizzle import get_path, get_path_text

    await lite.insert(Authors).values(name="Ada")
    await lite.insert_many(
        Posts,
        [
            {"authorId": 1, "title": "a", "data": {"k.x": [{"v": True}]}},
            {"authorId": 1, "title": "b", "data": {"k.x": {"0": {"v": 42}}}},
        ],
    )
    path = ["k.x", "0", "v"]
    assert await lite.select(
        get_path(Posts.data, path),
        get_path_text(Posts.data, path),
        get_path_text(Posts.data, ["k.x", "-1", "v"]),
    ).from_(Posts).order_by(Posts.id) == [(True, "true", "true"), (42, "42", None)]


async def test_sqlite_json_nul_keys_cannot_alias_other_fields(lite: Database) -> None:
    from mizzle import get_field, get_path

    await lite.insert(Authors).values(name="A")
    await lite.insert(Posts).values(authorId=1, title="t", data={"a": 1, "text": "x\0y"})
    with pytest.raises(QueryError, match="NUL"):
        await lite.select(get_field(Posts.data, "a\0b")).from_(Posts)
    with pytest.raises(QueryError, match="NUL"):
        await lite.select(get_path(Posts.data, ["a", "b\0c"])).from_(Posts)
    with pytest.raises(QueryError, match="NUL"):
        await lite.insert(Posts).values(authorId=1, title="t", data=[{"a\0b": 1, "a": 2}])
    assert await lite.select(get_field(Posts.data, "text")).from_(Posts) == [("x\0y",)]


@pytest.mark.parametrize(
    "value", [b"\x00\xff", b"", 1.2345678901234567, -0.0, 0.0, "00FF", 2**62 + 1, None]
)
async def test_sqlite_custom_relation_matches_direct_read(value: object) -> None:
    from mizzle.sqlite import custom

    class Owners(Table, name="owners"):
        id = integer().primary_key()
        entries = many(lambda: Entries)

    class Entries(Table, name="entries", storage={"strict": True}):
        id = integer().primary_key()
        owner_id = integer().references(lambda: Owners.id)
        payload = custom("ANY")
        owner = one(
            lambda: Owners, fields=lambda: [Entries.owner_id], references=lambda: [Owners.id]
        )

    async with await Database.connect("sqlite:///:memory:", schema=[Owners, Entries]) as db:
        await create_all(db)
        await db.insert(Owners).values(id=1)
        await db.insert(Entries).values(id=2, owner_id=1, payload=value)
        [direct] = await db.select().from_(Entries)
        [parent] = await db.query(Owners).find_many(with_={"entries": True})
        [nested] = parent.entries
        assert nested.payload == direct.payload == value
        assert type(nested.payload) is type(direct.payload)
        if isinstance(nested.payload, float) and isinstance(direct.payload, float):
            assert nested.payload.hex() == direct.payload.hex()


async def test_sqlite_child_offset_without_limit(lite: Database) -> None:
    await lite.insert_many(Authors, [{"name": "A"}, {"name": "B"}])
    await lite.insert_many(
        Posts,
        [{"authorId": 1, "title": title} for title in ("a", "b", "c")]
        + [{"authorId": 2, "title": "d"}],
    )
    a, b = await lite.query(Authors).find_many(
        order_by=Authors.id, with_={"posts": {"order_by": Posts.title, "offset": 1}}
    )
    assert [p.title for p in a.posts] == ["b", "c"]
    assert b.posts == []


async def test_sqlite_negative_prepared_limit_cannot_return_all_rows(lite: Database) -> None:
    await lite.insert_many(Authors, [{"name": "A"}, {"name": "B"}])
    page = (
        lite.select(Authors.id)
        .from_(Authors)
        .order_by(Authors.id)
        .limit(placeholder("n"))
        .prepare()
    )
    with pytest.raises(QueryError, match="limit"):
        await page.execute(n=-1)
    assert await page.execute(n=0) == []
    assert await page.execute(n=1) == [(1,)]


@pytest.mark.parametrize("value", [4.133602240955131e220, 1.582134625984173e-54])
async def test_sqlite_prepared_real_membership_is_exact(lite: Database, value: float) -> None:
    from mizzle import not_in

    await lite.insert(Authors).values(name="A")
    await lite.insert(Posts).values(authorId=1, title="keep", score=value)
    remove = lite.delete(Posts).where(not_in(Posts.score, placeholder("keep"))).prepare()
    assert await remove.execute(keep=[value]) == 0
    assert await lite.select(Posts.score).from_(Posts) == [(value,)]


async def test_sqlite_custom_list_distinguishes_reals_and_text() -> None:
    from mizzle.sqlite import custom

    class Items(Table, name="items", storage={"strict": True}):
        id = integer().primary_key()
        data = custom("ANY")

    value = 4.133602240955131e220
    async with await Database.connect("sqlite:///:memory:", schema=[Items]) as db:
        await create_all(db)
        await db.insert_many(Items, [{"data": v} for v in [value, str(value), 7, "7"]])
        find = (
            db.select(Items.id)
            .from_(Items)
            .where(in_(Items.data, placeholder("items")))
            .order_by(Items.id)
            .prepare()
        )
        assert await find.execute(items=[value, "7"]) == [(1,), (4,)]
        assert await find.execute(items=[str(value), 7]) == [(2,), (3,)]


@pytest.mark.parametrize("failed", [False, True])
async def test_cancel_while_ending_transaction_closes_session(lite: Database, failed: bool) -> None:
    from mizzle import Session

    sessions: list[Session] = []
    ending = asyncio.Event()
    rolled: list[str] = []

    async def rollback() -> None:
        rolled.append("rollback")

    async def owner() -> None:
        async with lite.transaction(after_rollback=rollback) as tx:
            await tx.insert(Authors).values(name="discard")
            sessions.append(tx)
            await tx._lock.acquire()  # A sibling statement is still in flight.
            ending.set()
            if failed:
                raise ValueError("failed")

    task = asyncio.create_task(owner())
    await ending.wait()
    [tx] = sessions
    task.cancel()
    await asyncio.sleep(0)
    tx._lock.release()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert rolled == ["rollback"]
    with pytest.raises(QueryError, match="has ended"):
        await tx.insert(Authors).values(name="outside")
    assert await lite.select().from_(Authors) == []


async def test_sqlite_like_matches_postgresql(lite: Database) -> None:
    from mizzle import ilike, like, not_ilike, not_like

    names = ["Abc", "abc", "100%", "1000", "x_y", "xzy", "a*[?]", "\u00c4"]
    await lite.insert_many(Authors, [{"name": n} for n in names])

    async def found(condition: object) -> list[str]:
        query = lite.select(Authors.name).from_(Authors).where(condition).order_by(Authors.id)  # pyright: ignore[reportArgumentType]
        return [name for (name,) in await query]

    # Case-sensitive like PostgreSQL, with backslash escaping % and _.
    assert await found(like(Authors.name, "a%")) == ["abc", "a*[?]"]
    assert await found(not_like(Authors.name, "a%")) == [n for n in names if n[0] != "a"]
    assert await found(like(Authors.name, "100\\%")) == ["100%"]
    assert await found(like(Authors.name, "x\\_y")) == ["x_y"]
    assert await found(like(Authors.name, "a*[?]")) == ["a*[?]"]
    assert await found(like(Authors.name, "\u00e4")) == []
    assert await found(like(Authors.name, Authors.name)) == names
    with pytest.raises(QueryError, match="escape"):
        await found(like(Authors.name, "a\\"))
    by_pattern = (
        lite.select(Authors.name).from_(Authors).where(like(Authors.name, placeholder("p")))
    ).prepare()
    assert await by_pattern.execute(p="A_c") == [("Abc",)]
    assert await by_pattern.execute(p="x\\_%") == [("x_y",)]
    # ILIKE folds ASCII case only.
    assert await found(ilike(Authors.name, "A%")) == ["Abc", "abc", "a*[?]"]
    assert await found(not_ilike(Authors.name, "%\\%")) == [n for n in names if n != "100%"]


async def test_sqlite_mod_and_random(lite: Database) -> None:
    from mizzle import lt, mod, random

    big = 2**62 + 1
    await lite.insert_many(Authors, [{"id": 7, "name": "seven"}, {"id": big, "name": "big"}])
    query = lite.select(mod(Authors.id, 10)).from_(Authors).order_by(Authors.id)
    assert await query == [(7,), (big % 10,)]
    odd = lite.select(Authors.name).from_(Authors).where(eq(mod(Authors.id, 2), 1))
    assert await odd.order_by(Authors.id) == [("seven",), ("big",)]
    await lite.insert_many(Authors, [{"name": str(i)} for i in range(200)])
    values = [v for (v,) in await lite.select(random()).from_(Authors)]
    assert all(isinstance(v, float) and 0 <= v < 1 for v in values)
    assert await lite.select(Authors.id).from_(Authors).where(lt(random(), 0.0)) == []


class Docs(Table, name="docs"):
    id = integer().primary_key()
    data = json[object]()


async def test_sqlite_json_lookup_equals_value() -> None:
    from mizzle import get_field, get_path, in_

    async with await Database.connect("sqlite:///:memory:", schema=[Docs]) as db:
        await create_all(db)
        await db.insert_many(
            Docs,
            [
                {"data": {"o": {"b": 1, "c": [2, "x"]}, "l": [1, 2], "s": "x"}},
                {"data": {"o": {"b": 2}, "l": [], "s": "y"}},
            ],
        )

        async def ids(condition: object) -> list[int]:
            return [i for (i,) in await db.select(Docs.id).from_(Docs).where(condition)]  # pyright: ignore[reportArgumentType]

        assert await ids(eq(get_field(Docs.data, "o"), {"b": 1, "c": [2, "x"]})) == [1]
        assert await ids(eq(get_field(Docs.data, "l"), [1, 2])) == [1]
        assert await ids(eq(get_path(Docs.data, ["o", "c"]), [2, "x"])) == [1]
        assert await ids(eq(get_field(Docs.data, "s"), "y")) == [2]
        assert await ids(in_(get_field(Docs.data, "o"), [{"b": 2}, {"b": 3}])) == [2]
        prepared = (
            db.select(Docs.id).from_(Docs).where(eq(get_field(Docs.data, "l"), placeholder("v")))
        ).prepare()
        assert await prepared.execute(v=[]) == [(2,)]


async def test_sqlite_timeout_inside_stream_keeps_connection(lite: Database) -> None:
    slow = sql(
        "WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n) SELECT sum(x) FROM n"
    )
    await lite.insert_many(Authors, [{"name": str(i)} for i in range(5)])
    [before] = await lite.execute(sql("PRAGMA busy_timeout"))
    seen: list[str] = []
    async with lite.transaction() as tx:
        await tx.insert(Authors).values(name="kept")
        async for row in tx.select().from_(Authors).order_by(Authors.id).stream(1):
            seen.append(row.name)
            if row.id == 2:
                with pytest.raises(QueryTimeout):
                    await tx.with_timeout(0.05).execute(slow)
                assert await tx.execute(sql("SELECT 1 AS one")) == [{"one": 1}]
    assert seen == ["0", "1", "2", "3", "4", "kept"]
    assert await lite.execute(sql("PRAGMA busy_timeout")) == [before]
    assert await lite.select(Authors.name).from_(Authors).where(eq(Authors.name, "kept")) == [
        ("kept",)
    ]


async def _stream(db: Database) -> None:
    async for _ in db.select().from_(Authors).stream(1):
        pass


async def _stream_in_transaction(db: Database) -> None:
    async with db.transaction() as tx:
        await tx.insert(Authors).values(name="cancelled")
        await _stream(tx)  # pyright: ignore[reportArgumentType]


async def _savepoint(db: Database) -> None:
    async with db.transaction() as tx:
        await tx.insert(Authors).values(name="cancelled")
        async with tx.transaction() as inner:
            await inner.execute(sql("SELECT 1"))


async def _readonly(db: Database) -> None:
    async with db.transaction(readonly=True) as tx:
        await tx.select().from_(Authors)


async def _foreign_keys(db: Database) -> None:
    async with db.driver.acquire() as conn, conn.foreign_keys(False):  # pyright: ignore[reportAttributeAccessIssue]
        await conn.fetch("SELECT 1", [])


@pytest.mark.parametrize("cancels", [1, 2, 3])
@pytest.mark.parametrize(
    "work", [_stream, _stream_in_transaction, _savepoint, _readonly, _foreign_keys]
)
async def test_sqlite_cancel_at_every_tick(
    tmp_path: Path, work: Callable[[Database], Awaitable[None]], cancels: int
) -> None:
    uri = f"sqlite:///{tmp_path / 'ticks.db'}"
    async with (
        await Database.connect(uri, schema=[Authors, Posts]) as db,
        await Database.connect(uri, schema=[Authors, Posts]) as other,
    ):
        await create_all(db)
        await db.insert_many(Authors, [{"name": str(i)} for i in range(3)])
        for ticks in range(1, 200):
            task = asyncio.ensure_future(work(db))
            for _ in range(ticks):
                await asyncio.sleep(0)
                time.sleep(0.001)  # the worker thread ends its statement first
            if task.done():
                break
            for _ in range(cancels):
                task.cancel()
                await asyncio.sleep(0)
            with pytest.raises(asyncio.CancelledError):
                await task
            # The next user writes, really commits, and finds the connection settings intact.
            async with db.transaction() as tx:
                await tx.insert(Authors).values(name=f"after {ticks}")
            saved = other.select().from_(Authors).where(eq(Authors.name, f"after {ticks}"))
            assert len(await saved) == 1
            assert await db.execute(sql("PRAGMA foreign_keys")) == [{"foreign_keys": 1}]
            await db.delete(Authors).where(in_(Authors.name, ["cancelled", f"after {ticks}"]))
        else:
            pytest.fail("the work never ended")
        assert ticks > 5


async def test_sqlite_timeout_while_stream_opens(lite: Database) -> None:
    await lite.insert_many(Authors, [{"name": str(i)} for i in range(3)])

    async def busy_loop(slow_tick: int) -> None:
        for tick in range(slow_tick + 1):
            # The deadline passes in the slow tick, when the worker is already done.
            time.sleep(0.06 if tick == slow_tick else 0.001)
            await asyncio.sleep(0)

    timeouts = 0
    for slow_tick in range(12):
        blocker = asyncio.create_task(busy_loop(slow_tick))
        try:
            async with lite.transaction() as tx:
                await tx.insert(Authors).values(name="undone")
                await _stream(tx.with_timeout(0.04))  # pyright: ignore[reportArgumentType]
                await tx.delete(Authors).where(eq(Authors.name, "undone"))
        except QueryTimeout:
            timeouts += 1
        await blocker
        async with lite.transaction() as tx:
            await tx.insert(Authors).values(name=f"kept {slow_tick}")
        assert len(await lite.select().from_(Authors)) == 4 + slow_tick
    assert timeouts > 2


async def test_sqlite_failed_rollback_is_never_handed_on(lite: Database) -> None:
    from mizzle.core.errors import ConnectionError
    from mizzle.dialects.sqlite.driver import SQLiteDriver

    driver = lite.driver
    assert isinstance(driver, SQLiteDriver)
    conn, worker = driver._conn, driver._worker

    def refuse(action: int, arg: str | None, *_: object) -> int:
        control = action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT)
        return sqlite3.SQLITE_DENY if control and arg == "ROLLBACK" else sqlite3.SQLITE_OK

    # The caller sees its own error, and the next users no half-open transaction.
    worker.submit(conn._db.set_authorizer, refuse).result()
    with pytest.raises(ValueError, match="mine"):
        async with lite.transaction() as tx:
            await tx.insert(Authors).values(name="lost")
            raise ValueError("mine")
    for _ in range(2):
        with pytest.raises(ConnectionError, match="could not roll back"):
            async with lite.transaction() as tx:
                await tx.insert(Authors).values(name="refused")
    worker.submit(conn._db.set_authorizer, None).result()
    assert await lite.select().from_(Authors) == []  # and it recovers, with its data

    # A savepoint that could not be undone must not be committed by the outer block.
    with pytest.raises(DatabaseError, match="could not roll back"):
        async with lite.transaction() as tx:
            worker.submit(conn._db.set_authorizer, refuse).result()
            with pytest.raises(ValueError, match="mine"):
                async with tx.transaction() as inner:
                    await inner.insert(Authors).values(name="undone")
                    raise ValueError("mine")
            worker.submit(conn._db.set_authorizer, None).result()
    assert await lite.select().from_(Authors) == []


async def test_sqlite_function_results_match_types(lite: Database) -> None:
    from datetime import UTC, datetime
    from decimal import Decimal

    from mizzle import avg, current_timestamp, round_, starts_with

    await lite.insert_many(Authors, [{"name": "Ada"}, {"name": "bob"}])
    await lite.insert(Posts).values(authorId=1, title="t", score=1.25)
    [(mean,)] = await lite.select(avg(Authors.id)).from_(Authors)
    assert isinstance(mean, Decimal) and mean == Decimal("1.5")
    [(rounded,)] = await lite.select(round_(Posts.score, 1)).from_(Posts)
    assert isinstance(rounded, Decimal) and rounded == Decimal("1.3")
    [(stamp,)] = await lite.select(current_timestamp()).from_(Authors).limit(1)
    assert isinstance(stamp, datetime) and stamp.tzinfo == UTC
    query = lite.select(starts_with(Authors.name, "A")).from_(Authors).order_by(Authors.id)
    assert await query == [(True,), (False,)]


def test_sqlite_rejects_postgresql_only_operators() -> None:
    from mizzle import (
        contains,
        count,
        has_key,
        not_regex,
        not_similar_to,
        regex,
        similar_to,
    )

    db = Database(dialect=SQLiteDialect())
    cases = {
        "contains": db.select(Posts.id).from_(Posts).where(contains(Posts.data, {"n": 1})),
        "has_key": db.select(Posts.id).from_(Posts).where(has_key(Posts.data, "n")),
        "regex": db.select(Posts.id).from_(Posts).where(regex(Posts.title, "^a")),
        "not_regex": db.select(Posts.id).from_(Posts).where(not_regex(Posts.title, "^a")),
        "similar_to": db.select(Posts.id).from_(Posts).where(similar_to(Posts.title, "a%")),
        "not_similar_to": db.select(Posts.id).from_(Posts).where(not_similar_to(Posts.title, "a%")),
        "rollup": db.select(Posts.title, count()).from_(Posts).rollup(Posts.title),
        "cube": db.select(Posts.title, count()).from_(Posts).cube(Posts.title),
        "grouping_sets": db.select(Posts.title, count())
        .from_(Posts)
        .grouping_sets([Posts.title], []),
    }
    for name, query in cases.items():
        with pytest.raises(QueryError, match=f"SQLite does not support {name}"):
            query.to_sql()


async def test_sqlite_json_numbers_compare_by_value() -> None:
    from mizzle import get_field, gt, gte, in_, lt, ne, not_

    docs: list[object] = [{"n": 1.0}, {"n": 10}, {"n": 9}, {"n": "x"}, {"n": True}, {}]
    docs += [{"n": None}, {"n": [1]}]
    async with await Database.connect("sqlite:///:memory:", schema=[Docs]) as db:
        await create_all(db)
        await db.insert_many(Docs, [{"id": i, "data": d} for i, d in enumerate(docs, 1)])

        async def ids(condition: object) -> list[int]:
            query = db.select(Docs.id).from_(Docs).where(condition).order_by(Docs.id)  # pyright: ignore[reportArgumentType]
            return [i for (i,) in await query]

        n = get_field(Docs.data, "n")
        # PostgreSQL's jsonb order: null < string < number < boolean < array < object.
        assert await ids(eq(n, 1)) == [1]
        assert await ids(gt(n, 9)) == [2, 5, 8]
        assert await ids(lt(n, 10)) == [1, 3, 4, 7]
        assert await ids(ne(n, 1)) == [2, 3, 4, 5, 7, 8]
        assert await ids(in_(n, [1, 10])) == [1, 2]
        assert await ids(not_(in_(n, [1, "x"]))) == [2, 3, 5, 7, 8]
        assert await ids(eq(n, "x")) == [4]
        prepared = db.select(Docs.id).from_(Docs).where(gte(n, placeholder("v"))).prepare()
        assert [i for (i,) in await prepared.execute(v=10)] == [2, 5, 8]
        assert sorted(i for (i,) in await prepared.execute(v="x")) == [1, 2, 3, 4, 5, 8]


async def test_sqlite_mod_keeps_fractions_and_large_integers() -> None:
    from mizzle import mod
    from mizzle.sqlite import untyped

    class Nums(Table, name="nums"):
        id = integer().primary_key()
        r = real()
        u = untyped()

    async with await Database.connect("sqlite:///:memory:", schema=[Nums]) as db:
        await create_all(db)
        await db.insert_many(Nums, [{"id": 1, "r": 7.5, "u": 7.5}, {"id": 2, "u": 2**62 + 1}])
        query = db.select(mod(Nums.r, 2), mod(Nums.u, 10)).from_(Nums).order_by(Nums.id)  # pyright: ignore[reportArgumentType]
        assert await query == [(1.5, 7.5), (None, (2**62 + 1) % 10)]


async def test_sqlite_ilike_rejects_trailing_escape(lite: Database) -> None:
    from mizzle import ilike, not_ilike

    await lite.insert(Authors).values(name="a\\")
    for fn in (ilike, not_ilike):
        with pytest.raises(QueryError, match="escape"):
            await lite.select(Authors.id).from_(Authors).where(fn(Authors.name, "a\\"))
    prepared = (
        lite.select(Authors.name).from_(Authors).where(ilike(Authors.name, placeholder("p")))
    ).prepare()
    assert await prepared.execute(p="A\\\\") == [("a\\",)]
    with pytest.raises(DatabaseError):
        await prepared.execute(p="a\\")


async def test_sqlite_prepared_in_list_carries_blobs() -> None:
    from mizzle.sqlite import untyped

    class Cells(Table, name="cells"):
        id = integer().primary_key()
        u = untyped()

    async with await Database.connect("sqlite:///:memory:", schema=[Cells]) as db:
        await create_all(db)
        await db.insert_many(Cells, [{"id": 1, "u": b"\x00\xff"}, {"id": 2, "u": "00ff"}])
        query = db.select(Cells.id).from_(Cells).where(in_(Cells.u, placeholder("xs"))).prepare()
        assert await query.execute(xs=[b"\x00\xff", b""]) == [(1,)]
        assert await query.execute(xs=["00ff", 5]) == [(2,)]
        with pytest.raises(QueryError, match="list"):
            await query.execute(xs=[["blob", "00ff"]])
