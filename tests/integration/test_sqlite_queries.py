"""Queries that SQLite reads in its own way: names, long expressions, typed functions."""

import datetime as dt
import functools
import operator
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest

from mizzle import (
    CheckViolation,
    Database,
    DatabaseError,
    QueryError,
    Table,
    alias,
    between,
    cast,
    check,
    eq,
    exists,
    func,
    gt,
    in_,
    mod,
    sql,
)
from mizzle.core.schema.constraints import Constraint
from mizzle.sqlite import boolean, create_all, date, integer, real, text, timestamp


class Users(Table, name="users", schema="aux"):
    id = integer().primary_key()


class Orders(Table, name="orders", schema="aux"):
    id = integer().primary_key()
    user_id = integer().not_null()


class Things(Table, name="things"):
    id = integer().primary_key()
    n = integer().not_null()
    f = real().not_null()
    at = timestamp().not_null()
    day = date().not_null()
    ok = boolean().not_null()


AT = dt.datetime(2026, 1, 2, 3, 4)


@pytest.fixture
async def db() -> AsyncIterator[Database]:
    async with await Database.connect("sqlite://:memory:", schema=[Things]) as db:
        await create_all(db)
        await db.insert(Things).values(id=1, n=5, f=1.5, at=AT, day=AT.date(), ok=True)
        yield db


async def test_an_alias_in_an_attached_database_does_not_take_the_table_name(
    db: Database,
) -> None:
    # "aux"."users"."id" was the id of the alias "users" of aux.orders: every user matched.
    await db.execute(sql("ATTACH ':memory:' AS aux"))
    await db.execute(sql("CREATE TABLE aux.users (id INTEGER PRIMARY KEY)"))
    await db.execute(sql("CREATE TABLE aux.orders (id INTEGER PRIMARY KEY, user_id INTEGER)"))
    await db.execute(sql("INSERT INTO aux.users VALUES (1), (2)"))
    await db.execute(sql("INSERT INTO aux.orders VALUES (1, 2), (2, 2)"))
    for name, ok in (("users", False), ("o", True)):
        o = alias(Orders, name)
        query = (
            db.select(Users.id)
            .from_(Users)
            .where(exists(db.select(o.id).from_(o).where(eq(o.user_id, Users.id))))
        )
        if ok:
            assert await query == [(2,)]
        else:
            with pytest.raises(QueryError, match="give the alias another name"):
                await query


async def test_a_query_read_before_its_text_keeps_its_outer_columns(db: Database) -> None:
    # "b" takes u.id from the outer query, but "a", written first, reads it below another "u".
    u, inner = alias(Things, "u"), alias(Users, "u")
    b = db.select(Things.id).from_(Things).where(eq(Things.id, u.id)).cte("b")
    read = exists(db.select(b.c("id", int)).from_(b))
    a = db.select(inner.id).from_(inner).where(read).cte("a")
    query = db.select(u.id).from_(u)
    with pytest.raises(QueryError, match="Give one of the two another name"):
        query.where(exists(db.with_(a, b).select(a.c("id", int)).from_(a))).to_sql()
    plain = db.select(b.c("id", int)).from_(b).cte("a")
    ahead = db.with_(plain, b).select(plain.c("id", int)).from_(plain)
    assert await query.where(exists(ahead)) == [(1,)]


async def test_a_recursive_query_that_reads_itself_in_a_subquery(db: Database) -> None:
    seed = db.select(Things.id).from_(Things)
    tree = db.recursive("tree", seed).step(
        lambda t: (
            db.select(Things.id)
            .from_(Things)
            .where(in_(Things.id, db.select(t.c("id", int)).from_(t)))
        )
    )
    with pytest.raises(DatabaseError, match="read itself once, in FROM or a join"):
        await db.with_(tree).select(tree.c("id", int)).from_(tree)


async def test_a_very_long_sum_is_a_query_error(db: Database) -> None:
    n: Any = Things.n
    # SQLite before 3.46 has a parser stack of 100.
    short, long = (functools.reduce(operator.add, [n] * terms) for terms in (50, 3000))
    assert await db.select(short).from_(Things) == [(250,)]
    with pytest.raises(QueryError, match="nested too deep"):
        await db.select(long).from_(Things)


async def test_mod_of_fractions_nests(db: Database) -> None:
    # Each level wrote its operands three times: ten levels were 3.7 MB of SQL.
    n: Any = Things.n
    value = Things.f + n
    for _ in range(10):
        value = mod(value, 4)
    query = db.select(value).from_(Things)
    assert len(query.to_sql()[0]) < 1000
    assert await query == [(2.5,)]


async def test_a_function_typed_by_the_user_gives_that_type(db: Database) -> None:
    [row] = await db.select(
        func[dt.datetime]("max", Things.at),
        func[dt.date | None]("max", Things.day),
        func[bool]("max", Things.ok),
        func[Decimal]("max", Things.f),
        func[str]("max", Things.at),
        func[dt.datetime | None]("nullif", Things.at, Things.at),
    ).from_(Things)
    assert row == (AT, AT.date(), True, Decimal("1.5"), "2026-01-02 03:04:00", None)
    assert row[2] is True


async def test_a_result_out_of_range_says_so(db: Database) -> None:
    for value in (
        Things.at + dt.timedelta(days=365 * 9000),
        cast(sql("'99999999999999999999'"), integer()),
    ):
        with pytest.raises(DatabaseError, match="more than 64 bits or a date outside the years"):
            await db.select(value).from_(Things)


async def test_a_check_compares_a_date_with_a_timestamp_as_postgresql() -> None:
    # The text '2026-01-02 00:00:00' is after '2026-01-02', the moment is not.
    class Visits(Table, name="visits"):
        id = integer().primary_key()
        day = date().not_null()
        at = timestamp().not_null()
        note = text()

        @classmethod
        def config(cls) -> list[Constraint]:
            day: Any = cls.day
            return [
                check("after", gt(cls.at, day)),
                check("within", between(cls.at, day, cls.at)),
            ]

    async with await Database.connect("sqlite://:memory:", schema=[Visits]) as db:
        await create_all(db)
        await db.insert(Visits).values(id=1, day=AT.date(), at=AT)
        with pytest.raises(CheckViolation):
            midnight = dt.datetime(2026, 1, 2)
            await db.insert(Visits).values(id=2, day=AT.date(), at=midnight)
