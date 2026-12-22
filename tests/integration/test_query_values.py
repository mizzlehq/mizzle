"""Values next to expressions: dates, subclasses of float and datetime, custom types."""

import datetime as dt
import enum
from collections.abc import AsyncGenerator
from dataclasses import dataclass

import pytest
from pydantic import BaseModel

from mizzle import (
    Database,
    QueryError,
    Table,
    coalesce,
    current_date,
    date_trunc,
    eq,
    in_,
    lt,
    max_,
    now,
    placeholder,
    sql,
    to_date,
)
from mizzle.pg import array, custom, date, integer, pg_enum, serial


class Rate(float, enum.Enum):
    LOW = 1.5
    HIGH = 2.5


@dataclass
class Pt:
    x: int
    y: int


class Things(Table, name="qv_things"):
    id = serial().primary_key()
    day = date()
    rate = pg_enum(Rate, type_name="qv_rate")
    attrs = custom("jsonb", py_type=dict[str, int], encode=lambda v: v)
    either = custom("int4", py_type=int | str)  # pyright: ignore[reportArgumentType]
    pts = array(custom("int4", py_type=Pt, encode=lambda p: p.x))


class Near(Table, name="qv_same"):
    id = integer().primary_key()


class Far(Table, name="qv_same", schema="qv_other"):
    id = integer().primary_key()


DDL = """
DROP SCHEMA IF EXISTS qv_other CASCADE; DROP TABLE IF EXISTS qv_things, qv_same;
DROP TYPE IF EXISTS qv_rate; CREATE TYPE qv_rate AS ENUM ('1.5', '2.5');
CREATE TABLE qv_things (id serial PRIMARY KEY, day date, rate qv_rate,
  attrs jsonb, either int, pts int[]);
CREATE TABLE qv_same (id int PRIMARY KEY); CREATE SCHEMA qv_other;
CREATE TABLE qv_other.qv_same (id int PRIMARY KEY)
"""


@pytest.fixture
async def db(pg_url: str) -> AsyncGenerator[Database]:
    async with await Database.connect(pg_url, schema=[Things, Near, Far]) as database:
        for statement in DDL.split(";"):
            await database.execute(sql(statement))
        yield database


async def test_a_date_expression_refuses_a_datetime(db: Database) -> None:
    """The driver dropped the time: current_date() < today 12:00 was false."""
    noon = dt.datetime.combine(dt.date.today(), dt.time(12))
    await db.insert(Things).values(day=dt.date(2024, 5, 4))
    days = db.select({"day": sql("day"), "typed": to_date("2024-05-04", "YYYY-MM-DD")})
    s = days.from_(Things).subquery("s")
    for expr in (
        current_date(),
        to_date("2024-05-10", "YYYY-MM-DD"),
        s.c("day", dt.date),
        max_(s.c("day", dt.date)),
        coalesce(s.c("typed", dt.date), current_date()),
    ):
        with pytest.raises(QueryError, match="a date expression expects date; got datetime"):
            db.select(Things.id).from_(Things).where(lt(expr, noon)).to_sql()
    prepared = db.select(s.c("day", dt.date)).from_(s)
    query = prepared.where(eq(s.c("day", dt.date), placeholder("d"))).prepare()
    assert len(await query.execute(d=dt.date(2024, 5, 4))) == 1
    with pytest.raises(QueryError, match="expects date; got datetime"):
        await query.execute(d=dt.datetime(2024, 5, 4, 15))
    found = db.select(Things.id).from_(Things)
    assert len(await found.where(lt(Things.day, current_date()))) == 1
    assert len(await found.where(lt(to_date("2024-05-10", "YYYY-MM-DD"), noon.date()))) == 1
    assert len(await found.where(lt(now(), noon + dt.timedelta(days=9)))) == 1


async def test_date_trunc_of_a_date_is_a_timestamp(db: Database) -> None:
    await db.insert(Things).values(day=dt.date(2024, 5, 4))
    month = date_trunc("month", Things.day)
    first = (await db.select(month).from_(Things))[0][0]
    assert first is not None
    assert (first.year, first.month, first.day) == (2024, 5, 1)
    found = db.select(Things.id).from_(Things)
    assert await found.where(eq(month, first)) == [(1,)]
    assert await found.where(eq(coalesce(month, first), first)) == [(1,)]
    assert await found.where(in_(month, [first])) == [(1,)]


async def test_values_of_a_subclass_are_accepted_in_filters(db: Database) -> None:
    await db.insert(Things).values(rate=Rate.HIGH)
    found = db.select(Things.id).from_(Things)
    assert await found.where(eq(Things.rate, Rate.HIGH)) == [(1,)]
    assert await found.where(in_(Things.rate, [Rate.LOW, Rate.HIGH])) == [(1,)]
    query = found.where(eq(Things.rate, placeholder("r"))).prepare()
    assert await query.execute(r=Rate.HIGH) == [(1,)]


async def test_custom_py_type_with_parameters(db: Database) -> None:
    await db.insert(Things).values(attrs={"a": 1}, either=3)
    assert await db.select(Things.attrs, Things.either).from_(Things) == [({"a": 1}, 3)]
    with pytest.raises(QueryError, match=r"Things\.attrs expects dict; got int"):
        await db.insert(Things).values({"attrs": 1})


async def test_model_with_a_nested_array_of_dataclasses(db: Database) -> None:
    class New(BaseModel):
        pts: list[list[Pt]]

    await db.insert(Things).values(New(pts=[[Pt(1, 2)], [Pt(3, 4)]]))
    assert await db.select(sql("pts::text")).from_(Things) == [("{{1},{3}}",)]


async def test_tables_of_one_name_in_two_schemas_in_any_order(db: Database) -> None:
    for query in (
        db.select(Near.id).from_(Near).join(Far, eq(Far.id, Near.id)),
        db.select(Near.id).from_(Far).join(Near, eq(Far.id, Near.id)),
    ):
        with pytest.raises(QueryError, match="Give one of the two another name"):
            query.to_sql()
    assert await db.select(Far.id).from_(Far).join(Near, sql("true")) == []


async def test_long_union_that_shares_a_cte(db: Database) -> None:
    await db.insert(Things).values(day=None)
    ct = db.select({"id": Things.id}).from_(Things).cte("ct")
    one = db.select(ct.c("id", int)).from_(ct)
    query = db.with_(ct).select(ct.c("id", int)).from_(ct).union_all(one)
    for _ in range(600):
        query = query.union_all(one)
    assert len(await query) == 602
