"""Situations users of any query builder run into, on PostgreSQL and SQLite."""

import datetime as dt
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any

import pydantic
import pytest

from mizzle import (
    Database,
    Table,
    abs_,
    and_,
    cast,
    count,
    desc,
    eq,
    in_,
    is_null,
    lt,
    many,
    ne,
    now,
    one,
    or_,
    placeholder,
    primary_key,
    sql,
)
from mizzle import sqlite as lite
from mizzle.core.errors import DatabaseError, QueryError
from mizzle.core.query.select import Cte
from mizzle.core.schema.column import ColumnBase
from mizzle.pg import array, bigint, custom, date, integer, interval, jsonb, text


class Nodes(Table, name="sc_nodes"):
    id = integer().primary_key()
    parent_id = integer()
    parent = one(
        lambda: Nodes,
        fields=lambda: [Nodes.parent_id],
        references=lambda: [Nodes.id],
        relation_name="tree",
    )
    children = many(lambda: Nodes, relation_name="tree")
    sent = many(lambda: Mails, relation_name="sender")
    received = many(lambda: Mails, relation_name="receiver")


class Mails(Table, name="sc_mails"):
    note = text()  # NULL in some rows, and first
    from_id = integer()
    to_id = integer()
    sender = one(
        lambda: Nodes,
        fields=lambda: [Mails.from_id],
        references=lambda: [Nodes.id],
        relation_name="sender",
    )
    receiver = one(
        lambda: Nodes,
        fields=lambda: [Mails.to_id],
        references=lambda: [Nodes.id],
        relation_name="receiver",
    )


class Rooms(Table, name="sc_rooms"):
    site = integer().not_null()
    nr = integer().not_null()
    name = text().default("free")
    guests = many(lambda: Stays)

    @classmethod
    def config(cls) -> list[Any]:
        return [primary_key(cls.site, cls.nr)]


class Stays(Table, name="sc_stays"):
    site = integer().not_null()
    nr = integer().not_null()
    guest_id = integer().not_null()
    room = one(
        lambda: Rooms,
        fields=lambda: [Stays.site, Stays.nr],
        references=lambda: [Rooms.site, Rooms.nr],
    )
    guest = one(lambda: Nodes, fields=lambda: [Stays.guest_id], references=lambda: [Nodes.id])


class Docs(Table, name="sc_docs"):
    id = integer().primary_key()
    doc = jsonb()


class LiteDocs(Table, name="sc_docs"):
    id = lite.integer().primary_key()
    doc = lite.json()


SHARED: list[type[Table]] = [Nodes, Mails, Rooms, Stays]
TABLES = ("sc_nodes", "sc_mails", "sc_rooms", "sc_stays", "sc_docs")
DDL = (
    "CREATE TABLE sc_nodes (id integer PRIMARY KEY, parent_id integer)",
    "CREATE TABLE sc_mails (note text, from_id integer, to_id integer)",
    "CREATE TABLE sc_rooms (site integer, nr integer, name text DEFAULT 'free', "
    "PRIMARY KEY (site, nr))",
    "CREATE TABLE sc_stays (site integer, nr integer, guest_id integer)",
)


@pytest.fixture(params=["postgres", "sqlite"])
async def any_db(request: pytest.FixtureRequest) -> AsyncGenerator[Database]:
    """1 is the root, 2 and 3 its children, 4 and 5 the children of 2."""
    pg = request.param == "postgres"
    url: str = request.getfixturevalue("pg_url") if pg else "sqlite:///:memory:"
    schema = [*SHARED, Docs if pg else LiteDocs]
    async with await Database.connect(url, schema=schema, pool_size=1) as db:
        for name in TABLES:
            await db.execute(sql(f"DROP TABLE IF EXISTS {name}"))
        kind = "jsonb" if pg else "json"
        for ddl in (*DDL, f"CREATE TABLE sc_docs (id integer PRIMARY KEY, doc {kind})"):
            await db.execute(sql(ddl))
        await db.insert(Nodes).values(
            [{"id": i, "parent_id": p} for i, p in ((1, None), (2, 1), (3, 1), (4, 2), (5, 2))]
        )
        yield db
        for name in TABLES:
            await db.execute(sql(f"DROP TABLE {name}"))


def is_sqlite(db: Database) -> bool:
    return isinstance(db.dialect, lite.SQLiteDialect)


# -- recursive CTEs -------------------------------------------------------------------


def tree(db: Database, step: Callable[[Cte], Any], root: Any = None) -> Cte:
    """The ids and depths below ``root``; ``step`` gets the self-reference."""
    seed = root
    if seed is None:
        seed = db.select({"id": Nodes.id, "d": cast(sql("0"), integer())}).from_(Nodes)
        seed = seed.where(is_null(Nodes.parent_id))
    return db.recursive("tree", seed).step(step)


def below(db: Database, r: Cte) -> Any:
    return (
        db.select({"id": Nodes.id, "d": r.c("d", int) + 1})
        .from_(Nodes)
        .join(r, eq(Nodes.parent_id, r.c("id", int)))
    )


async def read(db: Database, r: Cte) -> list[tuple[int, int]]:
    rows = await db.with_(r).select(r.c("id", int), r.c("d", int)).from_(r)
    return sorted(rows)


async def test_recursive_ctes(any_db: Database) -> None:
    # Failed on SQLite as a "circular reference": each query of the UNION was a subquery.
    db = any_db
    every = [(1, 0), (2, 1), (3, 1), (4, 2), (5, 2)]
    assert await read(db, tree(db, lambda r: below(db, r))) == every

    # With parameters on both sides: they are bound in the order they are written.
    some = tree(db, lambda r: below(db, r).where(and_(ne(Nodes.id, 3), lt(r.c("d", int), 9))))
    assert await read(db, some) == [(1, 0), (2, 1), (4, 2), (5, 2)]

    # A seed that needs a subquery (LIMIT), and one that is a UNION itself.
    top = db.select({"id": Nodes.id, "d": cast(sql("0"), integer())}).from_(Nodes)
    first = top.order_by(desc(Nodes.id)).limit(4).offset(3)
    assert await read(db, tree(db, lambda r: below(db, r), first)) == [
        *((1, 0), (2, 0), (2, 1), (3, 1), (4, 1), (4, 2), (5, 1), (5, 2)),
    ]
    both = top.where(eq(Nodes.id, 4)).union_all(top.where(eq(Nodes.id, 2)))
    assert await read(db, tree(db, lambda r: below(db, r), both)) == [
        *((2, 0), (4, 0), (4, 1), (5, 1)),
    ]

    # UNION stops at rows it has seen, so a cycle ends.
    await db.update(Nodes).set(parent_id=5).where(eq(Nodes.id, 1))
    ids = db.select({"id": Nodes.id}).from_(Nodes)
    seed = ids.where(eq(Nodes.id, 2))
    ref = seed.cte("loop")
    step = ids.join(ref, eq(Nodes.parent_id, ref.c("id", int)))
    loop = seed.union(step).cte("loop", recursive=True)
    rows = await db.with_(loop).select(loop.c("id", int)).from_(loop)
    assert sorted(rows) == [(1,), (2,), (3,), (4,), (5,)]


@pytest.mark.parametrize("clause", ["limit", "order_by", "with", "union", "outer order"])
async def test_a_step_sqlite_cannot_run(any_db: Database, clause: str) -> None:
    db = any_db

    def step(r: Cte) -> Any:
        query = below(db, r)
        match clause:
            case "limit":
                return query.limit(1)
            case "order_by":
                return query.order_by(Nodes.id)
            case "with":
                other = db.select({"id": Nodes.id}).from_(Nodes).cte("other")
                return (
                    db.with_(other)
                    .select({"id": other.c("id", int), "d": r.c("d", int)})
                    .from_(other)
                    .join(r, eq(other.c("id", int), r.c("id", int) + 100))
                )
            case "union":
                return query.union_all(db.select({"id": Nodes.id, "d": Nodes.id}).from_(Nodes))
            case _:
                return query

    r = tree(db, step)
    if clause == "outer order":
        assert not isinstance(r.query, Table)
        query: Any = r.query
        r = query.order_by(abs_(Nodes.id)).cte("tree", recursive=True)
    if is_sqlite(db):
        with pytest.raises(QueryError, match="cannot read the recursive CTE"):
            db.with_(r).select(r.c("id", int)).from_(r).to_sql()


async def test_a_recursive_cte_may_be_read_in_a_union(any_db: Database) -> None:
    # Outside its own body it is a table like any other, in a subquery too.
    db = any_db
    r = tree(db, lambda r: below(db, r))
    ids = db.select({"id": r.c("id", int)}).from_(r)
    query = db.with_(r).select({"id": r.c("id", int)}).from_(r).where(eq(r.c("d", int), 0))
    both = query.union_all(ids.where(eq(r.c("d", int), 1)).order_by(r.c("id", int)).limit(1))
    assert {row["id"] for row in await both} == {1, 2}


# -- UNION, INTERSECT, EXCEPT ---------------------------------------------------------


async def test_set_operations_apply_as_written(any_db: Database) -> None:
    db = any_db

    def ids(*values: int) -> Any:
        return db.select(Nodes.id).from_(Nodes).where(in_(Nodes.id, values))

    cases = [  # INTERSECT binds more tightly in PostgreSQL, and not in SQLite
        (ids(1, 2).union(ids(3)).intersect(ids(3, 4)), [3]),
        (ids(1, 2).union(ids(3).intersect(ids(3, 4))), [1, 2, 3]),
        (ids(1, 2, 3).except_(ids(2)).union_all(ids(2)), [1, 2, 3]),
        (ids(1, 2, 3).except_(ids(2).union_all(ids(3))), [1]),
        (ids(1, 2).union_all(ids(1)).union(ids(2)), [1, 2]),
        (ids(1, 2).union(ids(2).union_all(ids(2))), [1, 2]),
        # each query with its own limit, and one for all
        (ids(1, 2).order_by(desc(Nodes.id)).limit(1).union_all(ids(3, 4).limit(1)), [2, 3]),
        (ids(1, 2).union_all(ids(3, 4)).order_by(desc(Nodes.id)).limit(3).offset(1), [1, 2, 3]),
        (ids(1).union_all(ids(5)).order_by(Nodes.id).limit(1).union_all(ids(2)), [1, 2]),
    ]
    for query, expected in cases:
        assert sorted(i for (i,) in await query) == expected


async def test_union_order_by_a_column_name_of_two_tables(any_db: Database) -> None:
    # The name means the output column, not one of the tables of a query in the UNION.
    db = any_db
    parent = db.select({"id": Nodes.parent_id, "x": Nodes.id}).from_(Nodes)
    rows = (
        await parent.where(ne(Nodes.id, 1))
        .union_all(
            db.select({"id": Nodes.id, "x": Nodes.parent_id}).from_(Nodes).where(eq(Nodes.id, 3))
        )
        .order_by(desc(Nodes.parent_id), Nodes.id)
    )
    assert [(r["id"], r["x"]) for r in rows] == [(3, 1), (2, 4), (2, 5), (1, 2), (1, 3)]


# -- long chains ----------------------------------------------------------------------


@pytest.mark.parametrize("size", [40, 60, 1100, 5000])
async def test_long_conditions(any_db: Database, size: int) -> None:
    # A RecursionError after a few hundred rounds; SQLite allows 1000 levels of nesting.
    db = any_db
    query = db.select(Nodes.id).from_(Nodes)
    chained, left, right = query, eq(Nodes.id, 1), eq(Nodes.id, 1)
    for i in range(size):
        chained = chained.where(ne(Nodes.id, i + 2 if i < 3 else -i))
        left = or_(left, eq(Nodes.id, 2 if i == size // 2 else -i))
        right = or_(eq(Nodes.id, 2 if i == size // 2 else -i), right)
    raw = and_(*(sql("{} = 1 OR {} = 2 -- x", Nodes.id, Nodes.id) for _ in range(min(size, 200))))
    assert sorted(await chained) == [(1,), (5,)]
    assert sorted(await query.where(left)) == [(1,), (2,)]
    assert sorted(await query.where(right)) == [(1,), (2,)]
    assert sorted(await query.where(raw)) == [(1,), (2,)]
    flat = or_(*(eq(Nodes.id, i) for i in range(2, size)))
    assert sorted(await query.where(and_(flat, chained.where_))) == [(5,)]


@pytest.mark.parametrize("size", [3, 450, 1300])
async def test_long_unions(any_db: Database, size: int) -> None:
    db = any_db
    one_row = db.select(Nodes.id).from_(Nodes).where(eq(Nodes.id, 1))
    query = one_row.union_all(one_row)
    for _ in range(size - 1):
        query = query.union_all(one_row)
    assert len(await query) == size + 1
    last = query.union_all(db.select(Nodes.id).from_(Nodes).where(eq(Nodes.id, 5)))
    assert await last.order_by(desc(Nodes.id)).limit(2) == [(5,), (1,)]


# -- parameters -----------------------------------------------------------------------


async def test_too_many_parameters(any_db: Database) -> None:
    db = any_db
    query = db.select(Nodes.id).from_(Nodes)
    assert len(await query.where(in_(Nodes.id, range(32766)))) == 5
    with pytest.raises(QueryError, match=r"parameters; .* allows at most"):
        await query.where(in_(Nodes.id, range(300_000)))
    # insert_many() splits its rows, and a placeholder list is one parameter.
    await db.insert_many(Nodes, [{"id": i, "parent_id": -1} for i in range(10, 20_010)])
    [(found,)] = await db.select(count()).from_(Nodes).where(eq(Nodes.parent_id, -1))
    assert found == 20_000
    many_ids = query.where(in_(Nodes.id, placeholder("ids"))).prepare()
    assert len(await many_ids.execute(ids=list(range(300_000)))) == 20_005


# -- rows and relations ---------------------------------------------------------------


async def test_left_joined_row_with_null_columns_is_kept(any_db: Database) -> None:
    db = any_db
    await db.insert(Mails).values([{"note": None, "from_id": None, "to_id": 2}])
    rows = await (
        db.select(Nodes, Mails)
        .from_(Nodes)
        .left_join(Mails, eq(Mails.to_id, Nodes.id))
        .where(in_(Nodes.id, [1, 2]))
        .order_by(Nodes.id)
    )
    assert [mail and (mail.note, mail.to_id) for _, mail in rows] == [None, (None, 2)]


async def test_two_relations_to_one_table_and_to_itself(any_db: Database) -> None:
    db = any_db
    await db.insert(Mails).values(
        [
            {"note": "a", "from_id": 2, "to_id": 1},
            {"note": "b", "from_id": 2, "to_id": 3},
            {"note": "c", "from_id": 1, "to_id": 2},
        ]
    )
    node = await db.query(Nodes).find_first(
        where=eq(Nodes.id, 2),
        with_={
            "sent": {"order_by": Mails.note, "with_": {"sender": True, "receiver": True}},
            "received": True,
            "parent": {"with_": {"children": {"order_by": desc(Nodes.id)}}},
            "children": {"order_by": desc(Nodes.id), "limit": 1, "offset": 1},
        },
    )
    assert node is not None and node.parent is not None
    assert [
        (m.note, m.sender and m.sender.id, m.receiver and m.receiver.id) for m in node.sent
    ] == [("a", 2, 1), ("b", 2, 3)]
    assert [m.note for m in node.received] == ["c"]
    assert (node.parent.id, [c.id for c in node.parent.children]) == (1, [3, 2])
    assert [c.id for c in node.children] == [4]


async def test_a_composite_key_through_a_junction_table(any_db: Database) -> None:
    db = any_db
    await db.insert(Rooms).values([{"site": s, "nr": n, "name": f"{s}{n}"} for s, n in KEYS])
    await db.insert(Stays).values(
        [{"site": s, "nr": n, "guest_id": g} for s, n, g in ((1, 2, 4), (1, 2, 5), (2, 1, 3))]
    )
    rooms = await db.query(Rooms).find_many(
        order_by=[Rooms.site, Rooms.nr],
        with_={"guests": {"order_by": Stays.guest_id, "with_": {"guest": True, "room": True}}},
    )
    assert [
        (r.name, [(s.guest and s.guest.id, s.room and s.room.name) for s in r.guests])
        for r in rooms
    ] == [("11", []), ("12", [(4, "12"), (5, "12")]), ("21", [(3, "21")])]


KEYS = ((1, 1), (1, 2), (2, 1))


async def test_json_values_that_are_not_objects(any_db: Database) -> None:
    db = any_db
    table: Any = LiteDocs if is_sqlite(db) else Docs
    values: list[Any] = ["text", "", '"q"', "1", 0, 1.5, True, False, [], {}, [None], [[]]]
    for i, value in enumerate(values):
        await db.insert(table).values(id=i, doc=value)
        found = await db.select(table.id, table.doc).from_(table).where(eq(table.doc, value))
        assert [(i, repr(value))] == [(n, repr(doc)) for n, doc in found]


async def test_an_explicit_none_is_not_a_missing_value(any_db: Database) -> None:
    db = any_db
    rows = [{"site": 1, "nr": 1, "name": None}, {"site": 1, "nr": 2}]
    if is_sqlite(db):  # VALUES has no DEFAULT there
        with pytest.raises(QueryError, match="matching fields"):
            await db.insert(Rooms).values(rows)
        await db.insert_many(Rooms, rows)
    else:
        await db.insert(Rooms).values(rows)
    names = await db.select(Rooms.name).from_(Rooms).order_by(Rooms.nr)
    assert names == [(None,), ("free",)]


# -- PostgreSQL only ------------------------------------------------------------------


class Items(Table, name="items", schema="sc_a"):
    id = integer().primary_key()
    parts = many(lambda: OtherItems)


class OtherItems(Table, name="items", schema="sc_b"):
    id = integer().primary_key()
    item_id = integer()
    item = one(lambda: Items, fields=lambda: [OtherItems.item_id], references=lambda: [Items.id])


async def test_tables_of_one_name_nested(pg_url: str) -> None:
    async with await Database.connect(pg_url, schema=[Items, OtherItems]) as db:
        for schema in ("sc_a", "sc_b"):
            await db.execute(sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
            await db.execute(sql(f"CREATE SCHEMA {schema}"))
            await db.execute(sql(f"CREATE TABLE {schema}.items (id int PRIMARY KEY, item_id int)"))
        try:
            await db.insert(Items).values([{"id": 1}, {"id": 2}])
            await db.insert(OtherItems).values([{"id": 2, "item_id": 1}, {"id": 1, "item_id": 1}])
            rows = await db.query(Items).find_many(
                order_by=Items.id,
                with_={"parts": {"order_by": OtherItems.id, "with_": {"item": True}}},
            )
            assert [(r.id, [(p.id, p.item and p.item.id) for p in r.parts]) for r in rows] == [
                (1, [(1, 1), (2, 1)]),
                (2, []),
            ]
            pairs = (
                db.select(Items, OtherItems)
                .from_(Items)
                .left_join(OtherItems, eq(OtherItems.item_id, Items.id))
                .order_by(Items.id, OtherItems.id)
            )
            assert [(a.id, b and b.id) for a, b in await pairs] == [(1, 1), (1, 2), (2, None)]
        finally:
            await db.execute(sql("DROP SCHEMA sc_a, sc_b CASCADE"))


LATE = dt.datetime(2024, 1, 1, 23, 30, tzinfo=dt.timezone(dt.timedelta(hours=-5)))


class Days(Table, name="sc_days"):
    id = integer().primary_key()
    day = date()
    days = array(date())
    own = custom("date", py_type=dt.date)
    auto = date().default_fn(lambda: AUTO[0])
    touched = date().on_update(lambda: AUTO[0])


AUTO = [dt.date(2024, 5, 5)]


class DayModel(pydantic.BaseModel):
    id: int = 2
    day: dt.date | dt.datetime


@pytest.fixture
async def days(pg_url: str) -> AsyncGenerator[Database]:
    async with await Database.connect(pg_url, schema=[Days, *SHARED], pool_size=2) as db:
        await db.execute(sql("DROP TABLE IF EXISTS sc_days"))
        await db.execute(
            sql(
                "CREATE TABLE sc_days (id int PRIMARY KEY, day date, days date[], own date, "
                "auto date, touched date)"
            )
        )
        await db.insert(Days).values(id=1, day=dt.date(2024, 1, 1))
        yield db
        AUTO[0] = dt.date(2024, 5, 5)
        await db.execute(sql("DROP TABLE sc_days"))


def bad(value: Any) -> Any:  # a wrong type, as untyped code passes it
    return value


WRITES: dict[str, Callable[[Database], Awaitable[object]]] = {
    "insert": lambda db: db.insert(Days).values(id=2, day=bad(LATE)),
    "naive": lambda db: db.insert(Days).values(id=2, day=bad(LATE.replace(tzinfo=None))),
    "midnight": lambda db: db.insert(Days).values(id=2, day=bad(dt.datetime(2024, 1, 1))),
    "array": lambda db: db.insert(Days).values(id=2, days=[dt.date(2024, 1, 1), LATE]),
    "nested array": lambda db: db.insert(Days).values(id=2, days=[[LATE]]),
    "custom": lambda db: db.insert(Days).values(id=2, own=bad(LATE)),
    "model": lambda db: db.insert(Days).values(DayModel(id=2, day=LATE)),
    "insert_many": lambda db: db.insert_many(Days, [{"id": 2, "day": LATE}]),
    "copy_into": lambda db: db.copy_into(Days, [{"id": 2, "day": LATE}]),
    "update": lambda db: db.update(Days).set(day=bad(LATE)).where(eq(Days.id, 1)),
    "upsert": lambda db: (
        db.insert(Days).values(id=1).on_conflict_do_update(target=Days.id, set_={"day": LATE})
    ),
    "placeholder": lambda db: (
        db.insert(Days).values(id=2, day=placeholder("d")).prepare().execute(d=LATE)
    ),
    "merge": lambda db: (
        db.merge(Days)
        .using(Nodes)
        .on(eq(Days.id, Nodes.id))
        .when_not_matched_then_insert({"id": 2, "day": LATE})
    ),
}


@pytest.mark.parametrize("name", WRITES)
async def test_a_datetime_is_not_stored_as_a_date(days: Database, name: str) -> None:
    # It lost its time without an error: datetime is a subclass of date.
    with pytest.raises(QueryError, match="expects date; got datetime"):
        await WRITES[name](days)
    assert await days.select(Days.id, Days.day).from_(Days) == [(1, dt.date(2024, 1, 1))]


async def test_python_defaults_of_a_date_column(days: Database) -> None:
    AUTO[0] = LATE
    with pytest.raises(QueryError, match="expects date; got datetime"):
        await days.insert(Days).values(id=2)
    with pytest.raises(QueryError, match="expects date; got datetime"):
        await days.update(Days).set(id=3).where(eq(Days.id, 1))
    with pytest.raises(QueryError, match="expects date; got datetime"):
        date().default(LATE)


async def test_documented_casts(any_db: Database) -> None:
    # The workarounds of the queries guide: they must keep working.
    db = any_db
    rows = [(1, 0), (2, 1), (3, 1), (4, 2), (5, 2)]
    start = db.select({"id": Nodes.id, "d": cast(sql("0"), bigint())}).from_(Nodes)
    r = tree(db, lambda r: below(db, r), start.where(is_null(Nodes.parent_id)))
    assert await read(db, r) == rows
    if not is_sqlite(db):
        ago = cast(placeholder("ago"), interval())
        recent = db.select(count()).from_(Nodes).where(lt(now() - ago, now())).prepare()
        assert await recent.execute(ago=dt.timedelta(days=7)) == [(5,)]
    # An expression with a value: the same object in SELECT and GROUP BY.
    group = Nodes.id / 2
    halves = await db.select(group, count()).from_(Nodes).group_by(group).order_by(group)
    assert halves == [(0, 1), (1, 2), (2, 2)]
    if not is_sqlite(db):
        with pytest.raises(DatabaseError, match="GROUP BY"):
            await db.select(Nodes.id / 2, count()).from_(Nodes).group_by(Nodes.id / 2)


def test_types_a_column_takes() -> None:
    column: ColumnBase = date()
    assert column.takes(dt.date(2024, 1, 1)) and not column.takes(LATE)
    assert custom("x", py_type=dt.datetime).takes(LATE)
    assert custom("x").takes(LATE) and custom("x").takes(True)
    assert not integer().takes(True)
