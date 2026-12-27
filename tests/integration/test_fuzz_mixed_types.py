"""Integers next to floats, dates next to timestamps: SQLite gives the common type, as
PostgreSQL does. Random expressions run on both and through a Python model; the cases below
them are the ones a model does not cover."""

import asyncio
import datetime as dt
import math
import os
import sqlite3
import time
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import suppress
from dataclasses import dataclass
from decimal import Decimal
from typing import cast, final

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from mizzle import (
    Database,
    QueryError,
    Session,
    Table,
    abs_,
    array_agg,
    avg,
    case_,
    ceil,
    coalesce,
    concat,
    count,
    eq,
    excluded,
    exp,
    floor,
    func,
    greatest,
    gt,
    in_,
    is_null,
    lag,
    least,
    ln,
    log,
    lt,
    max_,
    not_in,
    nullable,
    nullif,
    placeholder,
    power,
    sign,
    sql,
    sqrt,
)
from mizzle import cast as sql_cast
from mizzle import mysql as my
from mizzle import sqlite as lite
from mizzle.core.query.select import Select
from mizzle.core.sql.nodes import Expr
from mizzle.pg import date, double_precision, integer, numeric, timestamp
from tests.integration.fuzz_db import (
    BACKENDS,
    backend_url,
    is_mysql,
    is_postgres,
    is_sqlite,
    run_ddl,
)


@final
class Items(Table, name="fuzz_mixed"):
    id = integer().primary_key()
    a = integer()
    b = integer()
    x = double_precision()
    t = timestamp()
    d = date()
    e = date()


@final
class LiteItems(Table, name="fuzz_mixed"):
    id = lite.integer().primary_key()
    a = lite.integer()
    b = lite.integer()
    x = lite.real()
    t = lite.timestamp()
    d = lite.date()
    e = lite.date()


@final
class MyItems(Table, name="fuzz_mixed"):
    id = my.integer().primary_key()
    a = my.integer()
    b = my.integer()
    x = my.double_precision()
    t = my.timestamp()
    d = my.date()
    e = my.date()


DDL = """
DROP TABLE IF EXISTS fuzz_mixed;
CREATE TABLE fuzz_mixed (id integer PRIMARY KEY, a integer, b integer, x double precision,
                         t timestamp, d date, e date);
"""

type Value = float | dt.date
type Row = dict[str, Value | None]
type Mixed = Expr[float | None]  # or of a date or datetime: they are mixed on purpose
type Moment = Expr[dt.datetime | None]


def table_of(db: Database) -> type[Items]:
    if is_postgres(db):
        return Items
    return cast("type[Items]", LiteItems if is_sqlite(db) else MyItems)


# -- the model -----------------------------------------------------------------------


@dataclass(frozen=True)
class Term:
    """``wide``: a float or a timestamp, not an integer or a date."""

    build: Callable[[type[Items]], Mixed]
    moment: bool
    wide: bool
    eval: Callable[[Row], Value | None]
    text: str

    def __repr__(self) -> str:
        return self.text


def widen(value: Value | None, wide: bool = True) -> Value | None:
    if value is None or not wide or isinstance(value, dt.datetime):
        return value
    if isinstance(value, dt.date):
        return dt.datetime.combine(value, dt.time())
    return float(value)


def key(value: Value) -> float:
    wide = widen(value)
    if isinstance(wide, dt.datetime):
        return (wide - dt.datetime(2000, 1, 1)) / dt.timedelta(microseconds=1)
    return cast(float, wide)


def column(name: str) -> Term:
    return Term(
        lambda T: cast(Mixed, getattr(T, name)),
        name in "tde",
        name in "xt",
        lambda r: r[name],
        name,
    )


def _either_day(T: type[Items]) -> Mixed:
    """d, else e by a function whose type mizzle does not know."""
    name, args = ("date", (T.e,)) if T is not Items else ("date_larger", (T.e, T.e))
    return cast(Mixed, coalesce(T.d, func[dt.date | None](name, *args)))


EITHER_DAY = Term(_either_day, True, False, lambda r: r["e"] if r["d"] is None else r["d"], "d|e")


def _declared(name: str, larger: str) -> Term:
    """A float or datetime column by a function that only its declared type describes."""

    def build(T: type[Items]) -> Mixed:
        col = cast(Mixed, getattr(T, name))
        args = ("ifnull" if T is not Items else larger, col, col)
        if name == "t":
            return cast(Mixed, cast(object, func[dt.datetime | None](*args)))
        return func[float | None](*args)

    return Term(build, name == "t", True, lambda r: r[name], f"f({name})")


DECLARED_TIME, DECLARED_FLOAT = _declared("t", "timestamp_larger"), _declared("x", "float8larger")


def pair(name: str, x: Term, y: Term) -> Term:
    wide = x.wide or y.wide

    def build(T: type[Items]) -> Mixed:
        left, right = x.build(T), y.build(T)
        match name:
            case "case":
                return case_().when(is_null(T.a), left).else_(right)
            case "coalesce":
                return coalesce(left, right)
            case "nullif":
                return nullif(left, right)
            case "greatest":
                return greatest(left, right)
            case _:
                return least(left, right)

    def model(r: Row) -> Value | None:
        left, right = widen(x.eval(r), wide), widen(y.eval(r), wide)
        present = [v for v in (left, right) if v is not None]
        match name:
            case "case":
                return left if r["a"] is None else right
            case "coalesce":
                return present[0] if present else None
            case "nullif":
                return None if left == right else x.eval(r) if x.moment else left
            case "greatest":
                return max(present, key=key, default=None)
            case _:
                return min(present, key=key, default=None)

    # nullif() of a date compares it with a timestamp, and returns the date.
    result = x.wide if name == "nullif" and x.moment else wide
    return Term(build, x.moment, result, model, f"{name}({x}, {y})")


def arithmetic(op: str, x: Term, y: Term) -> Term:
    wide = x.wide or y.wide

    def build(T: type[Items]) -> Mixed:
        left, right = x.build(T), y.build(T)
        match op:
            case "+":
                return left + right
            case "-":
                return left - right
            case "*":
                return left * right
            case _:
                return left / nullif(right, 0)

    def model(r: Row) -> Value | None:
        left = cast("float | None", widen(x.eval(r), wide))
        right = cast("float | None", widen(y.eval(r), wide))
        if left is None or right is None or (op == "/" and right == 0):
            return None
        match op:
            case "+":
                return left + right
            case "-":
                return left - right
            case "*":
                return left * right
            case _ if wide:
                return left / right
            case _:  # truncates toward zero
                quotient = abs(left) // abs(right)
                return quotient if (left < 0) == (right < 0) else -quotient

    return Term(build, False, wide, model, f"({x} {op} {y})")


def function(name: str, x: Term) -> Term:
    def build(T: type[Items]) -> Mixed:
        value = x.build(T)
        match name:
            case "sign":
                return sign(value)
            case "ceil":
                return ceil(value)
            case "floor":
                return floor(value)
            case _:
                return sqrt(abs_(value))

    def model(r: Row) -> Value | None:
        value = cast("float | None", x.eval(r))
        if value is None:
            return None
        match name:
            case "sign":
                return float((value > 0) - (value < 0))
            case "ceil":
                return float(math.ceil(value))
            case "floor":
                return float(math.floor(value))
            case _:
                return math.sqrt(abs(value))

    return Term(build, False, True, model, f"{name}({x})")


# Alone, SQLite gives the text of a function whose type mizzle does not know.
DAY_OR_TIME = pair("coalesce", column("d"), DECLARED_TIME)
PAIRS = st.sampled_from(["case", "coalesce", "nullif", "greatest", "least"])
MOMENTS = st.recursive(
    st.sampled_from("tde").map(column) | st.sampled_from([EITHER_DAY, DAY_OR_TIME]),
    lambda c: st.builds(pair, PAIRS, c, c),
    max_leaves=4,
)
NUMBERS = st.recursive(
    st.sampled_from("abx").map(column) | st.just(DECLARED_FLOAT),
    lambda c: st.one_of(
        st.builds(pair, PAIRS, c, c),
        st.builds(arithmetic, st.sampled_from("+-*/"), c, c),
        st.builds(function, st.sampled_from(["sign", "ceil", "floor", "sqrt"]), c),
    ),
    max_leaves=5,
)
DAYS = st.none() | st.sampled_from([dt.date(2024, 1, 1), dt.date(2024, 1, 2)])
TIMES = [dt.datetime(2024, 1, 1), dt.datetime(2024, 1, 2), dt.datetime(2024, 1, 2, 5, 0, 0, 1)]
INTS = st.none() | st.integers(-3, 3)
ROWS = st.lists(
    st.fixed_dictionaries(
        {
            "a": INTS,
            "b": INTS,
            "x": st.none() | st.sampled_from([-2.5, -0.5, 0.0, 0.25, 1.5, 3.0]),
            "t": st.none() | st.sampled_from(TIMES),
            "d": DAYS,
            "e": DAYS,
        }
    ),
    max_size=6,
)


@pytest.fixture(scope="module", params=BACKENDS)
def runner(request: pytest.FixtureRequest) -> Generator[tuple[asyncio.Runner, Database]]:
    url = backend_url(request.param)
    with asyncio.Runner() as loop:
        db = loop.run(Database.connect(url, schema=[Items], pool_size=1))
        loop.run(run_ddl(db, DDL))
        yield loop, db
        loop.run(run_ddl(db, "DROP TABLE IF EXISTS fuzz_mixed"))
        loop.run(db.close())


def typed(value: Value | None) -> tuple[type, Value | None]:
    return type(value), value  # 1 and 1.0 are equal in Python


class Undo(Exception): ...


async def write(
    db: Database, T: type[Items], names: tuple[str, str], value: Mixed
) -> list[tuple[Value | None, ...]]:
    """What two columns hold after an update sets both to ``value``."""

    async def one_update(tx: Session, *names: str) -> list[tuple[Value | None, ...]]:
        await tx.update(T).set(dict.fromkeys(names, value)).all_rows()
        columns = [cast(Mixed, getattr(T, name)) for name in names]
        rows = await tx.select(*columns).from_(T).order_by(T.id)
        return cast("list[tuple[Value | None, ...]]", rows)

    if not is_mysql(db):
        return await one_update(db, *names)
    # MySQL sets one after the other: the second would read the new value of the first.
    results: list[list[tuple[Value | None, ...]]] = []
    for name in names:
        with suppress(Undo):
            async with db.transaction() as tx:
                results.append(await one_update(tx, name))
                raise Undo
    return [(a, b) for (a,), (b,) in zip(*results, strict=True)]


@settings(
    max_examples=int(os.environ.get("MIZZLE_FUZZ_EXAMPLES", "300")),
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(rows=ROWS, terms=st.tuples(NUMBERS, NUMBERS) | st.tuples(MOMENTS, MOMENTS))
def test_mixed_types_match_python(
    runner: tuple[asyncio.Runner, Database], rows: list[Row], terms: tuple[Term, Term]
) -> None:
    loop, db = runner
    T = table_of(db)
    left, right = terms
    one, two = left.build(T), right.build(T)
    stored: list[Row] = [{"id": i, **row} for i, row in enumerate(rows)]
    firsts, seconds = [left.eval(r) for r in stored], [right.eval(r) for r in stored]
    wide = left.wide or right.wide

    def query(expr: Mixed) -> Select[tuple[float | None]]:
        return db.select(expr).from_(T)

    async def scenario() -> None:
        await run_ddl(db, "DELETE FROM fuzz_mixed")
        if stored:
            await db.insert(T).values(stored)
        got = await db.select(one, two).from_(T).order_by(T.id)
        assert [(typed(a), typed(b)) for a, b in got] == [
            (typed(a), typed(b)) for a, b in zip(firsts, seconds, strict=True)
        ], terms
        if is_mysql(db):  # its UNION and EXCEPT tell -0.0 from 0.0
            assume(not any(str(value) == "-0.0" for row in got for value in row))

        compared = await db.select(eq(one, two), lt(one, two)).from_(T).order_by(T.id)
        assert compared == [
            (None, None) if a is None or b is None else (key(a) == key(b), key(a) < key(b))
            for a, b in zip(firsts, seconds, strict=True)
        ], terms

        # IN and UNION between the two.
        keys = {None if b is None else key(b) for b in seconds}
        listed = await db.select(T.id).from_(T).where(in_(one, query(two))).order_by(T.id)
        assert [i for (i,) in listed] == [
            i for i, a in enumerate(firsts) if a is not None and key(a) in keys
        ], terms
        others = await db.select(T.id).from_(T).where(not_in(one, query(two))).order_by(T.id)
        assert [i for (i,) in others] == [
            i
            for i, a in enumerate(firsts)
            if a is not None and None not in keys and key(a) not in keys
        ], terms
        for op, want in (
            (query(one).union(query(two)), set(firsts) | set(seconds)),
            (
                query(one).except_(query(two)),
                {a for a in firsts if a is None or key(a) not in keys},
            ),
        ):
            values = {typed(widen(v, wide)) for v in want}
            if op.op == "EXCEPT" and None in keys:
                values.discard(typed(None))
            result = [typed(v) for (v,) in await op]
            assert len(result) == len(set(result)) and set(result) == values, terms

        # Written to a column of each type.
        if left.moment:
            written = await write(db, T, ("t", "d"), one)
            assert written == [
                (widen(v), v.date() if isinstance(v, dt.datetime) else v) for v in firsts
            ], terms
        else:
            numbers = await write(db, T, ("x", "b"), one)
            assert [(typed(x), typed(b)) for x, b in numbers] == [
                (typed(widen(v)), typed(None if v is None else round(cast(float, v))))
                for v in firsts
            ], terms

    loop.run(scenario())


# -- single cases --------------------------------------------------------------------

D, DT, TD = dt.date, dt.datetime, dt.timedelta


@pytest.fixture(params=BACKENDS)
async def db(request: pytest.FixtureRequest) -> AsyncGenerator[Database]:
    async with await Database.connect(backend_url(request.param), schema=[Items]) as database:
        await run_ddl(database, DDL)
        await database.insert(table_of(database)).values(
            [
                {"id": 1, "a": 3, "b": 2, "x": 2.5, "t": DT(2024, 1, 2, 5), "d": D(2024, 1, 2)},
                {"id": 2, "a": -7, "b": 2, "x": 0.5, "t": DT(2024, 1, 3), "d": D(2024, 1, 3)},
            ]
        )
        yield database
        await run_ddl(database, "DROP TABLE fuzz_mixed")


async def test_concat_of_a_boolean(db: Database) -> None:
    t = table_of(db)
    texts = db.select(concat("a:", gt(t.a, 0), sql("NULL"))).from_(t).order_by(t.id)
    assert await texts == [("a:t",), ("a:f",)]


async def test_a_date_next_to_an_unknown_type_stays_a_date(db: Database) -> None:
    T = table_of(db)
    day = coalesce(T.d, cast(Expr[dt.date | None], cast(object, sql("NULL"))))
    assert await db.select(T.id).from_(T).where(eq(T.t, cast(Moment, day))) == [(2,)]
    assert await db.select(day - D(2024, 1, 1)).from_(T).order_by(T.id) == [(1,), (2,)]
    await db.update(T).set(t=day).all_rows()  # midnight, not a date as text
    assert await db.select(T.id).from_(T).where(eq(T.t, DT(2024, 1, 2))) == [(1,)]


async def test_nullif_of_an_integer_and_a_float_is_a_float(db: Database) -> None:
    T = table_of(db)
    rows = await db.select(cast(Mixed, T.b) / nullif(cast(Mixed, T.a), T.x)).from_(T).order_by(T.id)
    assert [typed(v) for (v,) in rows] == [(float, 2 / 3), (float, 2 / -7)]


async def test_a_union_inside_a_grouped_query(db: Database) -> None:
    T = table_of(db)
    rank = T.a * -1
    top = db.select(T.a).from_(T).union(db.select(T.b).from_(T)).order_by(rank).limit(2)  # 3, 2
    for query in (
        db.select(rank).from_(T).group_by(rank, T.a, T.b),
        db.select(rank).from_(T).distinct(),
    ):
        assert await query.where(in_(T.b, top)).order_by(rank) == [(-3,), (7,)]


async def test_distinct_and_nullable_with_a_placeholder(db: Database) -> None:
    T = table_of(db)
    e = coalesce(T.e, placeholder("day"))
    if is_mysql(db):  # it does not see that two expressions with a parameter are equal
        with pytest.raises(QueryError, match="placeholder"):
            db.select(e).from_(T).distinct().order_by(e).prepare()
        return
    distinct = db.select(e).from_(T).distinct().order_by(e).prepare()
    assert await distinct.execute(day=D(2024, 1, 5)) == [(D(2024, 1, 5),)]
    n = nullable(coalesce(T.a, placeholder("n")))
    grouped = db.select(n + 1).from_(T).group_by(n).order_by(n).prepare()
    assert await grouped.execute(n=1) == [(-6,), (4,)]


async def test_union_in_a_cte_has_the_common_type(db: Database) -> None:
    T = table_of(db)
    first = db.select({"i": T.id, "at": cast(Moment, T.d), "n": cast(Mixed, T.a)})
    rest = db.select({"i": T.id + 10, "at": T.t, "n": T.x}).from_(T)
    both = first.from_(T).union_all(rest)
    for source in (both.cte("u"), both.subquery("u")):
        start = db if source.inline else db.with_(source)
        at, n = source.c("at", DT), source.c("n", float)
        rows = await (
            start.select(at, at + TD(hours=1), n / 2, eq(at, DT(2024, 1, 2)), eq(n, 2.5))
            .from_(source)
            .order_by(source.c("i", int))
        )
        assert rows == [
            (DT(2024, 1, 2), DT(2024, 1, 2, 1), 1.5, True, False),
            (DT(2024, 1, 3), DT(2024, 1, 3, 1), -3.5, False, False),
            (DT(2024, 1, 2, 5), DT(2024, 1, 2, 6), 1.25, False, True),
            (DT(2024, 1, 3), DT(2024, 1, 3, 1), 0.25, False, False),
        ]
    assert await both.order_by(T.id) == [
        {"i": 1, "at": DT(2024, 1, 2), "n": 3.0},
        {"i": 2, "at": DT(2024, 1, 3), "n": -7.0},
        {"i": 11, "at": DT(2024, 1, 2, 5), "n": 2.5},
        {"i": 12, "at": DT(2024, 1, 3), "n": 0.5},
    ]


async def test_nested_and_recursive_unions_of_dates(db: Database) -> None:
    T = table_of(db)
    days = db.select(cast(Moment, T.d)).from_(T)
    last = days.order_by(T.d).limit(1).union(days.where(eq(T.id, 1))).order_by(T.d).limit(1)
    assert await db.select(T.t).from_(T).union(last).order_by(T.t) == [
        (DT(2024, 1, 2),),
        (DT(2024, 1, 2, 5),),
        (DT(2024, 1, 3),),
    ]
    in_union = in_(T.t, days.union(days))
    assert await db.select(T.id).from_(T).where(in_union) == [(2,)]
    assert [r.id for r in await db.query(T).find_many(where=in_union)] == [2]
    seed = db.select({"i": T.id, "at": T.t}).from_(T).where(eq(T.id, 1))
    steps = db.recursive("steps", seed).step(
        lambda s: (
            db.select({"i": s.c("i", int) + 1, "at": cast(Moment, T.d)})
            .from_(T)
            .join(s, eq(T.id, s.c("i", int) + 1))
        )
    )
    walked = db.with_(steps).select(steps.c("at", DT)).from_(steps)
    assert await walked.order_by(steps.c("i", int)) == [(DT(2024, 1, 2, 5),), (DT(2024, 1, 3),)]


async def test_mixed_values_written_by_upsert_and_insert_from_select(db: Database) -> None:
    T = table_of(db)
    set_ = {
        "a": greatest(cast(Mixed, excluded(T.a)), excluded(T.x)),
        "x": coalesce(cast(Mixed, excluded(T.a)), T.x) / 2,
        "d": greatest(cast(Moment, excluded(T.d)), T.t),
        "t": coalesce(cast(Moment, excluded(T.d)), T.t),
    }
    insert = db.insert(T).values(id=1, a=5, x=9.75, d=D(2024, 1, 1))
    if is_mysql(db):
        await insert.on_duplicate_key_update(set_)
    else:
        await insert.on_conflict_do_update(target=T.id, set_=set_)
    stored = db.select(T.a, T.x, T.d, T.t, greatest(cast(Moment, T.d), T.t)).from_(T)
    assert await stored.where(eq(T.id, 1)) == [
        (10, 2.5, D(2024, 1, 2), DT(2024, 1, 1), DT(2024, 1, 2))
    ]
    numbers = db.select(T.id + 10, sqrt(cast(Mixed, T.b))).from_(T)
    others = db.select(T.id + 20, cast(Mixed, T.b)).from_(T)
    await db.insert(T).from_select([T.id, T.a], numbers.union_all(others))
    assert await db.select(T.a).from_(T).where(gt(T.id, 10)).order_by(T.id) == [
        (1,),
        (1,),
        (2,),
        (2,),
    ]


async def test_functions_that_return_fractions(db: Database) -> None:
    T = table_of(db)
    for value, want in (
        (exp(T.x), 12),
        (ln(T.x), 1),
        (log(T.x, 40.0), 4),
        (power(T.x, 2.0), 6),
        (power(T.b, 2) / 3, 1),
    ):
        await db.update(T).set({"a": value}).where(eq(T.id, 1))
        assert await db.select(T.a).from_(T).where(eq(T.id, 1)) == [(want,)]
    [(logarithm, half, quotient)] = await (
        db.select(log(T.b, 8), log(T.b, 8) / 2, sql_cast(T.a + 2, numeric()) / 2)
        .from_(T)
        .where(eq(T.id, 1))
    )
    assert (logarithm, half, quotient) == (Decimal(3), Decimal("1.5"), Decimal("1.5"))
    assert isinstance(logarithm, Decimal)


async def test_average_of_intervals(db: Database) -> None:
    T = table_of(db)
    await db.update(T).set(t=DT(2024, 1, 3, 0, 0, 0, 3)).where(eq(T.id, 2))
    mean = avg(cast("Expr[int]", T.t - cast(Moment, T.d)))
    half = TD(hours=2, minutes=30, microseconds=2)
    # The same expression with and without OVER.
    assert await db.select(mean, eq(cast("Expr[object]", mean), half)).from_(T) == [(half, True)]
    spans = await db.select(mean, mean.over(order_by=T.id)).from_(T).group_by(T.id).order_by(T.id)
    assert spans == [(TD(hours=5), TD(hours=5)), (TD(microseconds=3), half)]


async def test_default_of_lag_and_a_list_placeholder(db: Database) -> None:
    T = table_of(db)
    previous = lag(cast(Mixed, T.a), 1, T.x).over(order_by=T.id)
    assert await db.select(previous / 2).from_(T).order_by(T.id) == [(1.25,), (1.5,)]
    moment = coalesce(cast(Moment, nullif(T.d, D(2024, 1, 2))), T.t)
    listed = db.select(T.id).from_(T).where(in_(moment, placeholder("at"))).order_by(T.id)
    assert await listed.prepare().execute(at=[DT(2024, 1, 2, 5), DT(2024, 1, 3)]) == [(1,), (2,)]
    distinct = db.select(count(moment, distinct=True), max_(moment)).from_(T)
    assert await distinct == [(2, DT(2024, 1, 3))]


async def test_array_of_computed_booleans(pg_url: str) -> None:
    """It was decoded as one bool."""
    async with await Database.connect(pg_url, schema=[Items]) as db:
        await run_ddl(db, DDL)
        await db.insert(Items).values([{"id": 1, "a": 1}, {"id": 2, "a": -1}])
        assert await db.select(array_agg(gt(Items.a, 0))).from_(Items) == [([True, False],)]
        await run_ddl(db, "DROP TABLE fuzz_mixed")


async def test_long_expressions_compile_in_time(db: Database) -> None:
    """The type of each term was computed twice per level, and a CASE bound all its values
    again for each value."""
    T = table_of(db)
    total: Expr[int | None] = T.a
    # An older SQLite refuses it: "parser stack overflow".
    terms = 150 if not is_sqlite(db) or sqlite3.sqlite_version_info >= (3, 46) else 50
    for _ in range(terms):
        total = total + T.b
    branches = case_().when(eq(T.id, 1), T.a)
    for i in range(300):
        branches = branches.when(eq(T.id, i + 2), i)
    start = time.perf_counter()
    rows = await db.select(total, branches).from_(T).order_by(T.id)
    assert rows == [(3 + 2 * terms, 3), (-7 + 2 * terms, 0)]
    assert time.perf_counter() - start < 2


def test_a_long_case_is_built_in_time() -> None:
    start = time.perf_counter()
    case = case_().when(eq(Items.id, 0), 0)
    for i in range(600):
        case = case.when(eq(Items.id, i), i)
    assert time.perf_counter() - start < 2
