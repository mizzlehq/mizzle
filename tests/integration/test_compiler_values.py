"""Raw SQL slots and Python values next to expressions, against a live database (H02-H12)."""

import datetime
from collections.abc import AsyncGenerator
from decimal import Decimal
from typing import cast, final

import pytest

from mizzle import (
    Database,
    QueryError,
    Session,
    Table,
    abs_,
    case_,
    coalesce,
    count,
    desc,
    eq,
    excluded,
    gt,
    is_null,
    like,
    lt,
    or_,
    placeholder,
    sql,
    sum_,
)
from mizzle.core.sql.nodes import Condition, Expr
from mizzle.pg import (
    date,
    double_precision,
    integer,
    numeric,
    pg_enum,
    real,
    serial,
    smallint,
    text,
)
from tests.models import Role


@final
class Vals(Table, name="vals"):
    id = serial().primary_key()
    a = integer()
    b = integer()
    s = text()
    sm = smallint()
    role = pg_enum(Role)
    m = numeric()
    f = double_precision()
    r = real()
    d = date()


TABLE = """
CREATE TEMP TABLE vals (id serial PRIMARY KEY, a int, b int, s text UNIQUE, sm smallint,
    role role, m numeric, f float8, r real, d date) ON COMMIT DROP
"""
ROWS = """
INSERT INTO vals (a, b, s, sm, role, m, f, r, d) VALUES
    (1, 2, 'x%', 1, 'admin', 0.1, 1.0, 0.0, '2024-01-01'),
    (NULL, 5, 'y', 5, 'user', NULL, NULL, NULL, NULL),
    (3, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL)
"""


@pytest.fixture
async def tx(db: Database) -> AsyncGenerator[Session]:
    async with db.transaction() as tx:
        await tx.execute(sql(TABLE))
        await tx.execute(sql(ROWS))
        yield tx


async def ids(tx: Session, condition: Condition) -> list[tuple[int]]:
    return await tx.select(Vals.id).from_(Vals).where(condition).order_by(Vals.id)


async def test_an_expression_in_a_raw_slot_keeps_its_meaning(tx: Session) -> None:
    # H02: sql("NOT {}", or_(a, b)) was NOT a OR b.
    either = or_(eq(Vals.a, 1), eq(Vals.b, 5))
    assert await ids(tx, sql("NOT {}", either)) == []
    assert await ids(tx, sql("{} IS NOT TRUE", either)) == [(3,)]
    # H04: NOT(...) is not one operand.
    assert await ids(tx, is_null(sql("NOT({})", eq(Vals.a, 1)))) == [(2,)]
    # H07: a LIKE pattern with ESCAPE stays as written.
    pattern = cast(str, cast(object, sql("{} ESCAPE '!'", "x!%")))
    assert await ids(tx, like(Vals.s, pattern)) == [(1,)]


async def test_union_order_by_a_subquery_column_not_selected(tx: Session) -> None:
    # H03: ORDER BY sub.b fell back to the output column "b" (which is sub.a).
    sub = tx.select({"a": Vals.a, "b": Vals.b}).from_(Vals).subquery("sub")
    first = tx.select({"b": sub.c("a", int)}).from_(sub)
    query = first.union_all(tx.select({"b": sub.c("a", int)}).from_(sub))
    with pytest.raises(QueryError, match="not selected"):
        await query.order_by(desc(sub.c("b", int)))


async def test_an_aware_time_keeps_its_offset(tx: Session) -> None:
    # H05: a time with tzinfo and no column was cast to time, dropping the offset.
    at = datetime.time(10, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=5)))
    row = (
        await tx.select(case_().when(eq(Vals.id, 1), at).else_(at))
        .from_(Vals)
        .where(eq(Vals.id, 1))
    )
    assert row == [(at,)]


async def test_a_case_of_enum_members_next_to_an_enum_column(tx: Session) -> None:
    # H06: the CASE was text: role = text failed.
    choice = case_().when(eq(Vals.id, 3), Role.ADMIN).else_(Role.USER)
    assert await ids(tx, eq(Vals.role, choice)) == [(2,)]
    assert await tx.select(coalesce(Vals.role, choice)).from_(Vals).where(eq(Vals.id, 3)) == [
        (Role.ADMIN,)
    ]
    updated = await tx.update(Vals).set(role=choice).where(eq(Vals.id, 3)).returning(Vals.role)
    assert updated == [(Role.ADMIN,)]


async def test_whole_floats_beyond_an_integer_column(tx: Session) -> None:
    # H08: an integral float/Decimal beyond int4 failed to encode.
    assert await ids(tx, eq(Vals.a, cast(int, 3e9))) == []
    assert await ids(tx, lt(Vals.a, cast(int, cast(object, Decimal(3_000_000_000))))) == [
        (1,),
        (3,),
    ]
    assert await ids(tx, eq(Vals.a, cast(int, 1.0))) == [(1,)]
    prepared = tx.select(Vals.id).from_(Vals).where(eq(Vals.a, placeholder("v"))).prepare()
    with pytest.raises(QueryError, match="too big"):
        await prepared.execute(v=3e9)


async def test_numbers_next_to_integer_expressions(tx: Session) -> None:
    # H09: a value next to n + 1, abs(n), sum(n), count() was typed as the integer.
    n = cast("Expr[float]", Vals.a)
    assert await ids(tx, eq(n + 1, 2.5)) == []
    assert await ids(tx, eq(n * 2, 2.9)) == []
    assert await ids(tx, gt(n + 0, 1.5)) == [(3,)]
    assert await ids(tx, eq(abs_(n), 1.5)) == []
    small = cast("Expr[int]", Vals.sm)
    assert await ids(tx, lt(small + 0, 40000)) == [(1,), (2,)]
    total = tx.select(sum_(Vals.a)).from_(Vals).having(eq(cast("Expr[float]", sum_(Vals.a)), 4.5))
    assert await total == []
    groups = tx.select(Vals.a).from_(Vals).group_by(Vals.a)
    assert await groups.having(eq(cast("Expr[float]", count()), 1.5)) == []


async def test_values_a_column_refuses_are_not_coerced(tx: Session) -> None:
    # H10: the driver sent 0.1 as exact binary, truncated a datetime to a date, a bool as 1.0.
    m = cast("Expr[object]", Vals.m)
    d = cast("Expr[object]", Vals.d)
    f = cast("Expr[object]", Vals.f)
    r = cast("Expr[object]", Vals.r)
    noon = datetime.datetime(2024, 1, 1, 12)
    for bad in (eq(m, 0.1), eq(d, noon), lt(d, noon), eq(f, True), eq(r, False)):
        with pytest.raises(QueryError, match="expects"):
            await ids(tx, bad)
    assert await ids(tx, eq(m, Decimal("0.1"))) == [(1,)]
    assert await ids(tx, eq(f, 1)) == [(1,)]
    prepared = tx.select(Vals.id).from_(Vals).where(eq(m, placeholder("v"))).prepare()
    with pytest.raises(QueryError, match="expects"):
        await prepared.execute(v=0.1)


async def test_excluded_on_the_left_of_arithmetic(tx: Session) -> None:
    # H12: excluded(col) + 1 raised TypeError.
    query = (
        tx.insert(Vals)
        .values(s="y", a=5)
        .on_conflict_do_update(target=Vals.s, set_={"a": excluded(Vals.a) + 1})
        .returning(Vals.a)
    )
    assert await query == [(6,)]


@final
class ShopItems(Table, name="items", schema="cv_shop"):
    id = integer().primary_key()
    name = text()


@final
class ArchiveItems(Table, name="items", schema="cv_archive"):
    id = integer().primary_key()
    shop_id = integer()
    name = text()


async def test_tables_of_one_name_in_two_schemas(db: Database) -> None:
    # A column was qualified by its table name only: "items"."name" was ambiguous.
    async with db.transaction() as tx:
        for schema in ("cv_shop", "cv_archive"):
            await tx.execute(sql(f"CREATE SCHEMA {schema}"))
            await tx.execute(
                sql(f"CREATE TABLE {schema}.items (id int PRIMARY KEY, shop_id int, name text)")
            )
        await tx.insert(ShopItems).values(id=1, name="shop")
        await tx.insert(ArchiveItems).values(id=7, shop_id=1, name="old")
        query = (
            tx.select(ShopItems.name, ArchiveItems.name)
            .from_(ShopItems)
            .join(ArchiveItems, eq(ArchiveItems.shop_id, ShopItems.id))
            .where(eq(ArchiveItems.id, 7))
        )
        assert await query == [("shop", "old")]
        await tx.execute(sql("DROP SCHEMA cv_shop, cv_archive CASCADE"))
