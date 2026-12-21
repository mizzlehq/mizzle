"""Round-2 query fixes against a live database: IntEnum labels, JSON null, per-run defaults."""

import enum
import itertools
import types
from collections.abc import AsyncGenerator, Callable
from decimal import Decimal
from typing import Any, cast

import pytest

from mizzle import Database, and_, eq, jsonb_build_object, many, not_, one, or_, placeholder, sql
from mizzle.core.errors import QueryError
from mizzle.core.schema.column import ColumnBase
from mizzle.core.schema.table import Table
from mizzle.core.schema.types import boolean, integer, text
from mizzle.core.sql.nodes import Expr
from mizzle.dialects.postgres.driver import PostgresDriver
from mizzle.dialects.postgres.types import (
    array,
    cidr,
    json,
    jsonb,
    line,
    pg_enum,
    point,
    serial,
    varbit,
)
from mizzle.pg import (
    bit,
    bytea,
    date,
    double_precision,
    inet,
    interval,
    numeric,
)
from tests.models import Posts, Users


class Lvl(enum.IntEnum):
    LOW = 1
    HIGH = 2


_ticket = itertools.count(1)


class Things(Table, name="qc_things"):
    id = serial().primary_key()
    color = text()
    level = pg_enum(Lvl)
    levels = array(pg_enum(Lvl))
    tag = text().not_null().unique().default_fn(lambda: f"tag-{next(_ticket)}")


@pytest.fixture
async def things(driver: PostgresDriver, pg_url: str) -> AsyncGenerator[Database]:
    async with driver.acquire() as conn:
        await conn.execute(
            "DROP TABLE IF EXISTS qc_things; DROP TYPE IF EXISTS lvl; "
            "CREATE TYPE lvl AS ENUM ('1', '2'); "
            "CREATE TABLE qc_things (id serial PRIMARY KEY, color text, level lvl, levels lvl[], "
            "tag text NOT NULL UNIQUE)",
            [],
        )
    yield await Database.connect(pg_url, schema=[Things], pool_size=2)
    async with driver.acquire() as conn:  # other tests introspect the whole schema
        await conn.execute("DROP TABLE qc_things; DROP TYPE lvl", [])


async def test_an_int_enum_round_trips(things: Database) -> None:
    # B49: the int value was sent to a text enum: "a query parameter has the wrong type".
    async with things as db:
        await db.insert(Things).values({"level": Lvl.HIGH})
        [row] = await db.select(Things.level).from_(Things).where(eq(Things.level, Lvl.HIGH))
        assert row == (Lvl.HIGH,)


async def test_prepared_and_reawaited_inserts_get_fresh_defaults(things: Database) -> None:
    # B43: default_fn ran once in values(), so the second run hit the unique constraint.
    async with things as db:
        prepared = db.insert(Things).values({"color": placeholder("c")}).prepare()
        await prepared.execute(c="p1")
        await prepared.execute(c="p2")
        query = db.insert(Things).values({"color": "q"})
        await query
        await query
        tags = await db.select(Things.tag).from_(Things)
        assert len({t for (t,) in tags}) == 4


async def test_jsonb_build_object_takes_none(db: Database) -> None:
    # B50: "could not determine data type of parameter $2".
    await db.insert(Users).values({"email": "json@x"})
    rows = await db.select(jsonb_build_object("k", None)).from_(Users).limit(1)
    assert rows == [({"k": None},)]


async def test_array_functions_decode_enum_elements(things: Database) -> None:
    # C31: unnest/array_append/array_cat/array_remove returned labels ('1'), not members.
    from mizzle import array_append, array_cat, array_remove, unnest

    async with things as db:
        await db.insert(Things).values({"levels": [Lvl.LOW, Lvl.HIGH]})
        rows = await db.select(unnest(Things.levels)).from_(Things)
        assert rows == [(Lvl.LOW,), (Lvl.HIGH,)]
        [(appended, joined, removed)] = await db.select(
            array_append(Things.levels, Lvl.LOW),
            array_cat(Things.levels, Things.levels),
            array_remove(Things.levels, Lvl.LOW),
        ).from_(Things)
        assert appended == [Lvl.LOW, Lvl.HIGH, Lvl.LOW]
        assert joined == [Lvl.LOW, Lvl.HIGH, Lvl.LOW, Lvl.HIGH]
        assert removed == [Lvl.HIGH]


class Nest(Table, name="qc_nest"):
    id = serial().primary_key()
    kids = many(lambda: NestKid)


class NestKid(Table, name="qc_nest_kid"):
    id = serial().primary_key()
    nest_id = integer().not_null().references(lambda: Nest.id)
    net = cidr()
    pt = point()
    ln = line()
    bits = varbit()
    nest = one(lambda: Nest, fields=lambda: [NestKid.nest_id], references=lambda: [Nest.id])


async def test_nested_rows_decode_like_plain_rows(driver: PostgresDriver, pg_url: str) -> None:
    # C30: in a nested (relational) row these came back as str, while a plain select
    # gives IPv4Network, Point, Line, BitString.
    async with driver.acquire() as conn:
        await conn.execute(
            "DROP TABLE IF EXISTS qc_nest_kid, qc_nest; "
            "CREATE TABLE qc_nest (id serial PRIMARY KEY); "
            "CREATE TABLE qc_nest_kid (id serial PRIMARY KEY, "
            "nest_id int NOT NULL REFERENCES qc_nest, net cidr, pt point, ln line, "
            "bits varbit); "
            "INSERT INTO qc_nest DEFAULT VALUES; "
            "INSERT INTO qc_nest_kid (nest_id, net, pt, ln, bits) VALUES "
            "(1, '10.0.0.0/8', '(1.5,2)', '{1,2,3}', B'0101'), (1, NULL, NULL, NULL, NULL)",
            [],
        )
    try:
        async with await Database.connect(pg_url, schema=[Nest, NestKid], pool_size=2) as db:
            plain = await db.query(NestKid).find_many(order_by=NestKid.id)
            [parent] = await db.query(Nest).find_many(with_={"kids": True})
            assert parent.kids == plain
    finally:
        async with driver.acquire() as conn:
            await conn.execute("DROP TABLE qc_nest_kid, qc_nest", [])


class Boxed(Table, name="qc_boxed", schema="qc_app"):
    id = serial().primary_key()
    levels = array(pg_enum(Lvl, type_name="LvlType", schema="qc_app"))
    s = text()


async def test_container_operators_on_enum_arrays(driver: PostgresDriver, pg_url: str) -> None:
    # C38: contains() cast to an unquoted, unqualified type: type "lvltype[]" does not exist.
    from mizzle import contained_by, contains, overlaps, string_agg

    async with driver.acquire() as conn:
        await conn.execute(
            "DROP SCHEMA IF EXISTS qc_app CASCADE; CREATE SCHEMA qc_app; "
            "CREATE TYPE qc_app.\"LvlType\" AS ENUM ('1', '2'); "
            "CREATE TABLE qc_app.qc_boxed (id serial PRIMARY KEY, "
            'levels qc_app."LvlType"[], s text)',
            [],
        )
    try:
        async with await Database.connect(pg_url, schema=[Boxed], pool_size=1) as db:
            await db.insert(Boxed).values({"levels": [Lvl.LOW], "s": "a"})
            for cond in (
                contains(Boxed.levels, [Lvl.LOW]),
                contained_by(Boxed.levels, [Lvl.LOW, Lvl.HIGH]),
                overlaps(Boxed.levels, [Lvl.LOW]),
            ):
                assert await db.select(Boxed.id).from_(Boxed).where(cond) == [(1,)]
            assert await db.select(string_agg(Boxed.s, ",")).from_(Boxed) == [("a",)]
    finally:
        async with driver.acquire() as conn:
            await conn.execute("DROP SCHEMA qc_app CASCADE", [])


async def test_writes_through_an_alias_and_union_order_by_a_dict_key(db: Database) -> None:
    # C41: UPDATE/DELETE/INSERT on an alias wrote UPDATE "boss": relation does not exist.
    # C42: a UNION of dict projections ordered by a column wrote ORDER BY "email".
    from mizzle import alias, desc, lower

    boss = alias(Users, "boss")
    await db.insert(boss).values({"email": "b@x"})
    await db.insert(Users).values({"email": "a@x"})
    await db.update(boss).set({"bio": "hi"}).where(eq(boss.email, "b@x"))
    assert await db.select(Users.bio).from_(Users).where(eq(Users.email, "b@x")) == [("hi",)]
    left = db.select({"mail": Users.email}).from_(Users)
    right = db.select({"mail": Users.email}).from_(Users)
    rows = await left.union(right).order_by(desc(Users.email))
    assert rows == [{"mail": "b@x"}, {"mail": "a@x"}]
    rows = await left.union(right).order_by(lower(Users.email))
    assert rows == [{"mail": "a@x"}, {"mail": "b@x"}]
    await db.delete(boss).where(eq(boss.email, "b@x"))
    assert await db.select(Users.email).from_(Users) == [("a@x",)]


async def test_union_order_by_a_dict_key_over_a_subquery_or_nullable_column(
    db: Database,
) -> None:
    # F26: C42 mapped only plain columns to their dict key: a subquery column or a
    # nullable() column was ordered by its inner name ("title": column does not exist).
    from mizzle import desc, nullable

    await db.insert(Users).values({"email": "a@x"})
    await db.insert(Posts).values({"author_id": 1, "title": "t"})
    posts = db.select({"label": Posts.title}).from_(Posts)
    inner = db.select({"title": Posts.title}).from_(Posts).subquery("s")
    first = db.select({"label": inner.c("title", str)}).from_(inner)
    rows = await first.union(db.select({"label": Users.email}).from_(Users)).order_by(
        desc(inner.c("title", str))
    )
    assert rows == [{"label": "t"}, {"label": "a@x"}]
    joined = db.select({"label": nullable(Posts.title)}).from_(Users)
    joined = joined.left_join(Posts, eq(Posts.author_id, Users.id))
    rows = await joined.union(posts).order_by(desc(Posts.title))
    assert rows == [{"label": "t"}]


class Camel(Table, name="qc_camel"):
    id = serial().primary_key()
    userLevel = pg_enum(Lvl)  # camelCase on purpose: snake_case casing


async def test_cte_columns_decode_under_snake_case(driver: PostgresDriver, pg_url: str) -> None:
    # C40: with casing="snake_case" the CTE column user_level was not traced back to
    # userLevel, so it came back as the label '2', not Lvl.HIGH.
    async with driver.acquire() as conn:
        await conn.execute(
            "DROP TABLE IF EXISTS qc_camel; DROP TYPE IF EXISTS lvl; "
            "CREATE TYPE lvl AS ENUM ('1', '2'); "
            "CREATE TABLE qc_camel (id serial PRIMARY KEY, user_level lvl)",
            [],
        )
    try:
        async with await Database.connect(
            pg_url, schema=[Camel], pool_size=1, casing="snake_case"
        ) as db:
            await db.insert(Camel).values({"userLevel": Lvl.HIGH})
            c = db.select(Camel.id, Camel.userLevel).from_(Camel).cte("c")
            assert await db.with_(c).select(c.c("user_level", Lvl)).from_(c) == [(Lvl.HIGH,)]
            r = db.insert(Camel).values({"userLevel": Lvl.LOW}).returning().cte("r")
            assert await db.with_(r).select(r.c("user_level", Lvl)).from_(r) == [(Lvl.LOW,)]
    finally:
        async with driver.acquire() as conn:
            await conn.execute("DROP TABLE qc_camel; DROP TYPE lvl", [])


async def test_alias_caches_returning_and_merge(db: Database) -> None:
    # Q4: each alias() call made a new class, so the decoder/INSERT caches grew per call.
    # Q6: returning() on an alias gave alias-class rows. Q7: MERGE INTO "boss" (no table).
    from mizzle import alias
    from mizzle.core.compiler import _INSERT_SQL
    from mizzle.core.query.base import _ROW_DECODERS

    sizes: list[tuple[int, int]] = []
    for i in range(2):
        boss = alias(Users, "boss")
        [row] = await db.insert(boss).values({"email": f"{i}@x"}).returning()
        assert type(row) is Users
        await db.select(Users, boss).from_(Users).join(boss, eq(boss.id, Users.id))
        sizes.append((len(_ROW_DECODERS), len(_INSERT_SQL)))
    assert sizes[0] == sizes[1]
    boss = alias(Users, "boss")
    source = db.select(Users.id).from_(Users).subquery("src")
    sid = source.c("id", int)
    [version] = await db.execute(sql("SHOW server_version_num"))
    if int(str(version["server_version_num"])) < 150000:
        return  # MERGE needs PostgreSQL 15
    merge = db.merge(boss).using(source).on(eq(boss.id, sid)).when_matched_then_delete()
    assert await merge == 2


async def test_placeholders_in_any_in_and_containers_are_encoded(things: Database) -> None:
    # Q5: the placeholder list was sent raw ([2] to an enum array) and in_() gave IN ($1).
    from mizzle import any_, contains, in_, not_in

    async with things as db:
        await db.insert(Things).values({"level": Lvl.HIGH, "levels": [Lvl.HIGH]})
        for cond, found in (
            (in_(Things.level, placeholder("p")), [(1,)]),
            (not_in(Things.level, placeholder("p")), []),
            (eq(Things.level, any_(placeholder("p"))), [(1,)]),
            (contains(Things.levels, placeholder("p")), [(1,)]),
        ):
            prepared = db.select(Things.id).from_(Things).where(cond).prepare()
            assert await prepared.execute(p=[Lvl.HIGH]) == found


class Color(enum.Enum):
    RED = "red"
    BLUE = "blue"


async def test_enum_and_json_values_without_a_column_are_typed(db: Database) -> None:
    # Q8: an IntEnum in CASE came back as int; a plain Enum, dict or list was an untyped
    # parameter ("could not determine data type").
    from mizzle import case_, is_not_null, jsonb_build_array

    await db.insert(Users).values({"email": "q8@x"})
    yes = is_not_null(Users.id)
    rows = await db.select(
        case_().when(yes, Lvl.HIGH).else_(Lvl.LOW),
        case_().when(yes, Color.RED).else_(Color.BLUE),
        case_().when(yes, {"a": 1}).else_({"b": 2}),
        jsonb_build_object("c", Color.RED, "d", {"x": [1]}),
        jsonb_build_array(Lvl.HIGH, [1, 2]),
    ).from_(Users)
    assert rows == [(Lvl.HIGH, Color.RED, {"a": 1}, {"c": "red", "d": {"x": [1]}}, [2, [1, 2]])]
    # Q4-13: a tuple was an untyped parameter too (DataError)
    assert await db.select(case_().when(yes, (1, 2))).from_(Users) == [([1, 2],)]


class Hue(enum.Enum):
    RED = "red"
    BLUE = "blue"


_BITS = "101100111010"
_ROUND_TRIPS: list[tuple[str, Callable[[], ColumnBase], str]] = [
    *((f"varbit({n})", varbit, f"B'{_BITS[:n]}'") for n in range(1, 13)),
    ("bit(5)", lambda: bit(5), "B'10101'"),
    ("varbit[]", lambda: array(varbit()), "ARRAY[B'10101'::varbit, B'']"),
    ("point", point, "'(1.5,-2)'"),
    ("point[]", lambda: array(point()), "ARRAY['(1,2)'::point]"),
    ("line", line, "'{1,2,3}'"),
    ("numeric", numeric, "'NaN'"),
    ("numeric", numeric, "'Infinity'"),
    ("numeric", numeric, "'-Infinity'"),
    ("numeric", numeric, "'1.50'"),
    ("numeric(10,2)", lambda: numeric(10, 2), "'NaN'"),
    ("numeric[]", lambda: array(numeric()), "ARRAY['NaN'::numeric, 2]"),
    ("double precision", double_precision, "'Infinity'"),
    ("double precision", double_precision, "'NaN'"),
    ("date", date, "'infinity'"),
    ("hue", lambda: pg_enum(Hue), "'red'"),
    ("hue[]", lambda: array(pg_enum(Hue)), "ARRAY['red', 'blue']::hue[]"),
    ("jsonb", jsonb, """'{"a": [1, null, "x"]}'"""),
    ("json", json, """'[1, "two"]'"""),
    ("cidr", cidr, "'10.0.0.0/8'"),
    ("inet", inet, "'10.1.2.3/16'"),
    ("interval", interval, "'-1 day 00:00:01'"),
    ("bytea", bytea, "'\\x00ff27'::bytea"),
]


@pytest.mark.parametrize(("sql_type", "column", "literal"), _ROUND_TRIPS)
async def test_select_models_round_trip_every_column_through_json(
    driver: PostgresDriver,
    pg_url: str,
    sql_type: str,
    column: Callable[[], ColumnBase],
    literal: str,
) -> None:
    # Q4-9/Q4-10/Q4-13: BitStrings ('1010 1'), Point, Decimal('NaN') broke
    # the JSON round trip of a value read from the database.
    from mizzle.pydantic import select_model

    async with driver.acquire() as conn:
        await conn.execute(
            "DROP TABLE IF EXISTS qc_rt; DROP TYPE IF EXISTS hue; "
            "CREATE TYPE hue AS ENUM ('red', 'blue'); "
            f"CREATE TABLE qc_rt (id serial PRIMARY KEY, v {sql_type}); "
            f"INSERT INTO qc_rt (v) VALUES ({literal})",
            [],
        )
    body: dict[str, object] = {"id": serial().primary_key(), "v": column()}
    rt = types.new_class("Rt", (Table,), {"name": "qc_rt"}, lambda ns: ns.update(body))
    try:
        async with await Database.connect(pg_url, schema=[rt], pool_size=1) as db:
            [(value,)] = await db.select(rt.v).from_(rt)
        model = select_model(rt)
        dumped = model.model_validate({"id": 1, "v": value}).model_dump_json()
        back = model.model_validate_json(dumped).model_dump()["v"]
        assert back == value or repr(back) == repr(value), dumped
    finally:
        async with driver.acquire() as conn:
            await conn.execute("DROP TABLE qc_rt; DROP TYPE hue", [])


class JsonArrays(Table, name="qc_json_arrays"):
    id = serial().primary_key()
    jb = array(jsonb())
    js = array(json())


async def test_each_json_array_element_is_one_document(driver: PostgresDriver, pg_url: str) -> None:
    # Q4-5: a list element became an array dimension: [[1]] was stored as a 2-D jsonb[]
    # (jb[1] IS NULL) and [{"a": 1}, [1]] failed with a DataError.
    async with driver.acquire() as conn:
        await conn.execute(
            "DROP TABLE IF EXISTS qc_json_arrays; "
            "CREATE TABLE qc_json_arrays (id serial PRIMARY KEY, jb jsonb[], js json[])",
            [],
        )
    try:
        async with await Database.connect(pg_url, schema=[JsonArrays], pool_size=1) as db:
            for value in ([[1]], [{"a": 1}, [1]], [[1, [2]], None, "x", 1], []):
                [row] = await db.insert(JsonArrays).values({"jb": value, "js": value}).returning()
                assert (row.jb, row.js) == (value, value)
                [dims] = await db.execute(
                    sql(f"SELECT array_ndims(jb) AS n FROM qc_json_arrays WHERE id = {row.id}")
                )
                assert dims == {"n": 1 if value else None}
    finally:
        async with driver.acquire() as conn:
            await conn.execute("DROP TABLE qc_json_arrays", [])


async def test_raw_conditions_keep_their_or_inside_and(db: Database) -> None:
    # B01: .where(eq(...)).where(sql("a OR b")) compiled to "x = $1 AND a OR b", which
    # PostgreSQL reads as "(x AND a) OR b": the UPDATE changed rows the first filter left out.
    from tests.models import Users

    [one_, two] = (
        await db.insert(Users)
        .values([{"email": "1@x.io", "bio": "a"}, {"email": "2@x.io", "bio": "b"}])
        .returning(Users.id)
    )
    either = sql("bio = {} OR bio = {}", "a", "b")
    for raw_first in (False, True):
        mine = eq(Users.id, one_[0])
        where = and_(either, mine) if raw_first else and_(mine, either)
        assert [r.id for r in await db.select().from_(Users).where(where)] == [one_[0]]
        changed = await db.update(Users).set(bio="a").where(mine).where(either).returning(Users.id)
        assert [r[0] for r in changed] == [one_[0]]
        assert not await db.delete(Users).where(eq(Users.id, -1)).where(either).returning(Users.id)
    # OR of a raw AND, and NOT of a raw OR, keep their meaning too.
    both = sql("bio = {} AND email = {}", "b", "2@x.io")
    assert {r.id for r in await db.select().from_(Users).where(or_(both, mine))} == {
        one_[0],
        two[0],
    }
    assert not await db.select().from_(Users).where(not_(either))


async def test_cte_decodes_by_sql_name(db: Database) -> None:
    from tests.models import Role

    class Member(Table, name="users"):
        email = pg_enum(Role, "role")
        address = text("email")

    await db.insert(Users).values(email="hello")
    sub = db.select().from_(Member).subquery("s")
    assert await db.select(sub.c("email", str)).from_(sub) == [("hello",)]
    cte = db.insert(Member).values(address="bye").returning().cte("r")
    assert await db.with_(cte).select(cte.c("email", str)).from_(cte) == [("bye",)]


async def test_nullable_cte_projection_preserves_decoder(db: Database) -> None:
    from mizzle import nullable
    from tests.models import Role

    await db.insert(Users).values(email="hello")
    cte = db.select(nullable(Users.role)).from_(Users).cte("c")
    [(role,)] = await db.with_(cte).select(cte.c("role", Role)).from_(cte)
    assert role is Role.USER


async def test_cast_in_cte_uses_input_name_and_output_type(db: Database) -> None:
    from mizzle import cast
    from tests.models import Role

    await db.insert(Users).values(email="user")
    cte = db.select(cast(Users.email, pg_enum(Role))).from_(Users).cte("c")
    [(role,)] = await db.with_(cte).select(cte.c("email", Role)).from_(cte)
    assert role is Role.USER


async def test_cte_decodes_implicit_function_names(db: Database) -> None:
    from mizzle import array_agg, first_value, max_
    from tests.models import Role

    await db.insert(Users).values(email="user")
    cte = db.select(max_(Users.role), array_agg(Users.role)).from_(Users).cte("c")
    [(highest, values)] = (
        await db.with_(cte).select(cte.c("max", Role), cte.c("array_agg", list)).from_(cte)
    )
    assert highest is Role.USER and values[0] is Role.USER
    sub = db.select(first_value(Users.role).over()).from_(Users).subquery("s")
    [(first,)] = await db.select(sub.c("first_value", Role)).from_(sub)
    assert first is Role.USER


async def test_upsert_where_encodes_values_by_the_excluded_column(things: Database) -> None:
    # G26: a value next to excluded(col) was not encoded by the column: an IntEnum failed
    # with a DataError, and 1.5 next to an integer column was sent as 1, so the upsert
    # updated a row it had to leave alone.
    from mizzle import QueryError, excluded, gte, ne

    async with things as db:
        await db.insert(Things).values({"id": 1, "level": Lvl.LOW, "tag": "t"})
        level = cast("Expr[object]", cast(object, excluded(Things.level)))
        whole = cast("Expr[object]", cast(object, excluded(Things.id)))
        for where, updated in ((ne(level, Lvl.HIGH), 0), (ne(level, Lvl.LOW), 1)):
            query = db.insert(Things).values({"id": 1, "level": Lvl.HIGH, "tag": "t"})
            upsert = query.on_conflict_do_update(
                target=Things.tag, set_={"color": "new"}, where=where
            )
            assert await upsert == updated
        query = db.insert(Things).values({"id": 1, "tag": "t"})
        with pytest.raises(QueryError, match="integer"):
            await query.on_conflict_do_update(
                target=Things.tag, set_={"color": "new"}, where=gte(whole, 1.5)
            )


class Vals(Table, name="qc_vals"):
    id = serial().primary_key()
    n = integer()
    nums = array(integer())
    f = double_precision()
    flag = boolean()
    doc = jsonb[Any]()
    tags = array(text())


@pytest.fixture
async def vals(driver: PostgresDriver, pg_url: str) -> AsyncGenerator[Database]:
    async with driver.acquire() as conn:
        await conn.execute(
            "DROP TABLE IF EXISTS qc_vals; CREATE TABLE qc_vals (id serial PRIMARY KEY, "
            "n integer, nums integer[], f float8, flag boolean, doc jsonb, tags text[]); "
            "INSERT INTO qc_vals (n, nums, f, flag, doc, tags) VALUES "
            """(1, '{1,2}', 1.5, true, '["x", 5, true]', '{a}'), """
            """(2, '{3}', 2.5, false, '{"k": 1}', '{}'), """
            "(NULL, NULL, NULL, NULL, NULL, NULL)",
            [],
        )
    async with await Database.connect(pg_url, schema=[Vals], pool_size=2) as database:
        yield database
    async with driver.acquire() as conn:  # other tests introspect the whole schema
        await conn.execute("DROP TABLE qc_vals", [])


async def _ids(db: Database, where: object) -> list[int]:
    rows = await db.select(Vals.id).from_(Vals).where(cast("Expr[bool]", where)).order_by(Vals.id)
    return [i for (i,) in rows]


async def test_integer_checks_cover_arrays_and_value_lists(vals: Database) -> None:
    # G27: the fraction/bool check (F30) and the range check (F28) looked only at scalar
    # integer columns: in an any_() list, an in_() placeholder or an integer[] value, 1.9
    # was sent as 1 and matched, and 3_000_000_000 failed with a DataError.
    from mizzle import QueryError, any_, contains, in_, overlaps, placeholder

    n = cast("Expr[object]", Vals.n)
    nums = cast("Expr[object]", Vals.nums)
    for bad in (
        eq(n, any_([1.9])),
        contains(nums, [1.9]),
        contains(nums, [True]),
        overlaps(nums, [2.5]),
        eq(nums, [1.9, 2.2]),
        eq(nums, [[1.5]]),
    ):
        with pytest.raises(QueryError, match="integer"):
            await _ids(vals, bad)
    prepared = vals.select(Vals.id).from_(Vals).where(in_(Vals.n, placeholder("ids"))).prepare()
    with pytest.raises(QueryError, match="integer"):
        await prepared.execute(ids=[1.9])
    with pytest.raises(QueryError, match="too big"):
        await prepared.execute(ids=[1, 3_000_000_000])
    assert await prepared.execute(ids=[2]) == [(2,)]
    # A literal list is cast to a wider type, as a scalar is (F28).
    assert await _ids(vals, eq(Vals.n, any_([1, 3_000_000_000]))) == [1]
    assert await _ids(vals, eq(Vals.n, any_([1, 10**30]))) == [1]
    # An integer[] operand cannot be compared with a bigint[] one: refused clearly.
    with pytest.raises(QueryError, match="too big"):
        await _ids(vals, contains(Vals.nums, [3_000_000_000]))
    assert await _ids(vals, contains(Vals.nums, [2])) == [1]


async def test_json_containment_takes_a_scalar(vals: Database) -> None:
    # G29: a scalar next to a jsonb column was bound as text/bigint/boolean:
    # "operator does not exist: jsonb @> text". PostgreSQL accepts doc @> '"x"'.
    from mizzle import contained_by, contains

    assert await _ids(vals, contains(Vals.doc, "x")) == [1]
    assert await _ids(vals, contains(Vals.doc, 5)) == [1]
    assert await _ids(vals, contains(Vals.doc, True)) == [1]
    assert await _ids(vals, contains(Vals.doc, "k")) == []
    assert await _ids(vals, contained_by(Vals.doc, 5)) == []


async def test_any_of_mixed_numbers_takes_the_widest_type(vals: Database) -> None:
    # G30: with no column to type it, the array took the first value's type: 5.4 in
    # any_([1, 5.4]) was sent as bigint 5, and f * 2 = 5.0 matched.
    from mizzle import any_

    assert await _ids(vals, eq(Vals.f * 2, any_([1, 5.4]))) == []
    assert await _ids(vals, eq(Vals.f * 2, any_([1, 5.0]))) == [2]
    assert await _ids(vals, eq(cast("Expr[object]", Vals.f * 2), any_([3, Decimal("5.0")]))) == [
        1,
        2,
    ]


async def test_raw_operands_keep_their_meaning(vals: Database) -> None:
    # G32: raw SQL got parentheses only inside and_/or_ (B01): flag <> $1 AND $2 was
    # (flag <> $1) AND $2, and flag OR flag IS NULL was flag OR (flag IS NULL).
    from mizzle import is_null, ne

    assert await _ids(vals, ne(Vals.flag, sql("{} AND {}", True, False))) == [1]
    assert await _ids(vals, is_null(sql("{} OR {}", Vals.flag, Vals.flag))) == [3]
    assert await _ids(vals, eq(Vals.n, sql("{}::int + 1", 1))) == [2]


async def test_big_ints_without_a_column_are_numeric(vals: Database) -> None:
    # G33: an int beyond 64 bits was always cast to bigint: a DataError.
    from mizzle import concat, jsonb_build_object

    query = vals.select(jsonb_build_object("n", 10**20), concat("x", 10**20)).from_(Vals)
    assert await query.where(eq(Vals.id, 1)) == [({"n": 10**20}, f"x{10**20}")]


async def test_any_on_the_left_of_a_comparison(vals: Database) -> None:
    # G34: eq(any_([1, 2]), T.n) compiled to ANY ($1) = "t"."n": a syntax error.
    from mizzle import any_, gt, lt

    assert await _ids(vals, eq(any_([1, 2]), Vals.n)) == [1, 2]
    assert await _ids(vals, lt(any_([1]), Vals.n)) == [2]  # 1 < n
    assert await _ids(vals, gt(any_([2]), Vals.n)) == [1]  # 2 > n


async def test_contained_by_an_empty_array(vals: Database) -> None:
    # G35: contained_by(col, []) was refused, but it finds the rows whose array is empty.
    # contains(col, []) and overlaps(col, []) stay refused: always true / always false.
    from mizzle import QueryError, contained_by, contains, overlaps

    assert await _ids(vals, contained_by(Vals.tags, [])) == [2]
    for useless in (contains, overlaps):
        with pytest.raises(QueryError, match="empty"):
            useless(Vals.tags, [])


@pytest.mark.parametrize("kind", ["any", "all", "contains", "overlaps", "json", "expression"])
async def test_prepared_predicates_reject_empty_operands_before_delete(
    vals: Database, kind: str
) -> None:
    from mizzle import QueryError, all_, any_, contains, ne, overlaps

    values = placeholder("items")
    predicate = {
        "any": eq(Vals.n, any_(values)),
        "all": ne(Vals.n, all_(values)),
        "contains": contains(Vals.nums, values),
        "overlaps": overlaps(Vals.nums, values),
        "json": contains(Vals.doc, values),
        "expression": contains(sql("{}", Vals.nums), values),
    }[kind]
    delete = vals.delete(Vals).where(predicate).prepare()
    with pytest.raises(QueryError):
        await delete.execute(items=[])
    assert await vals.select(Vals.id).from_(Vals).order_by(Vals.id) == [(1,), (2,), (3,)]


@pytest.mark.parametrize("invalid", [[[]], [range(0)], bytearray(b"12"), {"1": 2}])
async def test_quantifiers_refuse_invalid_arrays(vals: Database, invalid: Any) -> None:
    from mizzle import QueryError, all_, ne

    with pytest.raises(QueryError):
        await _ids(vals, ne(Vals.n, all_(invalid)))
    prepared = vals.select(Vals.id).from_(Vals).where(ne(Vals.n, all_(placeholder("p")))).prepare()
    with pytest.raises(QueryError):
        await prepared.execute(p=invalid)


async def test_prepared_empty_operands_with_valid_meanings(vals: Database) -> None:
    from mizzle import any_, contained_by, contains, in_, not_in

    for condition, value, expected in (
        (contained_by(Vals.tags, placeholder("p")), [], [(2,)]),
        (in_(Vals.n, placeholder("p")), [], []),
        (not_in(Vals.n, placeholder("p")), [], [(1,), (2,), (3,)]),
        (contains(Vals.doc, placeholder("p")), {}, [(2,)]),
        (eq(Vals.doc, any_(placeholder("p"))), [[], ["x", 5, True]], [(1,)]),
    ):
        query = vals.select(Vals.id).from_(Vals).where(condition).order_by(Vals.id).prepare()
        assert await query.execute(p=value) == expected


async def test_contains_rejects_nested_empty_array_but_keeps_nonempty_dimensions(
    vals: Database,
) -> None:
    from mizzle import QueryError, contains

    with pytest.raises(QueryError):
        await _ids(vals, contains(Vals.nums, [[]]))
    expr = contains(Vals.nums, placeholder("p"))
    prepared = vals.select(Vals.id).from_(Vals).where(expr).prepare()
    with pytest.raises(QueryError):
        await prepared.execute(p=[[]])
    assert await prepared.execute(p=[[1, 2]]) == [(1,)]


async def test_array_filters_check_other_sized_collections(vals: Database) -> None:
    from collections import deque

    from mizzle import QueryError, contains

    with pytest.raises(QueryError, match="empty"):
        await _ids(vals, contains(Vals.nums, range(0)))
    for operand in (deque([1.9]), [deque([1.9])], {1.9}):
        with pytest.raises(QueryError, match="truncated"):
            await _ids(vals, contains(Vals.nums, operand))
        query = vals.select(Vals.id).from_(Vals).where(contains(Vals.nums, placeholder("p")))
        with pytest.raises(QueryError, match="truncated"):
            await query.prepare().execute(p=operand)
    assert await _ids(vals, contains(Vals.nums, range(1, 3))) == [1]


class PubDup(Table, name="qc_dup"):
    id = integer().primary_key()
    name = text()


class ShopDup(Table, name="qc_dup", schema="qc_shop"):
    id = integer().primary_key()
    name = text()


async def test_same_named_table_in_another_schema_does_not_capture(
    driver: PostgresDriver, pg_url: str
) -> None:
    # Q1: public.qc_dup's columns were written "qc_dup"."name"; inside a subquery over
    # "qc_shop"."qc_dup" that bound to the inner table, so EXISTS matched every row and a
    # DELETE removed rows it should not have.
    from mizzle import QueryError, alias, exists

    async with driver.acquire() as conn:
        await conn.execute(
            "DROP SCHEMA IF EXISTS qc_shop CASCADE; CREATE SCHEMA qc_shop; "
            "DROP TABLE IF EXISTS qc_dup; CREATE TABLE qc_dup (id int PRIMARY KEY, name text); "
            "CREATE TABLE qc_shop.qc_dup (id int PRIMARY KEY, name text); "
            "INSERT INTO qc_dup VALUES (1, 'public-one'); "
            "INSERT INTO qc_shop.qc_dup VALUES (1, 'ann')",
            [],
        )
    try:
        async with await Database.connect(pg_url, schema=[PubDup, ShopDup], pool_size=1) as db:
            sub = db.select(ShopDup.id).from_(ShopDup).where(eq(ShopDup.name, PubDup.name))
            with pytest.raises(QueryError, match="alias"):
                await db.select(PubDup.name).from_(PubDup).where(exists(sub))
            with pytest.raises(QueryError, match="alias"):
                await db.delete(PubDup).where(exists(sub))
            with pytest.raises(QueryError, match="alias"):
                await db.update(PubDup).set({"name": "x"}).where(exists(sub))
            # Aliasing either table makes the reference unambiguous.
            s = alias(ShopDup, "s")
            ok = db.select(s.id).from_(s).where(eq(s.name, PubDup.name))
            assert await db.select(PubDup.name).from_(PubDup).where(exists(ok)) == []
            assert await db.delete(PubDup).where(exists(ok)) == 0
            p = alias(PubDup, "p")
            ok = db.select(ShopDup.id).from_(ShopDup).where(eq(ShopDup.name, p.name))
            assert await db.delete(p).where(exists(ok)) == 0
            # Relational queries alias their tables already.
            assert await db.query(PubDup).find_many(where=exists(sub)) == []
            assert await db.select(PubDup.name).from_(PubDup) == [("public-one",)]
    finally:
        async with driver.acquire() as conn:
            await conn.execute("DROP SCHEMA qc_shop CASCADE; DROP TABLE qc_dup", [])


async def test_one_name_for_two_sources(db: Database) -> None:
    # Q1, Q2, Q4, Q6 on a server: the queries that are accepted return the right rows.
    from mizzle import exists, gt, in_

    await db.insert_many(Users, [{"email": e} for e in ("a", "b", "c")])
    await db.insert_many(Posts, [{"author_id": i, "title": f"p{i}"} for i in (1, 1, 3)])
    moved = db.update(Users).set(bio="x").where(gt(Users.id, 1)).returning(Users.id).cte("users")
    moved_id = moved.c("id", int)
    assert sorted(await db.with_(moved).select(moved_id).from_(moved)) == [(2,), (3,)]

    first = db.select({"id": Users.id}).from_(Users).where(eq(Users.id, 1)).cte("users")
    ids = db.select(first.c("id", int)).from_(first)
    query = db.with_(first).select(first.c("id", int)).from_(first).union_all(ids)
    assert await query == [(1,), (1,)]
    with pytest.raises(QueryError, match="no WITH query"):
        await db.delete(Posts).where(in_(Posts.author_id, ids))
    assert await db.with_(first).delete(Posts).where(in_(Posts.author_id, ids)) == 2

    # A CTE that takes a column of the outer query, beside a source of that query's name.
    mine = db.select({"id": Posts.id}).from_(Posts).where(eq(Posts.author_id, Users.id))
    cte = mine.cte("mine")
    beside = db.select({"n": Posts.id}).from_(Posts).subquery("users")
    inner = db.with_(cte).select(cte.c("id", int)).from_(cte).cross_join(beside)
    assert await db.select(Users.id).from_(Users).where(exists(inner)) == [(3,)]
