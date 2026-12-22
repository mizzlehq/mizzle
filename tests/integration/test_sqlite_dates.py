"""Values of an unknown type next to dates, and what SQLite versions do differently."""

import datetime as dt
from collections.abc import AsyncIterator
from typing import Any

import pytest

from mizzle import (
    Database,
    QueryError,
    Table,
    coalesce,
    current_date,
    eq,
    func,
    greatest,
    gt,
    in_,
    is_distinct_from,
    is_not_distinct_from,
    many,
    not_in,
    one,
    placeholder,
    sql,
)
from mizzle import cast as sql_cast
from mizzle.sqlite import create_all, custom, date, integer, text, timestamp


class Moments(Table, name="moments"):
    id = integer().primary_key()
    d = date()
    t = timestamp()
    z = timestamp(tz=True)
    x = custom("DATETIME")  # as `mizzle pull` writes a column of another program
    s = text()


FIVE = dt.datetime(2024, 1, 2, 5)
DAY = dt.date(2024, 1, 3)
MIDNIGHT = dt.datetime(2024, 1, 3)


@pytest.fixture
async def db() -> AsyncIterator[Database]:
    async with await Database.connect("sqlite:///:memory:", schema=[Moments]) as db:
        await create_all(db)
        await db.insert(Moments).values(
            [
                {"id": 1, "d": dt.date(2024, 1, 2), "t": FIVE, "x": "2024-01-02 05:00:00"},
                {"id": 2, "d": DAY, "t": MIDNIGHT, "x": None},
                {"id": 3, "d": DAY, "t": MIDNIGHT, "x": "2024-01-03 00:00:00"},
            ]
        )
        yield db


async def test_a_date_mixed_with_an_unknown_type_can_have_a_time(db: Database) -> None:
    ids = db.select(Moments.id).from_(Moments).order_by(Moments.id)
    t: Any = Moments.t
    d: Any = Moments.d
    raw: Any = sql("datetime({})", Moments.t)
    for mixed in (coalesce(Moments.x, d), coalesce(raw, d), coalesce(func("datetime", t), d)):
        assert await ids.where(eq(t, mixed)) == [(1,), (2,), (3,)]
        assert await ids.where(eq(d, mixed)) == [(2,), (3,)]
        assert await ids.where(gt(mixed, d)) == [(1,)]
        assert await ids.where(in_(d, db.select(mixed).from_(Moments))) == [(2,), (3,)]
        with pytest.raises(QueryError, match="an unknown type - date"):
            await db.select(mixed - d).from_(Moments)
        day = sql_cast(mixed, date())
        assert await db.select(day).from_(Moments).where(eq(Moments.id, 1)) == [
            (dt.date(2024, 1, 2),)
        ]
    listed = ids.where(in_(coalesce(d, Moments.x), placeholder("days"))).prepare()
    assert await listed.execute(days=[DAY]) == [(2,), (3,)]


async def test_a_date_mixed_with_an_unknown_type_is_read(db: Database) -> None:
    x: Any = Moments.x
    d: Any = Moments.d
    two = db.select(coalesce(x, d), greatest(x, d), coalesce(x, current_date())).from_(Moments)
    assert await two.where(eq(Moments.id, 1)) == [(FIVE, FIVE, FIVE)]
    union = db.select(d).from_(Moments).union(db.select(x).from_(Moments))
    assert (FIVE,) in await union
    await db.update(Moments).set(t=coalesce(x, d)).all_rows()
    stored = await db.execute(sql("SELECT t FROM moments ORDER BY id"))
    assert [r["t"] for r in stored] == [
        "2024-01-02 05:00:00",
        "2024-01-03 00:00:00",
        "2024-01-03 00:00:00",
    ]


async def test_a_moment_outside_the_years_in_utc_is_refused(db: Database) -> None:
    low = dt.datetime(1, 1, 1, tzinfo=dt.timezone(dt.timedelta(hours=5)))
    with pytest.raises(QueryError, match="outside the years 1 to 9999"):
        await db.insert(Moments).values(id=9, z=low)


async def test_distinct_from_without_the_keyword(db: Database) -> None:
    ids = db.select(Moments.id).from_(Moments).order_by(Moments.id)
    query = ids.where(is_distinct_from(Moments.x, None))
    assert await query == [(1,), (3,)]
    assert "DISTINCT" not in query.to_sql()[0]  # SQLite before 3.39 cannot read it
    assert await ids.where(is_not_distinct_from(Moments.x, None)) == [(2,)]


async def test_a_prepared_list_with_a_nul_character(db: Database) -> None:
    await db.update(Moments).set(s="a\0b").where(eq(Moments.id, 1))
    await db.update(Moments).set(s="a").where(eq(Moments.id, 2))
    ids = db.select(Moments.id).from_(Moments)
    assert await ids.where(in_(Moments.s, placeholder("s"))).prepare().execute(s=["a\0b"]) == [(1,)]
    assert await ids.where(not_in(Moments.s, placeholder("s"))).prepare().execute(s=["a\0b"]) == [
        (2,)
    ]


async def test_a_nested_row_of_many_columns() -> None:
    class Owners(Table, name="owners"):
        id = integer().primary_key()
        rows = many(lambda: Wide)

    owner = integer().references(lambda: Owners.id)
    columns: dict[str, Any] = {f"c{i}": text() if i % 2 else integer() for i in range(230)}
    relation = one(lambda: Owners, fields=[owner], references=lambda: [Owners.id])
    names = {"id": integer().primary_key(), "owner": owner, **columns, "parent": relation}
    meta: Any = type(Table)
    Wide = meta("Wide", (Table,), names, name="wide")
    async with await Database.connect("sqlite:///:memory:", schema=[Owners, Wide]) as db:
        await create_all(db)
        await db.insert(Owners).values(id=1)
        await db.insert(Wide).values(id=1, owner=1, c0=7, c1='a "b", c', c229="end")
        [found] = await db.query(Owners).find_many(with_={"rows": True})
        row: Any = found.rows[0]
        assert (row.c0, row.c1, row.c2, row.c229) == (7, 'a "b", c', None, "end")
