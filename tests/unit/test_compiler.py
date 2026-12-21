from typing import Any
from typing import cast as cast_

import pytest

from mizzle.core.compiler import CompiledQuery
from mizzle.core.errors import QueryError
from mizzle.core.query.builder import QueryBuilder
from mizzle.core.sql.nodes import Node
from mizzle.core.sql.operators import (
    and_,
    between,
    count,
    desc,
    eq,
    excluded,
    gt,
    ilike,
    in_,
    is_null,
    lt,
    not_,
    not_in,
    or_,
    placeholder,
)
from mizzle.core.sql.raw import sql
from mizzle.dialects.postgres.compiler import PostgresCompiler
from tests.models import Posts, Role, Users


def compile_(node: Node) -> tuple[str, tuple[Any, ...]]:
    c = PostgresCompiler().compile(node)
    return c.sql, c.params


def test_eq_binds_param() -> None:
    assert compile_(eq(Users.id, 1)) == ('"users"."id" = $1', (1,))


def test_column_vs_column() -> None:
    assert compile_(eq(Posts.author_id, Users.id)) == ('"posts"."author_id" = "users"."id"', ())


def test_eq_none_is_rejected() -> None:
    with pytest.raises(QueryError, match="use is_null"):
        eq(Users.bio, None)


def test_none_in_a_list_is_rejected() -> None:
    # F25: NOT IN with a NULL never matches, IN never matches the NULL.
    for build in (in_, not_in):
        with pytest.raises(QueryError, match="use is_null"):
            build(Users.bio, ["zzz", None])


def test_enum_param_is_encoded() -> None:
    assert compile_(eq(Users.role, Role.ADMIN)) == ('"users"."role" = $1', ("admin",))


def test_nested_bool_groups_get_parens() -> None:
    cond = and_(eq(Users.id, 1), or_(gt(Users.id, 5), lt(Users.id, 2)), None)
    assert compile_(cond) == (
        '"users"."id" = $1 AND ("users"."id" > $2 OR "users"."id" < $3)',
        (1, 5, 2),
    )


def test_and_with_single_condition_is_that_condition() -> None:
    cond = eq(Users.id, 1)
    assert and_(cond, None) is cond


def test_and_needs_a_condition() -> None:
    with pytest.raises(QueryError):
        and_(None)


def test_not() -> None:
    assert compile_(not_(eq(Users.id, 1))) == ('NOT ("users"."id" = $1)', (1,))


def test_in_list() -> None:
    assert compile_(in_(Users.id, [1, 2])) == ('"users"."id" IN ($1, $2)', (1, 2))


def test_empty_in_matches_nothing() -> None:
    assert compile_(in_(Users.id, [])) == ("false", ())
    assert compile_(not_in(Users.id, [])) == ("true", ())


def test_is_null_between_ilike() -> None:
    assert compile_(is_null(Users.bio)) == ('"users"."bio" IS NULL', ())
    assert compile_(between(Users.id, 1, 9)) == ('"users"."id" BETWEEN $1 AND $2', (1, 9))
    assert compile_(ilike(Users.email, "%@x.com")) == ('"users"."email" ILIKE $1', ("%@x.com",))


def test_functions_and_order() -> None:
    assert compile_(count()) == ("count(*)", ())
    assert compile_(count(Users.id, distinct=True)) == ('count(DISTINCT "users"."id")', ())
    assert compile_(desc(Users.id, nulls="last")) == ('"users"."id" DESC NULLS LAST', ())


def test_excluded() -> None:
    assert compile_(excluded(Users.email)) == ('excluded."email"', ())


def test_raw_sql_with_args_and_braces() -> None:
    raw = sql("select '{{}}'::jsonb, {} from x where id = {}", Users.email, 5)
    assert compile_(raw) == ('select \'{}\'::jsonb, "users"."email" from x where id = $1', (5,))


def test_raw_identifier_is_quoted() -> None:
    assert compile_(sql("select * from {}", sql.identifier('we"ird'))) == (
        'select * from "we""ird"',
        (),
    )


@pytest.mark.parametrize(
    ("template", "args"),
    [("{} {}", (1,)), ("{}", (1, 2)), ("{name}", (1,)), ("{!r}", (1,))],
)
def test_raw_slot_errors(template: str, args: tuple[Any, ...]) -> None:
    with pytest.raises(QueryError):
        sql(template, *args)


def test_placeholders_bind_by_name() -> None:
    compiled = PostgresCompiler().compile(
        and_(eq(Users.role, placeholder("role")), gt(Users.id, 3))
    )
    assert compiled.has_placeholders
    bound = compiled.bind({"role": Role.ADMIN})
    assert bound.params == ("admin", 3)
    assert not bound.has_placeholders


def test_bind_rejects_missing_and_unknown() -> None:
    compiled = PostgresCompiler().compile(eq(Users.id, placeholder("id")))
    with pytest.raises(QueryError, match="missing values for placeholders: id"):
        compiled.bind({})
    with pytest.raises(QueryError, match="unknown placeholders: x"):
        compiled.bind({"id": 1, "x": 2})


def test_too_many_params() -> None:
    with pytest.raises(QueryError, match="at most 32767"):
        PostgresCompiler().compile(in_(Users.id, range(32768)))


def test_compiled_query_is_plain_data() -> None:
    assert CompiledQuery("x", (), ()) == CompiledQuery("x", (), ())


def test_raw_sql_without_values_is_literal() -> None:
    assert compile_(sql("name ~ '^[a-z]{3,32}$' and data @> '{\"a\": 1}'")) == (
        "name ~ '^[a-z]{3,32}$' and data @> '{\"a\": 1}'",
        (),
    )


def test_a_placeholder_int_too_big_for_its_column_is_a_clear_error() -> None:
    # F28 follow-up: a literal too big for an integer column is cast to bigint, but a
    # placeholder's type is fixed when the query is compiled: the driver failed with a
    # DataError that hid the value. It is a QueryError naming the column.
    query = PostgresCompiler().compile(eq(Users.id, placeholder("id")))
    with pytest.raises(QueryError, match=r"Users\.id.*too big"):
        query.bind({"id": 3_000_000_000})
    assert query.bind({"id": 7}).params == (7,)


def test_a_value_next_to_excluded_is_encoded_by_its_column() -> None:
    # G26: excluded(col) gave no column to encode the value next to it: a custom()
    # encoder never ran and the driver got the raw int.
    from mizzle.core.schema.table import Table
    from mizzle.core.sql.nodes import Expr
    from mizzle.core.sql.operators import ne
    from mizzle.pg import custom, integer

    class Coded(Table, name="coded"):
        id = integer().primary_key()
        c = custom("text", py_type=int, encode=lambda v: str(v), decode=lambda s: int(s))

    c = cast_("Expr[object]", cast_(object, excluded(Coded.c)))
    assert compile_(ne(c, 5)) == ('excluded."c" <> $1', ("5",))


def test_none_in_a_bound_in_list_is_refused() -> None:
    # G28: in_/not_in with a placeholder bound to a list holding None silently matched
    # nothing (n <> ALL ('{2,NULL}') is never true); a literal list already raised (F25).
    for build in (in_, not_in):
        query = PostgresCompiler().compile(build(Users.id, placeholder("ids")))
        with pytest.raises(QueryError, match="use is_null"):
            query.bind({"ids": [2, None]})
        assert query.bind({"ids": [2]}).params == ([2],)


def test_union_order_by_a_column_that_is_not_selected_is_refused(qb: QueryBuilder) -> None:
    # G31: a column missing from the first select fell back to its bare name, which
    # silently named another output column: ORDER BY "bio" sorted by the email.
    first = qb.select({"id": Users.id, "bio": Users.email}).from_(Users)
    query = first.union(qb.select({"id": Users.id, "bio": Users.email}).from_(Users))
    with pytest.raises(QueryError, match=r"Users\.bio"):
        query.order_by(desc(Users.bio)).to_sql()
    assert query.order_by(desc(Users.email)).to_sql()[0].endswith('ORDER BY "bio" DESC')
    plain = qb.select(Users.id).from_(Users).union(qb.select(Posts.id).from_(Posts))
    with pytest.raises(QueryError, match=r"Users\.email"):
        plain.order_by(Users.email).to_sql()


def test_raw_operands_are_parenthesized() -> None:
    # G32: flag <> $1 AND $2 read as (flag <> $1) AND $2; the parentheses B01 added
    # inside and_/or_ are needed next to every operator. An IN list item keeps its text.
    raw = sql("{} OR {}", 1, 2)
    assert compile_(eq(Users.id, raw)) == ('"users"."id" = ($1 OR $2)', (1, 2))
    assert compile_(is_null(raw)) == ("($1 OR $2) IS NULL", (1, 2))
    # One operand already (a parameter, a call, a group, ANY (...)) keeps its text.
    for text in ("{}", "now({})", "({} OR true)", "ANY ({})"):
        assert compile_(eq(Users.id, sql(text, 1)))[0] == '"users"."id" = ' + text.format("$1")
    assert compile_(in_(Users.id, cast_("list[int]", [sql("1"), 2]))) == (
        '"users"."id" IN (1, $1)',
        (2,),
    )


def test_any_on_the_left_is_moved_to_the_right() -> None:
    # G34: eq(any_([1, 2]), n) compiled to ANY ($1) = n, a syntax error.
    from mizzle import any_

    assert compile_(lt(any_([1, 2]), Users.id)) == ('"users"."id" > ANY ($1)', ([1, 2],))
    with pytest.raises(QueryError, match="ANY"):
        compile_(ilike(any_(["a"]), Users.email))


def test_raw_comment_does_not_swallow_the_parenthesis() -> None:
    cond = and_(sql("a > 0 -- it's"), not_(sql("b")), eq(Users.id, sql("1 -- d")))
    assert compile_(cond) == (
        '(a > 0 -- it\'s\n) AND (NOT (b)) AND "users"."id" = (1 -- d\n)',
        (),
    )
    assert compile_(desc(sql("a -- b"))) == ("a -- b\n DESC", ())


@pytest.mark.parametrize(
    "text",
    ["a <> '--'", "a = E'\\'--'", "a = $x$--$x$", '"--" = 1', "a /* -- */ > 1", "a -- b\n > 1"],
)
def test_raw_without_an_open_comment_keeps_its_text(text: str) -> None:
    assert compile_(and_(sql(text), sql("b"))) == (f"({text}) AND (b)", ())


def test_nested_conditions_keep_their_brackets() -> None:
    # Up to 50 conditions, so the text of CHECK constraints and of cached queries stays.
    a, b, c = is_null(Users.id), sql("x OR y -- z"), gt(Users.id, 1)
    x, z = '"users"."id" IS NULL', '"users"."id" > $1'
    raw = "(x OR y -- z\n)"
    assert compile_(and_(and_(a, b), c))[0] == f"({x} AND {raw}) AND {z}"
    assert compile_(or_(a, or_(b, c)))[0] == f"{x} OR ({raw} OR {z})"
    assert compile_(and_(a, or_(b, and_(b, a)), c))[0] == (
        f"{x} AND ({raw} OR ({raw} AND {x})) AND {z}"
    )
    assert compile_(and_(and_(b), a))[0] == f"({raw}) AND {x}"


def test_many_nested_conditions_are_flat() -> None:
    # A RecursionError after a few hundred rounds of c = or_(c, x).
    condition = and_(sql("a OR b -- c"), eq(Users.id, 0))
    for i in range(3000):
        condition = or_(condition, eq(Users.id, i)) if i else or_(condition, sql("d -- e"))
    text, params = compile_(condition)
    start = '((a OR b -- c\n) AND "users"."id" = $1) OR (d -- e\n) OR "users"."id" = $2 OR '
    assert text.startswith(start)
    assert text.count("(") == 3 and params == (0, *range(1, 3000))
