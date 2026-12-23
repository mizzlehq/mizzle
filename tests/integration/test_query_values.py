"""Values next to expressions: dates, subclasses of float and datetime, custom types."""

import datetime as dt
import enum
import typing
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from decimal import Decimal

import pytest
from asyncpg import Point
from pydantic import BaseModel

from mizzle import (
    Database,
    QueryError,
    Table,
    any_,
    at_time_zone,
    case_,
    cast,
    coalesce,
    count,
    current_date,
    date_trunc,
    eq,
    func,
    greatest,
    gt,
    in_,
    least,
    lt,
    lte,
    max_,
    min_,
    now,
    placeholder,
    sql,
    to_date,
    to_timestamp,
)
from mizzle.core.sql.nodes import Expr
from mizzle.pg import array, custom, date, integer, pg_enum, serial, text, timestamp
from mizzle.pydantic import insert_model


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


DROP = """
DROP SCHEMA IF EXISTS qv_other CASCADE; DROP TABLE IF EXISTS qv_things, qv_same;
DROP TYPE IF EXISTS qv_rate
"""
DDL = """
CREATE TYPE qv_rate AS ENUM ('1.5', '2.5');
CREATE TABLE qv_things (id serial PRIMARY KEY, day date, rate qv_rate,
  attrs jsonb, either int, pts int[]);
CREATE TABLE qv_same (id int PRIMARY KEY); CREATE SCHEMA qv_other;
CREATE TABLE qv_other.qv_same (id int PRIMARY KEY)
"""


@pytest.fixture
async def db(pg_url: str) -> AsyncGenerator[Database]:
    async with await Database.connect(pg_url, schema=[Things, Near, Far]) as database:
        for statement in f"{DROP};{DDL}".split(";"):
            await database.execute(sql(statement))
        yield database
        for statement in DROP.split(";"):  # other tests compare the whole database
            await database.execute(sql(statement))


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


async def test_a_list_placeholder_next_to_a_computed_date(db: Database) -> None:
    await db.insert(Things).values(id=1)
    noon = dt.datetime.combine(dt.date.today(), dt.time(12))
    days = db.select({"day": coalesce(to_date("2024-01-01", "YYYY-MM-DD"), current_date())})
    day = days.from_(Things).subquery("days")
    computed = day.c("day", dt.date)
    for condition in (in_(computed, placeholder("x")), eq(computed, any_(placeholder("x")))):
        query = db.select(computed).from_(day).where(condition).prepare()
        assert await query.execute(x=[dt.date(2024, 1, 1)]) == [(dt.date(2024, 1, 1),)]
        with pytest.raises(QueryError, match="expects date"):  # its time was dropped
            await query.execute(x=[dt.datetime(2024, 1, 1, 15)])
    with pytest.raises(QueryError, match="expects date"):
        await db.select(eq(max_(current_date()).over(), noon)).from_(Things)


async def test_a_date_mixed_with_a_timestamp_takes_a_datetime(db: Database) -> None:
    await db.insert(Things).values(id=1, day=dt.date(2024, 1, 1))
    past = dt.datetime(2000, 1, 1, 12)
    utc = at_time_zone(now(), "UTC")
    for mixed in (  # the types do not allow it; PostgreSQL does
        greatest(current_date(), utc),  # pyright: ignore[reportArgumentType, reportCallIssue]
        greatest(current_date(), to_timestamp(5)),  # pyright: ignore[reportArgumentType, reportCallIssue]
        coalesce(Things.day, utc),  # pyright: ignore[reportArgumentType, reportCallIssue]
    ):
        assert await db.select(Things.id).from_(Things).where(gt(mixed, past)) == [(1,)]
    first = db.select({"a": to_date("2024-01-01", "YYYY-MM-DD")}).from_(Things)
    both = first.union_all(db.select({"a": utc}).from_(Things)).subquery("both")
    at = both.c("a", dt.datetime)
    assert len(await db.select(at).from_(both).where(gt(at, dt.datetime(2024, 1, 1, 1)))) == 1


async def test_a_grouped_expression_with_a_placeholder(db: Database) -> None:
    await db.insert(Things).values([{"day": dt.date(2024, 1, d)} for d in (1, 1, 2)])
    e = date_trunc("day", at_time_zone(cast(Things.day, timestamp()), placeholder("tz")))
    days = [dt.datetime(2024, 1, d, tzinfo=dt.UTC) for d in (1, 2)]
    grouped = db.select(e, count()).from_(Things).group_by(e).having(gt(e, days[0])).order_by(e)
    assert await grouped.prepare().execute(tz="UTC") == [(days[1], 1)]
    rolled = db.select(e, count()).from_(Things).rollup(e).order_by(e)
    rows = await rolled.prepare().execute(tz="UTC")
    assert rows == [(days[0], 2), (days[1], 1), (None, 3)]
    distinct = db.select(e).from_(Things).distinct_on(e).order_by(e)
    assert await distinct.prepare().execute(tz="UTC") == [(d,) for d in days]
    raw = sql("coalesce(day, {})", placeholder("d"))
    by_raw = db.select(raw, count()).from_(Things).group_by(raw).order_by(raw).prepare()
    assert len(await by_raw.execute(d=dt.date(2020, 1, 1))) == 2


async def test_days_added_to_a_date_refuse_a_datetime(db: Database) -> None:
    await db.insert(Things).values(id=1, day=dt.date(2024, 1, 1))
    due = Things.day + (Things.id - 1)  # pyright: ignore[reportOperatorIssue]
    rows = db.select(due).from_(Things).where(eq(due, dt.date(2024, 1, 1)))
    assert await rows == [(dt.date(2024, 1, 1),)]
    larger = func[dt.date]("date_larger", Things.day, Things.day)
    for day in (due, coalesce(due, current_date()), greatest(to_date("2020", "YYYY"), larger)):
        with pytest.raises(QueryError, match="expects date"):  # its time was dropped
            await db.select(Things.id).from_(Things).where(eq(day, dt.datetime(2024, 1, 1, 12)))


async def test_a_date_mixed_with_a_declared_datetime(db: Database) -> None:
    await db.insert(Things).values(id=1, day=dt.date(2024, 1, 1))
    at = func[dt.datetime]("timezone", "UTC", now())
    mixed = greatest(Things.day, at)  # pyright: ignore[reportArgumentType, reportCallIssue]
    assert await db.select(gt(mixed, dt.datetime(2024, 1, 1, 12))).from_(Things) == [(True,)]


async def test_a_date_mixed_with_a_nested_datetime(db: Database) -> None:
    await db.insert(Things).values(id=1, day=dt.date(2024, 1, 1))
    at = coalesce(*(func[dt.datetime]("timezone", "UTC", now()) for _ in range(2)))
    for day in (typing.cast(Expr[dt.datetime], Things.day), current_date()):
        mixed = greatest(typing.cast(Expr[dt.datetime], day), at)
        assert await db.select(gt(mixed, dt.datetime(2024, 1, 1, 12))).from_(Things) == [(True,)]


async def test_a_date_mixed_with_a_computed_datetime(db: Database) -> None:
    await db.insert(Things).values(id=1, day=dt.date(2024, 1, 1))
    noon = dt.datetime(2024, 1, 1, 12)
    at = func[dt.datetime]("timezone", "UTC", now())
    later = at + dt.timedelta(hours=1)
    for e in (
        date_trunc("hour", current_date()),
        later,
        db.select(at).from_(Things),
        at_time_zone(at, "UTC"),
    ):
        mixed = greatest(current_date(), e)  # pyright: ignore[reportArgumentType, reportCallIssue]
        query = db.select(gt(typing.cast(Expr[dt.datetime], mixed), noon)).from_(Things)
        assert await query == [(True,)]


async def test_any_of_a_date_array_refuses_a_datetime(db: Database) -> None:
    days = typing.cast(Expr[dt.datetime], any_(db.select(Things.day).from_(Things)))
    with pytest.raises(QueryError, match="expects date; got datetime"):
        await db.select(Things.id).from_(Things).where(eq(days, dt.datetime(2024, 1, 1, 12)))


async def test_a_case_of_enum_members_by_name_and_grouped(db: Database) -> None:
    low, high = Rate.LOW, Rate.HIGH
    await db.insert(Things).values(id=1, rate=low)
    for q, name in (
        (db.select(case_().when(eq(Things.id, 1), Things.rate).else_(high)), "case"),
        (db.select(case_().when(eq(Things.id, 2), high).else_(Things.rate)), "rate"),
    ):
        s = q.from_(Things).subquery("s")
        rate = s.c(name, Rate)
        assert await db.select(rate).from_(s).where(eq(rate, low)) == [(low,)]
    e = case_().when(gt(Things.id, 0), low).else_(high)
    same = db.select(count()).from_(Things).group_by(e).having(eq(max_(Things.rate), e))
    assert await same == [(1,)]


async def test_a_number_mixed_with_a_declared_float(db: Database) -> None:
    await db.insert(Things).values(id=2)
    whole = typing.cast(Expr[float], Things.id)
    half = func[float]("float8", sql("0.5"))
    mixed = least(whole, half)
    assert await db.select(mixed, eq(mixed, 0.5), gt(mixed, 1.5)).from_(Things) == [
        (0.5, True, False)
    ]
    both = db.select({"n": whole}).from_(Things).union(db.select({"n": half}).from_(Things))
    n = both.subquery("u").c("n", float)
    assert await db.select(n).from_(both.subquery("u")).where(lt(n, 1.5)) == [(0.5,)]


@pytest.mark.parametrize("bound", [True, False])
async def test_grouped_raw_sql_next_to_other_types(db: Database, bound: bool) -> None:
    await db.insert(Things).values([{"day": dt.date(2024, 1, d)} for d in (1, 1, 2)])
    first, second = dt.date(2020, 1, 1), cast(sql("'2024-01-02'"), date())
    raw = sql("coalesce({}, {})", Things.day, placeholder("d") if bound else first)
    query = (
        db.select(cast(raw, text()), count())
        .from_(Things)
        .group_by(raw)
        .having(lte(min_(Things.day), raw))
        .having(gt(second, raw))
        .order_by(raw)
    )
    values = {"d": first} if bound else {}
    assert await query.prepare().execute(**values) == [("2024-01-01", 2)]


def test_custom_type_that_pydantic_does_not_know() -> None:
    class Spots(Table, name="qv_spots"):
        at = custom("point", py_type=Point | None)  # pyright: ignore[reportArgumentType]
        path = custom("point[]", py_type=list[Point])
        days = custom("date[]", py_type=list[dt.date])

    model = insert_model(Spots)
    days = [dt.date(2024, 1, 1), None]  # any PostgreSQL array can hold NULL
    row = {"at": Point(1, 2), "path": [Point(1, 2)], "days": days}
    assert model.model_validate(row).model_dump() == row


def test_custom_type_parameters_reach_the_model() -> None:
    class Listed(Table, name="qv_listed"):
        days = custom("date[]", py_type=list[dt.date]).not_null()
        points = custom("jsonb", py_type=dict[str, int]).not_null()

    model = insert_model(Listed)
    good = model.model_validate_json('{"days": ["2024-01-01"], "points": {"a": 1}}')
    assert good.model_dump() == {"days": [dt.date(2024, 1, 1)], "points": {"a": 1}}
    for bad in ('{"days": ["zz"], "points": {}}', '{"days": [], "points": {"a": "q"}}'):
        with pytest.raises(ValueError, match="validation error"):
            model.model_validate_json(bad)


async def test_a_declared_decimal_next_to_an_integer_column(db: Database) -> None:
    # The pair took the type of the integer column, which refused a Decimal.
    await db.insert(Things).values(id=1, day=dt.date(2024, 1, 1))
    half = func[Decimal]("numeric_mul", sql("0.5"), Things.id)
    for pair in (coalesce(half, typing.cast(Expr[Decimal], Things.id)), half):
        query = db.select(pair).from_(Things).where(lt(pair, Decimal("0.75")))
        assert await query == [(Decimal("0.5"),)]
