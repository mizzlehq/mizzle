"""SQLite runs locally, without any external database."""

import asyncio
import math
import sqlite3
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta, timezone
from datetime import date as _date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from _pytest.mark import ParameterSet

from mizzle import (
    Database,
    Table,
    alias,
    avg,
    between,
    case_,
    cast,
    coalesce,
    count,
    current_date,
    desc,
    eq,
    excluded,
    get_field,
    get_field_text,
    gt,
    gte,
    in_,
    is_distinct_from,
    is_not_distinct_from,
    length,
    lower,
    lt,
    many,
    max_,
    mod,
    ne,
    not_in,
    now,
    nullable,
    one,
    placeholder,
    round_,
    row_number,
    sql,
    substring,
)
from mizzle.core.errors import (
    CheckViolation,
    DatabaseError,
    ForeignKeyViolation,
    NotNullViolation,
    QueryError,
    QueryTimeout,
    SerializationFailure,
    UniqueViolation,
)
from mizzle.core.query.select import Select
from mizzle.core.schema.column import ColumnBase
from mizzle.core.schema.constraints import Constraint
from mizzle.core.sql.nodes import Expr, ExprBase
from mizzle.core.steps import Statement
from mizzle.kit.migrate import apply_statements, migration_lock
from mizzle.sqlite import (
    SQLiteDialect,
    blob,
    boolean,
    create_all,
    date,
    integer,
    json,
    real,
    text,
    timestamp,
    untyped,
)
from tests.sqlite_version import needs_json_arrow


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
    from mizzle import check, gt, index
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
    from mizzle import index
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
    from mizzle import check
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
    from mizzle import primary_key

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


@needs_json_arrow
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
@needs_json_arrow
async def test_sqlite_json_keys_are_literal(lite: Database, key: str) -> None:
    from mizzle import get_field, get_field_text

    await lite.insert(Authors).values(name="Ada")
    await lite.insert(Posts).values(authorId=1, title="a", data={key: 7, "name": 12})
    assert await lite.select(get_field(Posts.data, key), get_field_text(Posts.data, key)).from_(
        Posts
    ) == [(7, "7")]


@needs_json_arrow
async def test_sqlite_json_large_index_cannot_wrap_to_first_item(lite: Database) -> None:
    from mizzle import get_field, get_field_text

    await lite.insert(Authors).values(name="Ada")
    await lite.insert(Posts).values(authorId=1, title="a", data=[7, 9])
    assert await lite.select(
        get_field(Posts.data, 2**32),
        get_field_text(Posts.data, -(2**32 + 1)),
        get_field(Posts.data, -1),
    ).from_(Posts) == [(None, None, 9)]


@needs_json_arrow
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


@needs_json_arrow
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


@needs_json_arrow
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


async def _migration(db: Database) -> None:
    async with db.driver.acquire() as conn, migration_lock(conn, db.dialect, 9):
        rebuild = [Statement("PRAGMA legacy_alter_table = ON"), Statement("SELECT 1")]
        await apply_statements(conn, rebuild)


@pytest.mark.parametrize("cancels", [1, 2, 3])
@pytest.mark.parametrize(
    "work", [_stream, _stream_in_transaction, _savepoint, _readonly, _foreign_keys, _migration]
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
        busy = await db.execute(sql("PRAGMA busy_timeout"))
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
            legacy = await db.execute(sql("PRAGMA legacy_alter_table"))
            assert legacy == [{"legacy_alter_table": 0}]
            assert await db.execute(sql("PRAGMA busy_timeout")) == busy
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


@needs_json_arrow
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


class Facts(Table, name="facts"):
    id = integer().primary_key()
    doc = json[object]()
    n = integer()
    r = real()
    s = text()
    b = boolean()
    d = date()
    at = timestamp()
    tz = timestamp(tz=True)
    u = untyped()


@pytest.fixture
async def facts() -> AsyncIterator[Database]:
    async with await Database.connect("sqlite:///:memory:", schema=[Facts]) as db:
        await create_all(db)
        yield db


async def _ids(db: Database, condition: object, **values: object) -> list[int]:
    query = db.select(Facts.id).from_(Facts).where(condition).order_by(Facts.id)  # pyright: ignore[reportArgumentType]
    return [i for (i,) in await query.prepare().execute(**values)]


async def _one(db: Database, *exprs: object) -> tuple[object, ...]:
    [row] = await db.select(*exprs).from_(Facts).limit(1)
    return tuple(row)  # pyright: ignore[reportArgumentType]


@needs_json_arrow
async def test_sqlite_json_integers_beyond_64_bits(facts: Database) -> None:
    big = 2**63
    await facts.insert_many(Facts, [{"id": i, "doc": {"v": big + i}} for i in (1, 2, 3)])
    v = get_field(Facts.doc, "v")
    assert await _ids(facts, eq(v, big + 1)) == [1]
    assert await _ids(facts, ne(v, big + 1)) == [2, 3]
    assert await _ids(facts, in_(v, [big + 2, 7])) == [2]
    assert await _ids(facts, gt(v, placeholder("p")), p=big + 1) == [2, 3]


@needs_json_arrow
async def test_sqlite_json_operands_share_one_order(facts: Database) -> None:
    # PostgreSQL's order: [] first, then by type; arrays and objects by size, then content.
    values: list[object] = [[], None, "", "ab", "b", -3, 1, 9, 10, False, True]
    values += [[9], [1, 2], {"z": 1}, {"a": 2, "b": 1}]
    rows = [{"id": i, "doc": {"v": v, "w": 1.0}} for i, v in enumerate(values, 1)]
    await facts.insert_many(Facts, rows[::-1])
    v, w = get_field(Facts.doc, "v"), get_field(Facts.doc, "w")
    everything = list(range(1, len(rows) + 1))
    query = facts.select(Facts.id).from_(Facts)
    assert [i for (i,) in await query.order_by(v)] == everything
    assert [i for (i,) in await query.order_by(desc(v))] == everything[::-1]
    ranked = facts.select(Facts.id, row_number().over(order_by=v)).from_(Facts)
    assert all(i == n for i, n in await ranked)
    assert await _ids(facts, between(v, 1, 10)) == [7, 8, 9]
    assert await _ids(facts, eq(v, w)) == [7]
    assert await _ids(facts, gt(v, "ab")) == everything[4:]
    assert await _ids(facts, lt(v, True)) == everything[:10]
    assert await _ids(facts, gte(v, [1, 2])) == [13, 14, 15]
    assert await _ids(facts, eq(v, {"b": 1.0, "a": 2})) == [15]
    assert await _ids(facts, eq(nullable(v), 1.0)) == [7]
    assert await _ids(facts, lt(coalesce(v, 0), 9)) == everything[:7]
    assert await _ids(facts, is_not_distinct_from(v, 1.0)) == [7]
    assert await _ids(facts, in_(v, placeholder("p")), p=[1.0, [1.0, 2]]) == [7, 13]
    assert await _ids(facts, not_in(v, placeholder("p")), p=[{"b": 1, "a": 2}]) == everything[:-1]
    other = alias(Facts, "other")
    lookup = facts.select(get_field(other.doc, "w")).from_(other).where(eq(other.id, 1))
    assert await _ids(facts, eq(v, lookup)) == [7]  # pyright: ignore[reportArgumentType, reportCallIssue]
    assert await _ids(facts, in_(v, lookup)) == [7]
    assert await _ids(facts, eq(Facts.doc, {"w": 1, "v": 9})) == [8]
    assert await _one(facts, count(w, distinct=True)) == (1,)
    with pytest.raises(QueryError, match="JSON with a text"):
        await _ids(facts, eq(v, Facts.s))  # pyright: ignore[reportArgumentType, reportCallIssue]


@needs_json_arrow
async def test_sqlite_json_checks_refuse_what_they_cannot_compare() -> None:
    from mizzle import check

    def table(condition: Callable[[ColumnBase], Expr[bool]]) -> type[Table]:
        class Checked(Table, name="checked"):
            id = integer().primary_key()
            doc = json[object]()

            @classmethod
            def config(cls) -> list[Constraint]:
                return [check("ok", condition(cls.doc))]

        return Checked

    allowed = table(lambda doc: between(nullable(get_field(doc, "n")), 1, 10))
    async with await Database.connect("sqlite:///:memory:", schema=[allowed]) as db:
        await create_all(db)
        await db.insert(allowed).values(id=1, doc={"n": 9.5})
        with pytest.raises(CheckViolation):
            await db.insert(allowed).values(id=2, doc={"n": 11})
    for refused in (
        table(lambda doc: eq(get_field(doc, "n"), 2**63)),
        table(lambda doc: gt(get_field(doc, "n"), "x")),
        table(lambda doc: is_distinct_from(get_field(doc, "n"), 1)),
        table(lambda doc: cast(get_field_text(doc, "n"), boolean())),  # pyright: ignore[reportArgumentType]
    ):
        async with await Database.connect("sqlite:///:memory:", schema=[refused]) as db:
            with pytest.raises(QueryError, match="schema expression"):
                await create_all(db)


@needs_json_arrow
async def test_sqlite_cast_to_boolean(facts: Database) -> None:
    docs = [{"v": True}, {"v": False}, {"v": None}]
    rows = [(5, "off"), (0, " YES "), (1, "tr")]
    await facts.insert_many(
        Facts,
        [
            {"id": i, "doc": doc, "n": n, "s": s}
            for i, (doc, (n, s)) in enumerate(zip(docs, rows, strict=True), 1)
        ],
    )
    text_v = cast(get_field_text(Facts.doc, "v"), boolean())
    query = facts.select(text_v, cast(get_field(Facts.doc, "v"), boolean())).from_(Facts)
    assert await query.order_by(Facts.id) == [(True, True), (False, False), (None, None)]
    assert await _ids(facts, eq(text_v, True)) == [1]
    query = facts.select(cast(Facts.n, boolean()), cast(Facts.s, boolean())).from_(Facts)
    assert await query.order_by(Facts.id) == [(True, False), (False, True), (True, True)]


@needs_json_arrow
async def test_sqlite_cast_to_integer_and_text(facts: Database) -> None:
    docs = [(0.5, 2.5), (1.5, -2.5), (-2.5, 7)]
    await facts.insert_many(
        Facts,
        [
            {"id": i, "r": r, "doc": {"x": x, "v": True}, "s": "off", "b": True}
            for i, (r, x) in enumerate(docs, 1)
        ],
    )
    # double precision rounds half to even, numeric (jsonb, avg()) half away from zero.
    numbers = facts.select(cast(Facts.r, integer()), cast(get_field(Facts.doc, "x"), integer()))
    assert await numbers.from_(Facts).order_by(Facts.id) == [(0, 3), (2, -3), (-2, 7)]
    assert await _one(facts, cast(avg(Facts.id + 1) / 2, integer())) == (2,)
    assert await _one(facts, cast(Facts.b, text())) == ("true",)
    for bad in (cast(Facts.s, integer()), cast(get_field(Facts.doc, "v"), real())):
        with pytest.raises(DatabaseError):
            await facts.select(bad).from_(Facts)


async def test_sqlite_cast_to_date_drops_the_time(facts: Database) -> None:
    late = datetime(2024, 1, 5, 23, 59, 59, 999999)
    east = datetime(2024, 1, 5, 1, tzinfo=timezone(timedelta(hours=5)))
    await facts.insert(Facts).values(id=1, at=late, tz=east, d=late.date())
    row = await _one(facts, cast(Facts.at, date()), cast(Facts.tz, date()))
    assert row == (_date(2024, 1, 5), _date(2024, 1, 4))  # UTC
    assert await _one(facts, cast(Facts.d, timestamp())) == (datetime(2024, 1, 5),)
    assert await _ids(facts, eq(cast(Facts.at, date()), _date(2024, 1, 5))) == [1]
    assert await _ids(facts, eq(cast(Facts.at, date()), Facts.d)) == [1]


async def test_sqlite_date_arithmetic(facts: Database) -> None:
    at = datetime(2024, 1, 3, 10, 30, 5, 123000)
    aware = datetime(2024, 3, 1, 1, tzinfo=timezone(timedelta(hours=2)))
    await facts.insert(Facts).values(id=1, d=_date(2024, 3, 1), at=at, tz=aware, n=1)
    day = timedelta(days=1)
    assert await _one(facts, Facts.d - _date(2023, 3, 1), Facts.at - datetime(2024, 1, 1)) == (
        366,
        timedelta(days=2, seconds=37805, microseconds=123000),
    )
    assert await _one(facts, Facts.d - day, Facts.at + day, day + Facts.at, Facts.tz - day) == (
        datetime(2024, 2, 29),
        at + day,
        at + day,
        datetime(2024, 2, 28, 23, tzinfo=UTC),
    )
    assert await _one(facts, max_(Facts.at - datetime(2024, 1, 3))) == (at - datetime(2024, 1, 3),)
    elapsed = Facts.at - datetime(2024, 1, 1)
    assert await _ids(facts, gt(elapsed, 2 * day)) == [1]
    assert await _ids(facts, gt(elapsed, placeholder("p")), p=3 * day) == []
    assert await _ids(facts, gt(Facts.tz, now() - day)) == []
    assert await _ids(facts, in_(Facts.at + day, placeholder("p")), p=[at + day]) == [1]
    assert await _ids(facts, eq(Facts.d + day, Facts.d)) == []  # pyright: ignore[reportArgumentType, reportCallIssue]
    assert await facts.update(Facts).set(at=Facts.at + day).where(eq(Facts.id, 1)) == 1
    assert await _one(facts, Facts.at) == (at + day,)
    for wrong in (current_date() - 7, Facts.d + Facts.n, elapsed * 2):  # pyright: ignore[reportOperatorIssue]
        with pytest.raises(QueryError, match="SQLite cannot compute"):
            await facts.select(wrong).from_(Facts)


async def test_sqlite_decimal_next_to_an_expression(facts: Database) -> None:
    await facts.insert_many(Facts, [{"id": 1, "n": 4}, {"id": 2, "n": 5}, {"id": 3, "n": 9}])
    assert await _ids(facts, eq(Facts.id + 1, Decimal("2"))) == [1]  # pyright: ignore[reportArgumentType, reportCallIssue]
    assert await _ids(facts, gt(Facts.id + 1, Decimal("2.5"))) == [2, 3]  # pyright: ignore[reportArgumentType, reportCallIssue]
    assert await _ids(facts, gt(Facts.id + 1, placeholder("p")), p=Decimal("3.5")) == [3]
    means = facts.select(Facts.id).from_(Facts).group_by(Facts.id)
    assert await means.having(gt(avg(Facts.n), Decimal("8.5"))) == [(3,)]
    exact = Decimal(2**53 + 1)
    assert await _ids(facts, eq(Facts.id + (2**53), exact)) == [1]  # pyright: ignore[reportArgumentType, reportCallIssue]
    for lossy in (exact + Decimal("0.5"), Decimal("nan")):
        with pytest.raises(QueryError, match="SQLite cannot hold"):
            await _ids(facts, eq(Facts.id + 1, lossy))  # pyright: ignore[reportArgumentType, reportCallIssue]


async def test_sqlite_compares_integers_beyond_64_bits(facts: Database) -> None:
    low = -(2**63)
    await facts.insert_many(Facts, [{"id": 1, "n": 4}, {"id": 2, "n": low}, {"id": 3, "n": 9}])
    assert await _ids(facts, eq(Facts.n, 2**64)) == []
    assert await _ids(facts, lt(Facts.n, 2**64)) == [1, 2, 3]
    assert await _ids(facts, eq(Facts.n, low - 1)) == []  # as a REAL it would equal low
    assert await _ids(facts, not_in(Facts.n, [2**64, 4])) == [2, 3]
    with pytest.raises(QueryError, match="64 bits"):
        await facts.select(Facts.n + 2**64).from_(Facts)


async def test_sqlite_mod_with_real_divisor(facts: Database) -> None:
    await facts.insert(Facts).values(id=7, n=2**62 + 1, r=2.5)
    row = await _one(facts, mod(Facts.id, Facts.r), mod(Facts.n, 10))  # pyright: ignore[reportArgumentType]
    assert row == (2.0, (2**62 + 1) % 10)
    assert await _one(facts, mod(max_(Facts.id), avg(Facts.r))) == (2,)  # pyright: ignore[reportArgumentType]


async def test_sqlite_round_to_negative_digits(facts: Database) -> None:
    await facts.insert(Facts).values(id=1, n=-17, r=2.675)
    big = cast(sql("{}", 2**62 + 1), integer())
    row = await _one(facts, round_(Facts.n, -1), round_(Facts.n, -2), round_(Facts.r, 2))
    assert row == (Decimal(-20), Decimal(0), Decimal("2.68"))
    assert all(isinstance(v, Decimal) for v in row)
    assert await _one(facts, round_(big, 1)) == (Decimal(2**62 + 1),)


async def test_sqlite_substring_before_the_first_character(facts: Database) -> None:
    await facts.insert(Facts).values(id=1, s="abcdef")
    s = Facts.s
    assert await _one(facts, substring(s, -1, 4), substring(s, 0), substring(s, -5, 3)) == (
        "ab",
        "abcdef",
        "",
    )
    with pytest.raises(QueryError, match="negative"):
        await _one(facts, substring(s, 2, -1))


async def test_sqlite_literal_expressions_keep_their_types(facts: Database) -> None:
    await facts.insert(Facts).values(id=1, s="abc")
    yes = gt(Facts.id, 0)
    row = await _one(
        facts,
        case_().when(yes, True).else_(False),
        coalesce(gt(Facts.n, 3), False),
        case_().when(yes, _date(2001, 1, 1)).else_(_date(2000, 1, 1)),
        case_().when(yes, datetime(2001, 1, 1, 5, tzinfo=UTC)),
        avg(Facts.id + 1),
        avg(length(Facts.s)),
    )
    stamp = datetime(2001, 1, 1, 5, tzinfo=UTC)
    assert row == (True, False, _date(2001, 1, 1), stamp, Decimal(2), Decimal(3))
    assert [type(v) for v in row] == [bool, bool, _date, datetime, Decimal, Decimal]


async def test_sqlite_prepared_list_on_an_expression(facts: Database) -> None:
    await facts.insert_many(Facts, [{"id": i, "s": "Ab"} for i in (1, 2, 3)])
    listed: Expr[object] = placeholder("p")
    assert await _ids(facts, in_(Facts.id + 1, listed), p=[2, 4]) == [1, 3]
    assert await _ids(facts, not_in(Facts.id + 1, listed), p=[2, 2**64]) == [2, 3]
    assert await _ids(facts, in_(lower(Facts.s), listed), p=["ab"]) == [1, 2, 3]


async def test_sqlite_prepared_list_holds_infinity(facts: Database) -> None:
    values: list[object] = [math.inf, 1.5, "a"]
    await facts.insert_many(Facts, [{"id": i, "u": v} for i, v in enumerate(values, 1)])
    listed: Expr[object] = placeholder("p")
    assert await _ids(facts, in_(Facts.u, listed), p=[math.inf, "a"]) == [1, 3]
    assert await _ids(facts, in_(Facts.u, listed), p=[-math.inf]) == []
    with pytest.raises(QueryError, match="NaN"):
        await _ids(facts, in_(Facts.u, listed), p=[math.nan])


def test_sqlite_plain_comparisons_keep_their_sql() -> None:
    # An index can only serve a bare column.
    db = Database(dialect=SQLiteDialect())
    conditions = [
        eq(Facts.n, 1),
        between(Facts.d, _date(2024, 1, 1), _date(2024, 1, 2)),
        in_(Facts.s, ["a", "b"]),
        gt(Facts.tz, placeholder("p")),
        eq(get_field_text(Facts.doc, "v"), "x"),
    ]
    sqls = [db.select(Facts.id).from_(Facts).where(c).to_sql()[0] for c in conditions]
    assert [s.partition(" WHERE ")[2] for s in sqls[:4]] == [
        '"facts"."n" = ?1',
        '"facts"."d" BETWEEN ?1 AND ?2',
        '"facts"."s" IN (?1, ?2)',
        '"facts"."tz" > ?1',
    ]
    assert "__mizzle" not in sqls[4]


async def test_sqlite_query_slots_scalar_subqueries_and_names(lite: Database) -> None:
    from typing import cast

    from mizzle import alias, concat, exists, greatest, max_, not_exists

    await lite.insert_many(Authors, [{"name": n} for n in ("Ada", "Bob")])
    await lite.insert_many(Posts, [{"authorId": 1, "title": "x"}, {"authorId": 1, "title": "y"}])
    ids = lite.select(Authors.id).from_(Authors)
    last = cast(Any, lite.select(max_(Posts.id)).from_(Posts).where(eq(Posts.authorId, Authors.id)))
    # A query in a raw slot has no parentheses of its own.
    assert await ids.where(sql("EXISTS ({})", last)).order_by(Authors.id) == [(1,), (2,)]
    assert len(await lite.execute(sql("{} UNION ALL {}", ids, ids))) == 4
    # A select as an argument of the functions SQLite writes itself.
    both = lite.select(concat(Authors.name, last), greatest(Authors.id, last))
    assert await both.from_(Authors).order_by(Authors.id) == [("Ada2", 2), ("Bob", 2)]

    ranked = await lite.query(Authors).find_many(order_by=[last])
    assert [r.name for r in ranked] == ["Bob", "Ada"]  # NULL first

    # The WITH of the first query is lifted; one CTE may read a later one.
    one_ = ids.where(eq(Authors.id, 1)).cte("authors")
    a = one_.c("id", int)
    assert await lite.with_(one_).select(a).from_(one_).union_all(lite.select(a).from_(one_)) == [
        (1,),
        (1,),
    ]
    via = lite.select(a).from_(one_).cte("via")
    assert await lite.with_(via, one_).select(via.c("id", int)).from_(via) == [(1,)]
    with pytest.raises(QueryError, match="no WITH query"):
        await lite.delete(Posts).where(in_(Posts.authorId, lite.select(a).from_(one_)))

    # Names differ by case only: one name for SQLite.
    other = alias(Posts, "AUTHORS")
    with pytest.raises(QueryError, match="alias"):
        await ids.where(
            not_exists(lite.select(other.id).from_(other).where(eq(other.id, Authors.id)))
        )
    # SQLite looks a CTE's outer columns up again wherever the CTE is read.
    mine = lite.select({"id": Posts.id}).from_(Posts).where(eq(Posts.authorId, Authors.id))
    cte = mine.cte("mine")
    found = lite.select(cte.c("id", int)).from_(cte)
    plain = alias(Posts, "p")
    for beside in (plain, other):
        query = ids.where(
            exists(lite.with_(cte).select(beside.id).from_(beside).where(exists(found)))
        )
        if beside is plain:
            assert await query == [(1,)]
        else:
            with pytest.raises(QueryError, match="alias"):
                await query


class Kinds(Table, name="kinds"):
    id = integer().primary_key()
    n = integer()
    r = real()
    ok = boolean()
    day = date()
    at = timestamp()
    tz = timestamp(tz=True)
    s = text()
    j = json[object]()


@pytest.fixture
async def kinds() -> AsyncIterator[Database]:
    async with await Database.connect("sqlite:///:memory:", schema=[Kinds]) as db:
        await create_all(db)
        await db.insert(Kinds).values(
            id=1,
            n=3,
            r=2.5,
            ok=True,
            day=_date(2024, 1, 2),
            at=datetime(2024, 1, 2, 5),
            s="7",
            j={"n": 4},
        )
        yield db


# column, expression, the value read back (None: refused)
WRITES: list[tuple[str, Callable[[], ExprBase], object] | ParameterSet] = [
    ("n", lambda: Kinds.r, 2),  # half to even, as a double rounds on PostgreSQL
    ("n", lambda: Kinds.r * 3, 8),
    ("n", lambda: Kinds.s, 7),
    ("n", lambda: Kinds.ok, 1),
    pytest.param("n", lambda: get_field(Kinds.j, "n"), 4, marks=needs_json_arrow),
    ("n", lambda: Kinds.day, None),
    ("r", lambda: Kinds.n, 3.0),
    ("r", lambda: Kinds.s, 7.0),
    ("ok", lambda: Kinds.n, True),
    ("ok", lambda: Kinds.at, None),
    ("day", lambda: Kinds.at, _date(2024, 1, 2)),
    ("day", lambda: Kinds.n, None),
    ("at", lambda: Kinds.day, datetime(2024, 1, 2)),
    ("tz", lambda: Kinds.at, datetime(2024, 1, 2, 5, tzinfo=UTC)),
    ("s", lambda: Kinds.ok, "true"),
    ("s", lambda: Kinds.n, "3"),
    ("s", lambda: Kinds.at - Kinds.at, None),
    ("j", lambda: Kinds.s, None),
    ("j", lambda: Kinds.n, None),
]


@pytest.mark.parametrize(("name", "make", "expected"), WRITES)
async def test_sqlite_writes_convert_or_refuse(
    kinds: Database, name: str, make: Callable[[], ExprBase], expected: object
) -> None:
    column = Kinds.__table__.columns[name]
    one = eq(Kinds.id, 1)

    async def update() -> None:
        await kinds.update(Kinds).set(**{name: make()}).where(one)

    async def upsert() -> None:
        conflict = kinds.insert(Kinds).values(id=1)
        await conflict.on_conflict_do_update(target=Kinds.id, set_={name: make()})

    async def select() -> None:
        query = kinds.select(Kinds.id + 1, make()).from_(Kinds).where(one)
        insert = kinds.insert(Kinds).from_select([Kinds.id, column], query)
        await insert.on_conflict_do_nothing()

    async def union() -> None:
        query = kinds.select(Kinds.id + 2, make()).from_(Kinds).where(one)
        both = query.union_all(kinds.select(Kinds.id + 3, make()).from_(Kinds).where(one))
        await kinds.insert(Kinds).from_select([Kinds.id, column], both)

    for key, write in ((2, select), (3, union), (1, update), (1, upsert)):
        await kinds.execute(sql("UPDATE kinds SET n=3, r=2.5, ok=1, s='7' WHERE id=1"))
        if expected is None:
            with pytest.raises(QueryError, match=f"Kinds.{name}"):
                await write()
            continue
        await write()
        [row] = await kinds.select().from_(Kinds).where(eq(Kinds.id, key))
        assert getattr(row, name) == expected
        assert type(getattr(row, name)) is type(expected)


async def test_sqlite_refused_conversions_change_nothing(kinds: Database) -> None:
    await kinds.execute(sql("UPDATE kinds SET s='zz'"))
    with pytest.raises(DatabaseError):
        await kinds.update(Kinds).set(n=Kinds.s).where(eq(Kinds.id, 1))
    flags: Select[Any] = kinds.select(Kinds.ok).from_(Kinds)
    mixed = kinds.select(Kinds.s).from_(Kinds).union_all(flags)
    with pytest.raises(QueryError, match="bool or text"):  # 'zz' is not a boolean
        await kinds.insert(Kinds).from_select(Kinds.s, mixed)
    assert await kinds.select(Kinds.n, Kinds.s).from_(Kinds) == [(3, "zz")]


def test_sqlite_writes_of_one_kind_keep_their_sql() -> None:
    db = Database(dialect=SQLiteDialect())
    update = db.update(Kinds).set(n=Kinds.n + 1, r=Kinds.n, at=now(), s=Kinds.s, tz=Kinds.at)
    assert update.all_rows().to_sql()[0] == (
        'UPDATE main."kinds" SET "n" = ("kinds"."n" + ?1), "r" = "kinds"."n", '
        '"at" = CURRENT_TIMESTAMP, "s" = "kinds"."s", "tz" = "kinds"."at"'
    )
    copy = db.insert(Kinds).from_select(
        [Kinds.n, Kinds.s], db.select(Kinds.n, Kinds.s).from_(Kinds)
    )
    assert "WITH" not in copy.to_sql()[0]


@pytest.mark.parametrize("wal", [False, True])
async def test_sqlite_retry_runs_a_locked_transaction_again(tmp_path: Path, wal: bool) -> None:
    url = f"sqlite:///{tmp_path / 'locked.db'}"
    async with (
        await Database.connect(url, schema=[Kinds], query_timeout=4) as a,
        await Database.connect(url, schema=[Kinds], connect_timeout=0.05) as b,
    ):
        if wal:
            await a.execute(sql("PRAGMA journal_mode=WAL"))
        await create_all(a)
        await a.insert(Kinds).values(id=1, n=0)
        tries = 0

        async def add() -> None:
            nonlocal tries
            tries += 1
            async with a.transaction() as tx:
                [(n,)] = await tx.select(Kinds.n).from_(Kinds)
                if wal and tries == 1:  # a write after this snapshot
                    await b.update(Kinds).set(n=10).all_rows()
                    n = 0
                await tx.update(Kinds).set(n=(n or 0) + 1).all_rows()

        if wal:  # fails at once: waiting cannot help, so it is not a timeout
            await a.retry(add)
            assert (tries, await a.select(Kinds.n).from_(Kinds)) == (2, [(11,)])
            return
        async with b.transaction() as tx:
            await tx.update(Kinds).set(n=5).all_rows()
            with pytest.raises(QueryTimeout):  # a wait that reached query_timeout
                await a.with_timeout(0.05).insert(Kinds).values(id=2)
        async with a.transaction() as tx:
            await tx.update(Kinds).set(n=6).all_rows()
            attempts = 0

            async def write() -> None:
                nonlocal attempts
                attempts += 1
                await b.insert(Kinds).values(id=3)

            with pytest.raises(SerializationFailure) as failed:
                await b.retry(write, attempts=2, backoff=0.01)
            assert attempts == 2
            assert "SQLITE_BUSY" in str(failed.value)


async def test_sqlite_errors_name_constraints_and_columns() -> None:
    async with await Database.connect("sqlite:///:memory:") as db:
        for statement in (
            "CREATE TABLE u(id INTEGER PRIMARY KEY, email TEXT UNIQUE, n INT NOT NULL DEFAULT 1, "
            'a, b, CONSTRAINT "n\'s ok" CHECK (n > 0), UNIQUE(a, b))',
            'CREATE UNIQUE INDEX "it\'s" ON u(lower(email))',
            "CREATE TRIGGER t BEFORE DELETE ON u BEGIN "
            "SELECT RAISE(ABORT, 'UNIQUE constraint failed: private.data'); END",
            "INSERT INTO u VALUES(1, 'x', 1, 1, 1)",
        ):
            await db.execute(sql(statement))
        cases: list[tuple[str, type[DatabaseError], tuple[str | None, str | None, str | None]]] = [
            ("INSERT INTO u(id) VALUES(1)", UniqueViolation, ("u.id", "u", "id")),
            ("INSERT INTO u(email) VALUES('x')", UniqueViolation, ("it's", None, None)),
            ("INSERT INTO u(a, b) VALUES(1, 1)", UniqueViolation, ("u.a, u.b", "u", None)),
            ("INSERT INTO u(n) VALUES(0)", CheckViolation, ("n's ok", None, None)),
            ("INSERT INTO u(n) VALUES(NULL)", NotNullViolation, (None, "u", "n")),
            ("DELETE FROM u", DatabaseError, (None, None, None)),
        ]
        for statement, kind, names in cases:
            with pytest.raises(DatabaseError) as failed:
                await db.execute(sql(statement))
            exc = failed.value
            assert type(exc) is kind
            assert (exc.constraint, exc.table, exc.column) == names


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("1712101512345", None),
        ("20240101", None),
        ("2024-W01-1", None),
        ("2024-01-02T03:04:05Z", datetime(2024, 1, 2, 3, 4, 5)),
        ("2024-01-02 03:04:05+05:00", datetime(2024, 1, 1, 22, 4, 5)),
        ("2024-01-02", datetime(2024, 1, 2)),
    ],
)
async def test_sqlite_reads_timestamp_text(
    kinds: Database, stored: str, expected: datetime | None
) -> None:
    await kinds.execute(sql("UPDATE kinds SET at={}, tz={}, day={}", stored, stored, stored))
    later = Kinds.at + timedelta(0)
    if expected is None:
        for item in (Kinds.at, Kinds.tz, Kinds.day, later):
            with pytest.raises(DatabaseError):
                await kinds.select(item).from_(Kinds)
        return
    # An offset is converted to UTC, as everywhere else on SQLite.
    aware = expected.replace(tzinfo=UTC)
    assert await kinds.select(Kinds.at, Kinds.tz, later).from_(Kinds) == [
        (expected, aware, expected)
    ]


async def test_a_byte_order_mark_does_not_hide_a_commit(tmp_path: Path) -> None:
    async with await Database.connect(f"sqlite:///{tmp_path / 'bom.db'}") as db:
        with pytest.raises(DatabaseError, match="cannot run COMMIT"):
            async with db.transaction() as tx:
                await tx.execute(sql("\ufeffCOMMIT"))
