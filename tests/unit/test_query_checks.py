"""as_rows() type checks, per-run Python defaults, MERGE and the version guard."""

import datetime
import enum
import itertools
from typing import Any, Protocol, TypedDict, cast

import pytest

from mizzle import jsonb_build_array, jsonb_build_object, make_interval
from mizzle.core.errors import QueryError
from mizzle.core.query.builder import QueryBuilder
from mizzle.core.schema.table import Table
from mizzle.core.schema.types import (
    boolean,
    date,
    double_precision,
    integer,
    numeric,
    text,
    timestamp,
)
from mizzle.core.sql.operators import eq
from mizzle.dialects.postgres.driver import _needs_newer_server
from mizzle.dialects.postgres.types import array, pg_enum, point, serial
from tests.models import Posts, Users


class Level(enum.IntEnum):
    LOW = 1
    HIGH = 2


_ticket = itertools.count(1)


class Kinds(Table, name="kinds"):
    id = serial().primary_key()
    n = integer().not_null()
    flag = boolean().not_null()
    ratio = double_precision().not_null()
    amount = numeric(10, 2).not_null()
    day = date().not_null()
    at = timestamp().not_null()
    span = point()
    level = pg_enum(Level)
    tag = text().not_null().default_fn(lambda: f"t{next(_ticket)}")


def test_as_rows_takes_typegen_any_fields(qb: QueryBuilder) -> None:
    # B42: typing.Any is a class since Python 3.11, so it was checked as a concrete type and
    # typegen's own `span: Any | None` was refused.
    class Row(TypedDict):
        span: Any | None
        n: object

    qb.select({"span": Kinds.span, "n": Kinds.n}).from_(Kinds).as_rows(Row)


def test_as_rows_skips_hints_issubclass_refuses(qb: QueryBuilder) -> None:
    # B45: a TypedDict or non-runtime Protocol hint made issubclass raise a raw TypeError.
    class Inner(TypedDict):
        a: int

    class P(Protocol):
        def f(self) -> None: ...

    class Row(TypedDict):
        n: Inner
        flag: P

    qb.select({"n": Kinds.n, "flag": Kinds.flag}).from_(Kinds).as_rows(Row)


def test_as_rows_compares_with_the_decoded_type(qb: QueryBuilder) -> None:
    # B46: the check ran both ways over the write-side types, so it refused float for an
    # integer column and let through date-as-datetime, int-as-bool, double-as-int and
    # numeric-as-int.
    class IntAsFloat(TypedDict):
        n: float

    qb.select({"n": Kinds.n}).from_(Kinds).as_rows(IntAsFloat)

    class DateAsDatetime(TypedDict):
        day: datetime.datetime

    class IntAsBool(TypedDict):
        n: bool

    class DoubleAsInt(TypedDict):
        ratio: int

    class NumericAsInt(TypedDict):
        amount: int

    for shape, column in (
        (DateAsDatetime, Kinds.day),
        (IntAsBool, Kinds.n),
        (DoubleAsInt, Kinds.ratio),
        (NumericAsInt, Kinds.amount),
    ):
        name = next(iter(shape.__annotations__))
        with pytest.raises(QueryError, match="but the TypedDict says"):
            qb.select({name: column}).from_(Kinds).as_rows(shape)


def test_default_fn_runs_on_every_execution(qb: QueryBuilder) -> None:
    # B43: values() ran default_fn once, so a prepared or re-awaited insert reused the value.
    query = qb.insert(Kinds).values(
        {
            "n": 1,
            "flag": True,
            "ratio": 1.0,
            "amount": 1,
            "day": datetime.date(2026, 1, 1),
            "at": datetime.datetime(2026, 1, 1),
        }
    )
    first, second = query.to_sql()[1][-1], query.to_sql()[1][-1]
    assert first != second
    assert query.prepare().compiled.dynamic


def test_merge_insert_needs_the_required_columns(qb: QueryBuilder) -> None:
    # B48: a missing NOT NULL column without a default reached the server.
    with pytest.raises(QueryError, match=r"Users\.email is required"):
        qb.merge(Users).using(Users).on(eq(Users.id, Users.id)).when_not_matched_then_insert(
            {"bio": "x"}
        )


def test_an_int_enum_is_sent_as_its_label(qb: QueryBuilder) -> None:
    # B49: the encoder sent the int 1 to a text enum.
    [param] = qb.select(Kinds.id).from_(Kinds).where(eq(Kinds.level, Level.LOW)).to_sql()[1]
    assert param == "1"
    assert Kinds.level.decode("2") is Level.HIGH


def test_json_builders_take_none(qb: QueryBuilder) -> None:
    # B50: a bare NULL parameter cannot be typed in a variadic "any" function.
    sql, params = qb.select(jsonb_build_object("k", None)).from_(Users).to_sql()
    assert "CAST($2 AS text)" in sql
    assert params[1] is None
    sql, _ = qb.select(jsonb_build_array(None)).from_(Users).to_sql()
    assert "CAST($1 AS text)" in sql


def test_out_of_range_arguments_are_query_errors(qb: QueryBuilder) -> None:
    with pytest.raises(QueryError, match="32 bits"):
        make_interval(days=10**30)
    with pytest.raises(QueryError, match="not bool"):
        qb.select(Users.id).from_(Users).tablesample("SYSTEM", True)


@pytest.mark.parametrize(
    ("message", "sql"),
    [
        ('syntax error at or near "merge"', "select (1 merge)"),
        (
            'syntax error at or near "returning"',
            "update merge_requests set x = 1 where returning id",
        ),
        (
            'syntax error at or near "nulls"',
            "create unique index on t (a) nulls not distinct nulls",
        ),
    ],
)
def test_the_version_guard_leaves_real_syntax_errors_alone(message: str, sql: str) -> None:
    # B44: upper-casing made lowercase SQL match, and the server version was never checked.
    assert _needs_newer_server(message, sql, 18) is None
    if "merge" in message:
        assert _needs_newer_server(message, sql) is None  # not a MERGE statement at all


def test_the_version_guard_still_names_the_version_on_an_old_server() -> None:
    sql = 'MERGE INTO "t" USING "s" ON true WHEN NOT MATCHED THEN DO NOTHING RETURNING 1'
    assert _needs_newer_server('syntax error at or near "RETURNING"', sql, 16) == (
        "MERGE ... RETURNING needs PostgreSQL 17 or later"
    )


class Tok(Table, name="tok"):
    id = serial().primary_key()
    token = text().not_null().default_fn(lambda: "generated-token")
    name = text().not_null()


def test_a_cached_insert_binds_values_in_column_order(qb: QueryBuilder) -> None:
    # C1: the second insert hit the SQL cache and bound in the dict's order, which
    # with_defaults() changes (default_fn last), so token and name were swapped.
    for name in ("first", "second", "third"):
        sql, params = qb.insert(Tok).values(name=name).to_sql()
        assert sql == 'INSERT INTO "tok" ("token", "name") VALUES ($1, $2)'
        assert params == ("generated-token", name)


def test_two_any_lists_never_share_a_parameter(qb: QueryBuilder) -> None:
    # C19: markers were cached by id() of a temporary Param; a freed one's id could be
    # reused, so both lists bound to $1 and a DELETE removed the wrong rows.
    from mizzle import any_, or_

    for _ in range(200):
        sql, params = (
            qb.delete(Kinds).where(or_(eq(Kinds.id, any_([1])), eq(Kinds.n, any_([99])))).to_sql()
        )
        assert params == ([1], [99]), sql


def test_a_placeholder_value_is_encoded_by_its_column(qb: QueryBuilder) -> None:
    # C33: in insert().values() and update().set() a placeholder skipped the column's
    # encoder, so an IntEnum was sent as 2 to a text enum.
    from mizzle import placeholder

    insert = qb.insert(Kinds).values(
        {
            "n": 1,
            "flag": True,
            "ratio": 1.0,
            "amount": 1,
            "day": datetime.date(2026, 1, 1),
            "at": datetime.datetime(2026, 1, 1),
            "level": placeholder("p"),
        }
    )
    assert "2" in insert.prepare().compiled.bind({"p": Level.HIGH}).params
    update = qb.update(Kinds).set({"level": placeholder("p")}).where(eq(Kinds.id, 1))
    assert "2" in update.prepare().compiled.bind({"p": Level.HIGH}).params


def test_in_refuses_a_bare_string(qb: QueryBuilder) -> None:
    # C36: a str is an Iterable[str], so in_(col, "abc") became IN ('a', 'b', 'c').
    from mizzle import in_, not_in

    with pytest.raises(QueryError, match="not a string"):
        in_(Users.email, "abc")
    with pytest.raises(QueryError, match="not a string"):
        not_in(Users.email, "abc")


def test_sql_with_a_lone_brace_is_a_query_error() -> None:
    # C43: string.Formatter raised a raw ValueError.
    from mizzle import sql

    with pytest.raises(QueryError, match="braces"):
        sql("select '{' || {}", 1)


def test_ddl_literals_arrays_and_postgres_types() -> None:
    # Q11: a list is an array, not JSON text. Q12: inet, cidr, bits, geometry.
    import ipaddress

    from asyncpg import BitString, Line, Point

    from mizzle.dialects.postgres.ddl import compiler

    c = compiler(None)
    assert c.literal([1, "a"]) == "ARRAY[1, 'a']" and c.literal([]) == "'{}'"
    assert c.literal(ipaddress.ip_address("10.0.0.1")) == "'10.0.0.1'::inet"
    assert c.literal(ipaddress.ip_network("10.0.0.0/8")) == "'10.0.0.0/8'::cidr"
    assert c.literal(BitString.from_int(5, length=4)) == "'0101'::varbit"
    assert c.literal(Point(1, 2.5)) == "'(1,2.5)'::point"
    assert c.literal(Line(1, -1, 0)) == "'{1,-1,0}'::line"


def test_json_scalar_defaults_are_json_text() -> None:
    # Q10: default=5 on jsonb wrote DEFAULT 5, an integer.
    from asyncpg import BitString

    from mizzle.dialects.postgres.ddl import column_default
    from mizzle.dialects.postgres.types import bit, jsonb

    assert column_default(jsonb[int]().default(5)) == "'5'"
    assert column_default(jsonb[str]().default("x")) == "'\"x\"'"
    assert column_default(jsonb[bool]().default(True)) == "'true'"
    assert column_default(bit(4).default(BitString.from_int(5, length=4))) == "'0101'"


def test_order_nulls_count_distinct_and_nul_are_checked() -> None:
    from mizzle.core.sql.operators import asc, count, desc

    with pytest.raises(QueryError, match="nulls"):  # Q16
        asc(Users.id, nulls="last; DROP TABLE users")  # pyright: ignore[reportArgumentType]
    with pytest.raises(QueryError, match="nulls"):
        desc(Users.id, nulls="middle")  # pyright: ignore[reportArgumentType]
    with pytest.raises(QueryError, match="distinct"):  # Q17
        count(distinct=True)
    from mizzle.dialects.postgres.ddl import compiler

    with pytest.raises(QueryError, match="NUL"):  # Q18
        compiler(None).quote("a\x00b")
    with pytest.raises(QueryError, match="NUL"):
        compiler(None).literal("a\x00b")


def test_in_a_placeholder_is_an_array_typed_by_the_column(qb: QueryBuilder) -> None:
    # Q5: in_(col, placeholder) compiled to IN ($1) and the list skipped the column encoder.
    from mizzle import any_, in_, not_in, placeholder

    for cond, op in (
        (in_(Kinds.level, placeholder("p")), "= ANY ($1)"),
        (not_in(Kinds.level, placeholder("p")), "<> ALL ($1)"),
        (eq(Kinds.level, any_(placeholder("p"))), "= ANY ($1)"),
    ):
        compiled = qb.select(Kinds.id).from_(Kinds).where(cond).prepare().compiled
        assert compiled.sql.endswith(f'"kinds"."level" {op}')
        assert compiled.bind({"p": [Level.HIGH]}).params == (["2"],)


def test_bit_string_literals_have_no_spaces() -> None:
    # Q4-10: as_string() spaces every 4 bits, so DEFAULT '1010 1' failed CREATE TABLE.
    from asyncpg import BitString

    from mizzle.dialects.postgres.ddl import column_default, compiler
    from mizzle.dialects.postgres.types import varbit

    assert (
        compiler(None).literal(BitString.from_int(0b101011001, length=9)) == "'101011001'::varbit"
    )
    assert column_default(varbit().default(BitString.from_int(0b10101, length=5))) == "'10101'"


class Tagged(Table, name="tagged"):
    id = serial().primary_key()
    tags = array(text())


def test_an_array_column_against_a_list_of_arrays_is_refused(qb: QueryBuilder) -> None:
    # Q4-3: "tags" = ANY ($1) failed in PostgreSQL (no array type for text[]).
    from mizzle import all_, any_, in_, not_in, placeholder

    for cond in (
        in_(Tagged.tags, placeholder("x")),
        not_in(Tagged.tags, placeholder("x")),
        eq(Tagged.tags, any_(placeholder("x"))),
        eq(Tagged.tags, any_([["c"]])),
        eq(Tagged.tags, all_([["c"]])),
    ):
        with pytest.raises(QueryError, match="is an array"):
            qb.select(Tagged.id).from_(Tagged).where(cond).to_sql()
    sql, _ = qb.select(Tagged.id).from_(Tagged).where(in_(Tagged.tags, [["c"]])).to_sql()
    assert sql.endswith('"tagged"."tags" IN ($1)')  # literal values still work


def test_a_nul_in_raw_sql_or_a_collation_is_a_query_error(qb: QueryBuilder) -> None:
    # Q4-8: the NUL reached asyncpg (ProtocolViolationError), read as a lost connection.
    from mizzle import collate, sql

    for query in (
        qb.select(sql("'a\x00b'")).from_(Users),
        qb.select(collate(Users.email, "C\x00")).from_(Users),
    ):
        with pytest.raises(QueryError, match="NUL"):
            query.to_sql()


@pytest.mark.parametrize("bad", [1.5, "2", True, -1])
def test_relational_pagination_rejects_invalid_counts(qb: QueryBuilder, bad: Any) -> None:
    with pytest.raises(QueryError, match="limit"):
        qb.query(Users).find_many(limit=bad)
    with pytest.raises(QueryError, match="offset"):
        qb.query(Users).find_many(offset=bad)
    with pytest.raises(QueryError, match="limit"):
        qb.query(Users).find_many(with_={"posts": {"limit": bad}})
    with pytest.raises(QueryError, match="offset"):
        qb.query(Users).find_many(with_={"posts": {"offset": bad}})


@pytest.mark.parametrize("options", [{"limt": 2}, {"wher": False}, None, 0, "all"])
def test_bad_relation_options_do_not_load_every_row(qb: QueryBuilder, options: Any) -> None:
    with pytest.raises(QueryError, match="posts"):
        qb.query(Users).find_many(with_={"posts": options})


@pytest.mark.parametrize("invalid", ["posts", [], True, 0])
def test_bad_relation_mapping_raises_query_error(qb: QueryBuilder, invalid: Any) -> None:
    with pytest.raises(QueryError, match="with_"):
        qb.query(Users).find_many(with_=invalid)
    with pytest.raises(QueryError, match="with_"):
        qb.query(Users).find_many(with_={"posts": {"with_": invalid}})


@pytest.mark.parametrize(
    "column, invalid",
    [
        (Kinds.day, datetime.datetime(2026, 1, 1, 12, 30)),
        (Kinds.amount, 0.1),
        (Kinds.ratio, True),
    ],
)
def test_quantified_values_reject_the_same_coercions_as_scalar_filters(
    qb: QueryBuilder, column: Any, invalid: Any
) -> None:
    from mizzle import any_, in_, placeholder

    query = qb.select(Kinds.id).from_(Kinds)
    with pytest.raises(QueryError):
        query.where(eq(column, any_([invalid]))).to_sql()
    with pytest.raises(QueryError):
        query.where(in_(column, placeholder("items"))).prepare().compiled.bind({"items": [invalid]})


@pytest.mark.parametrize("value", [memoryview(b""), bytearray(), {}])
def test_not_in_refuses_a_single_buffer_or_mapping(value: Any) -> None:
    from mizzle import not_in

    with pytest.raises(QueryError, match="sequence of values"):
        not_in(Users.id, value)


class ShopUsers(Table, name="users", schema="qc_shop"):
    id = integer().primary_key()
    email = text()


def test_cte_name_cut_to_the_name_of_a_table(qb: QueryBuilder) -> None:
    class Long(Table, name="x" * 63):
        id = integer().primary_key()

    cte = qb.select(Long.id).from_(Long).cte("x" * 64)  # PostgreSQL keeps 63 bytes
    with pytest.raises(QueryError, match="has the name of the table"):
        qb.with_(cte).select(Long.id).from_(Long).to_sql()


def test_cte_named_like_a_table_is_refused_where_it_would_replace_it(qb: QueryBuilder) -> None:
    # Q1: PostgreSQL reads FROM "users" as the WITH query "users", so a select returned the
    # CTE's rows and a delete with NOT IN (SELECT ... FROM users) removed rows it must not.
    from mizzle import alias, in_, not_in

    only = qb.select(Users).from_(Users).where(eq(Users.id, 1)).cte("users")  # reads the table
    on = eq(Posts.author_id, Users.id)
    refused = [
        qb.with_(only).select(Users.email).from_(Users),
        qb.with_(only)
        .delete(Posts)
        .where(not_in(Posts.author_id, qb.select(Users.id).from_(Users))),
        qb.with_(only).select(Posts.id).from_(Posts).join(Users, on),
        qb.with_(only).update(Posts).set(title="x").from_(Users).where(on),
        qb.with_(only).delete(Posts).using(Users).where(on),
        qb.with_(only).merge(Posts).using(Users).on(on).when_matched_then_delete(),
        qb.with_(only).select(alias(Users, "u").email).from_(alias(Users, "u")),
        qb.with_(only).query(Users).find_many(),
        qb.with_(only).query(Posts).find_many(with_={"author": True}),
        qb.with_(only)
        .query(Posts)
        .find_many(where=in_(Posts.author_id, qb.select(Users.id).from_(Users))),
        # A nested WITH covers its own subquery only.
        qb.select(Posts.id)
        .from_(Posts)
        .where(in_(Posts.author_id, qb.with_(only).select(Users.id).from_(Users))),
        # A later CTE of the same WITH sees it.
        qb.with_(only, qb.select(Users.id).from_(Users).cte("later")).select(Posts.id).from_(Posts),
    ]
    for query in refused:
        with pytest.raises(QueryError, match="rename the CTE"):
            query.to_sql()
    # The CTE by its own name, the table a write changes, and a sibling subquery are fine.
    assert 'FROM "users"' in qb.with_(only).select(only.c("email", str)).from_(only).to_sql()[0]
    qb.with_(only).delete(Users).where(eq(Users.id, 2)).to_sql()
    qb.with_(only).update(Users).set(bio="x").where(eq(Users.id, 2)).to_sql()
    nested = qb.with_(only).select(only.c("id", int)).from_(only)
    sql_, _ = qb.select(Users.id).from_(Users).where(in_(Users.id, nested)).to_sql()
    assert sql_.endswith('FROM "users")')


def test_subquery_column_is_not_captured_by_a_same_named_table(qb: QueryBuilder) -> None:
    # Q2: a column of the subquery "users" was written "users"."email" inside a subquery over
    # "qc_shop"."users", which PostgreSQL bound to the inner table.
    from mizzle import exists

    sub = qb.select({"id": Users.id, "email": Users.email}).from_(Users).subquery("users")
    email = sub.c("email", str)
    inner = qb.select(ShopUsers.id).from_(ShopUsers).where(eq(ShopUsers.email, email))
    with pytest.raises(QueryError, match="alias"):
        qb.select(email).from_(sub).where(exists(inner)).to_sql()
    cte = qb.select({"email": Users.email}).from_(Users).cte("users")
    inner = qb.select(ShopUsers.id).from_(ShopUsers).where(eq(ShopUsers.email, cte.c("email", str)))
    with pytest.raises(QueryError, match="alias"):
        qb.with_(cte).select(cte.c("email", str)).from_(cte).where(exists(inner)).to_sql()
    # Inside its own FROM, and in a subquery over another name, it is fine.
    other = qb.select(Posts.id).from_(Posts).where(eq(Posts.title, email))
    qb.select(email).from_(sub).where(exists(other)).to_sql()


def test_relational_aliases_avoid_user_names(qb: QueryBuilder) -> None:
    # Q3: relational queries named their FROM items t1, t2, ...; a user alias "t1" in a
    # where-subquery was refused with a message about tables the user never named.
    from mizzle import alias, exists

    t1 = alias(Posts, "t1")
    has_posts = qb.select(t1.id).from_(t1).where(eq(t1.author_id, Users.id))
    sql_, _ = qb.query(Users).find_many(where=exists(has_posts), with_={"posts": True}).to_sql()
    assert 'FROM "posts" AS "t1" WHERE "t1"."author_id" = "t2"."id"' in sql_
    assert '"users" AS "t2"' in sql_
    assert '"posts" AS "t3"' in sql_
    # An alias of the queried table itself was silently read as the outer row.
    me = alias(Users, "t1")
    same = qb.select(me.id).from_(me).where(eq(me.id, Users.id))
    sql_, _ = qb.query(Users).find_many(where=exists(same)).to_sql()
    assert '"t1"."id" = "t2"."id"' in sql_


def test_a_select_used_as_a_value_is_a_parenthesized_subquery(qb: QueryBuilder) -> None:
    # R4: UPDATE ... SET bio = SELECT ... and WHERE bio = SELECT ... were syntax errors.
    from mizzle import max_

    latest = qb.select(max_(Posts.title)).from_(Posts).where(eq(Posts.author_id, Users.id))
    sql_, _ = qb.update(Users).set(bio=latest).where(eq(Users.id, 1)).to_sql()
    assert sql_.startswith('UPDATE "users" SET "bio" = (SELECT max("posts"."title") FROM')
    sql_, _ = qb.select(Users.id).from_(Users).where(eq(Users.bio, cast(Any, latest))).to_sql()
    assert '"users"."bio" = (SELECT max(' in sql_


def test_two_subqueries_or_ctes_of_one_name_do_not_capture_each_other(qb: QueryBuilder) -> None:
    # Q1: any CTE or subquery of the name was accepted, so WHERE "s"."x" = "s"."x" compared
    # the inner one with itself: EXISTS matched every row, a delete removed the wrong ones.
    from mizzle import alias, exists, gt, lt

    users = qb.select({"x": Users.id}).from_(Users)
    outer = users.subquery("s")
    inner = qb.select({"x": Posts.author_id}).from_(Posts).subquery("s")
    x, y = outer.c("x", int), inner.c("x", int)
    match = exists(qb.select(y).from_(inner).where(eq(y, x)))
    cte = users.cte("s")
    z = cte.c("x", int)
    twin = users.subquery("s")  # the same query, but another FROM item
    for query in (
        qb.select(x).from_(outer).where(match),
        qb.delete(Posts).using(outer).where(match),
        qb.with_(cte).select(z).from_(cte).where(exists(qb.select(y).from_(inner).where(eq(y, z)))),
        qb.select(x)
        .from_(outer)
        .where(exists(qb.select(twin.c("x", int)).from_(twin).where(gt(twin.c("x", int), x)))),
    ):
        with pytest.raises(QueryError, match="another CTE or subquery"):
            query.to_sql()

    # One source under several objects is fine: a recursive self-reference, alias(cte) made
    # twice, a CTE built twice by a function.
    tree = qb.recursive("tree", qb.select({"n": Users.id}).from_(Users)).step(
        lambda t: qb.select({"n": t.c("n", int) + 1}).from_(t).where(lt(t.c("n", int), 9))
    )
    deeper = qb.select(alias(tree, "b").c("n", int)).from_(alias(tree, "b"))
    n = alias(tree, "a").c("n", int)
    deeper = deeper.where(gt(alias(tree, "b").c("n", int), n))
    qb.with_(tree).select(n).from_(alias(tree, "a")).where(exists(deeper)).to_sql()

    def active() -> Any:
        return qb.select({"n": Users.id}).from_(Users).where(gt(Users.id, 1)).cte("active")

    sql_, _ = qb.with_(active()).select(active().c("n", int)).from_(active()).to_sql()
    assert sql_.endswith('SELECT "active"."n" FROM "active"')

    # Columns of a subquery that is not read itself, over a filtered copy of it.
    copy = users.where(gt(Users.id, 1)).subquery("s")
    assert qb.select(x).from_(copy).to_sql()[0].startswith('SELECT "s"."x" FROM (')
    nested = qb.select(x).from_(copy).where(eq(x, 1))
    with pytest.raises(QueryError, match="another CTE or subquery"):
        qb.select(x).from_(outer).where(exists(nested)).to_sql()


def test_a_cte_is_read_only_where_its_with_is_in_scope(qb: QueryBuilder) -> None:
    # Q2: read elsewhere, the CTE "users" silently was the table "users".
    from mizzle import in_, sql

    only = qb.select({"id": Users.id}).from_(Users).where(eq(Users.id, 1)).cte("users")
    ids = qb.select(only.c("id", int)).from_(only)
    later = ids.cte("later")
    for query in (
        ids,
        qb.delete(Posts).where(in_(Posts.author_id, ids)),
        qb.query(Posts).find_many(where=in_(Posts.author_id, ids)),
        qb.with_(later, only).select(later.c("id", int)).from_(later),
        ids.union(qb.with_(only).select(only.c("id", int)).from_(only)),
        # The nested WITH ends with its subquery.
        qb.select(Posts.id)
        .from_(Posts)
        .where(in_(Posts.id, qb.with_(only).select(only.c("id", int)).from_(only)))
        .where(in_(Posts.author_id, ids)),
    ):
        with pytest.raises(QueryError, match="no WITH query of that name is in scope"):
            query.to_sql()
    other = qb.select({"id": Posts.id}).from_(Posts).cte("users")
    with pytest.raises(QueryError, match="another WITH query"):
        qb.with_(other).select(only.c("id", int)).from_(only).to_sql()
    for query in (
        qb.with_(only, later).select(later.c("id", int)).from_(later),
        qb.with_(only).delete(Posts).where(in_(Posts.author_id, ids)),
        qb.with_(only).delete(Posts).where(eq(Posts.id, 1)).returning(in_(Posts.author_id, ids)),
        qb.with_(only).insert(Posts).from_select([Posts.author_id], ids),
        qb.with_(only).query(Posts).find_many(where=in_(Posts.author_id, ids)),
        qb.with_(only).select(Posts.id).from_(Posts).where(in_(Posts.author_id, ids.union(ids))),
    ):
        query.to_sql()
    raw = sql("WITH users AS ({}) {}", only.query, ids)  # the text holds the WITH
    assert qb.runner.compile(raw).sql.endswith(') SELECT "users"."id" FROM "users"')


def test_an_alias_named_like_its_table_does_not_match_itself(qb: QueryBuilder) -> None:
    # Q3: WHERE "users"."bio" = "users"."email" compared the inner row with itself.
    from mizzle import alias, exists

    me = alias(Users, "users")
    for outer, inner in ((Users, me), (me, Users)):
        found = qb.select(inner.id).from_(inner).where(eq(inner.bio, outer.email))
        with pytest.raises(QueryError, match="alias"):
            qb.select(outer.id).from_(outer).where(exists(found)).to_sql()
    qb.select(me.id).from_(me).where(eq(Users.id, 1)).to_sql()  # one table: nothing to mix up


def test_a_cte_or_from_subquery_does_not_see_the_from_items_next_to_it(qb: QueryBuilder) -> None:
    # Q4: they were checked against these items, and RETURNING after its own statement's
    # items were forgotten, so valid queries were refused.
    from mizzle import exists

    moved = qb.update(Users).set(bio="x").where(eq(Users.id, 1)).returning(Users.id)
    for name in ("moved", "users"):
        cte = moved.cte(name)
        source = qb.with_(cte).select(cte.c("id", int)).from_(cte)
        if name == "moved":  # beside another schema's "users"
            source = source.join(ShopUsers, eq(ShopUsers.id, cte.c("id", int)))
        source.to_sql()
    mine = qb.select({"id": Posts.id}).from_(Posts).where(eq(Posts.author_id, Users.id))
    cte, sub = mine.cte("mine"), mine.subquery("mine")
    beside = eq(ShopUsers.id, 1)
    for inner in (
        qb.with_(cte).select(cte.c("id", int)).from_(cte).join(ShopUsers, beside),
        qb.select(sub.c("id", int)).from_(ShopUsers).join(sub, beside),
        # ON is before the join that brings in the other "users".
        qb.select(Posts.id)
        .from_(Posts)
        .join(Kinds, eq(Kinds.id, Users.id))
        .join(ShopUsers, beside),
    ):
        qb.select(Users.id).from_(Users).where(exists(inner)).to_sql()
        with pytest.raises(QueryError, match="qc_shop"):  # here it would be captured
            bad = inner.where(eq(Users.id, 1))
            qb.select(Users.id).from_(Users).where(exists(bad)).to_sql()
    # RETURNING reads the statement's items, so a subquery in it is checked too.
    shop = qb.select(ShopUsers.id).from_(ShopUsers).where(eq(ShopUsers.email, Users.email))
    with pytest.raises(QueryError, match="qc_shop"):
        qb.delete(Users).where(eq(Users.id, 1)).returning(exists(shop)).to_sql()


def test_a_query_in_a_raw_slot_gets_no_parentheses(qb: QueryBuilder) -> None:
    # Q5: EXISTS ((SELECT ...)) and (SELECT ...) UNION ALL (SELECT ...) broke on SQLite,
    # (SELECT ...) AND true on PostgreSQL.
    from mizzle import sql

    ids = qb.select(Users.id).from_(Users)
    text_ = 'SELECT "users"."id" FROM "users"'
    raw = sql("{} UNION ALL {}", ids, ids)
    assert qb.runner.compile(raw).sql == f"{text_} UNION ALL {text_}"
    where = ids.where(sql("EXISTS ({})", ids)).to_sql()[0]
    assert where == f"{text_} WHERE EXISTS ({text_})"
    where = ids.where(eq(Users.id, sql("{}", ids))).to_sql()[0]  # an operand: grouped
    assert where == f'{text_} WHERE "users"."id" = ({text_})'


def test_a_with_on_the_first_query_of_a_union_covers_the_others(qb: QueryBuilder) -> None:
    # Q6: the second query could not read the CTE, or read a table of its name.
    few = qb.select({"id": Users.id}).from_(Users).where(eq(Users.id, 7)).cte("users")
    ids = qb.select(few.c("id", int)).from_(few)
    first = qb.with_(few).select(few.c("id", int)).from_(few).where(eq(few.c("id", int), 8))
    body, read = '"users" AS (SELECT "users"."id" AS "id" FROM "users" WHERE', 'FROM "users"'
    sql_, params = first.union(ids.where(eq(few.c("id", int), 9))).to_sql()
    assert sql_ == (
        f'WITH {body} "users"."id" = $1) (SELECT "users"."id" {read} WHERE "users"."id" = $2) '
        f'UNION (SELECT "users"."id" {read} WHERE "users"."id" = $3)'
    )
    assert params == (7, 8, 9)
    posts = qb.select(Posts.id).from_(Posts)
    sql_, _ = first.union(posts).union_all(ids).order_by(few.c("id", int) + 1).limit(1).to_sql()
    assert sql_.startswith("WITH ") and sql_.count("WITH") == 1
    # Not needed: the WITH stays where it was, and the table can be read beside it.
    sql_, _ = first.union(qb.select(Users.id).from_(Users)).to_sql()
    assert sql_.startswith('(WITH "users" AS')
    with pytest.raises(QueryError, match="rename the CTE"):
        first.union(ids.union(qb.select(Users.id).from_(Users))).to_sql()


def test_a_select_is_parenthesized_wherever_an_expression_goes(qb: QueryBuilder) -> None:
    # Q7: CAST(SELECT ...), THEN SELECT ..., ORDER BY SELECT ... were syntax errors.
    from mizzle import case_, count, desc, max_, nullable, percentile_disc, sum_
    from mizzle import cast as cast_

    top = cast(Any, qb.select(max_(Posts.id)).from_(Posts))
    q = '(SELECT max("posts"."id") FROM "posts")'
    ids = qb.select(Users.id).from_(Users)
    for query, expected in (
        (qb.select(cast_(top, text())).from_(Users), f"CAST({q} AS text)"),
        (
            qb.select(case_().when(eq(Users.id, 1), top).else_(top)).from_(Users),
            f"THEN {q} ELSE {q} END",
        ),
        (qb.select(nullable(top)).from_(Users), f"SELECT {q} FROM"),
        (ids.order_by(top), f"ORDER BY {q}"),
        (ids.order_by(desc(top)), f"ORDER BY {q} DESC"),
        (qb.select(count()).from_(Users).group_by(top), f"GROUP BY {q}"),
        (qb.select(sum_(Users.id).over(order_by=[top])).from_(Users), f"OVER (ORDER BY {q})"),
        (qb.select(percentile_disc(0.5, top)).from_(Users), f"(ORDER BY {q} ASC)"),
        (qb.query(Users).find_many(order_by=[top]), f"ORDER BY {q}"),
    ):
        assert expected in query.to_sql()[0]


def test_an_alias_named_excluded_does_not_capture_excluded(qb: QueryBuilder) -> None:
    # Q8: excluded."id" in a subquery over it was the alias's row.
    from mizzle import alias, excluded, max_

    def upsert(name: str, own: bool) -> Any:
        old = alias(Users, name)
        latest = qb.select(max_(old.bio)).from_(old)
        if own:
            latest = latest.where(eq(old.id, excluded(Users.id)))
        insert = qb.insert(Users).values(email="a")
        return insert.on_conflict_do_update(target=Users.email, set_={"bio": latest})

    with pytest.raises(QueryError, match=r"excluded\(Users\.id\)"):
        upsert("excluded", True).to_sql()
    upsert("excluded", False).to_sql()
    upsert("old", True).to_sql()
