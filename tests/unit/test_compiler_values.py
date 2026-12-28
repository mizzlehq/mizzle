"""How values become SQL: literals in DDL, parameters next to a column, and the values of a
prepared query's placeholders."""

import datetime as dt
import enum
import uuid
from dataclasses import replace
from decimal import Decimal
from typing import cast as cast_

import pytest

from mizzle import cast, coalesce, exists, in_, nullable, row_number
from mizzle import sqlite as lite
from mizzle.core.compiler import CompiledQuery, Compiler, interval_text
from mizzle.core.errors import QueryError
from mizzle.core.query.builder import QueryBuilder
from mizzle.core.schema.column import Column, ColumnBase
from mizzle.core.schema.table import Table
from mizzle.core.snapshot import TableSnap, constraint_names, not_null_name, sequence_defaults
from mizzle.core.sql.alias import alias_table
from mizzle.core.sql.nodes import Cast, Node, Param, Placeholder
from mizzle.core.sql.operators import all_, any_, eq, gt
from mizzle.core.steps import widens
from mizzle.dialects.mysql.compiler import MySQLCompiler
from mizzle.dialects.postgres.compiler import PostgresCompiler
from mizzle.dialects.sqlite.compiler import SQLiteCompiler
from mizzle.pg import (
    array,
    bigint,
    date,
    double_precision,
    integer,
    jsonb,
    numeric,
    smallint,
    text,
)
from mizzle.pg import uuid as uuid_


class Level(enum.IntEnum):
    LOW = 1


class Things(Table, name="things"):
    id = uuid_().primary_key()
    small = smallint()
    n = integer()
    big = bigint()
    price = numeric(10, 2)
    ratio = double_precision()
    name = text()
    day = date()
    tags = array(integer())
    doc = jsonb[object]()


TD = dt.timedelta


def same(column: ColumnBase, value: object) -> Node:
    return eq(cast_("Column[object]", column), value)


def pg(node: Node) -> tuple[str, tuple[object, ...]]:
    done = PostgresCompiler().compile(node)
    return done.sql, done.params


# -- literals ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (None, "NULL"),
        (True, "true"),
        (False, "false"),
        (Level.LOW, "'1'"),
        (7, "7"),
        (-7, "-7"),
        (1.5, "1.5"),
        (0.0, "0.0"),
        (-0.0, "'-0'"),
        (float("nan"), "'NaN'"),
        (float("inf"), "'Infinity'"),
        (float("-inf"), "'-Infinity'"),
        (Decimal("1.50"), "1.50"),
        (Decimal("NaN"), "'NaN'"),
        (Decimal("Infinity"), "'Infinity'"),
        (Decimal("-Infinity"), "'-Infinity'"),
        (b"\x00\xff", "'\\x00ff'::bytea"),
        ("it's", "'it''s'"),
        (dt.date(2024, 1, 2), "'2024-01-02'"),
        (dt.time(3, 4, 5), "'03:04:05'"),
        (dt.datetime(2024, 1, 2, 3, 4, 5), "'2024-01-02 03:04:05'"),
        (uuid.UUID(int=1), "'00000000-0000-0000-0000-000000000001'"),
        ({"a": [1, None]}, "'{\"a\": [1, null]}'"),
        ([1, "b"], "ARRAY[1, 'b']"),
        ((1, 2), "ARRAY[1, 2]"),
        ([], "'{}'"),
        (TD(hours=2), "'02:00:00'::interval"),
    ],
)
def test_literal(value: object, text: str) -> None:
    assert Compiler().literal(value) == text


@pytest.mark.parametrize("value", [Decimal("sNaN"), object(), "a\x00b"])
def test_values_that_have_no_literal(value: object) -> None:
    with pytest.raises(QueryError, match=r"signaling NaN|cannot write object|NUL"):
        Compiler().literal(value)


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (TD(), "00:00:00"),
        (TD(days=1), "1 day"),
        (TD(days=2), "2 days"),
        (TD(days=1, hours=1), "1 day 01:00:00"),
        (TD(hours=-1), "-1 days +23:00:00"),
        (TD(days=-1), "-1 days"),
        (TD(hours=12, minutes=34, seconds=56), "12:34:56"),
        (TD(seconds=3661), "01:01:01"),
        (TD(microseconds=1), "00:00:00.000001"),
        (TD(seconds=59, milliseconds=250), "00:00:59.25"),
        (TD(days=3, microseconds=10), "3 days 00:00:00.00001"),
    ],
)
def test_interval_text_is_what_postgresql_prints(value: dt.timedelta, text: str) -> None:
    assert interval_text(value) == text


def test_a_json_default_is_json_text() -> None:
    compiler = Compiler()
    assert compiler.column_literal(Things.doc, [1, "a"]) == "'[1, \"a\"]'"
    assert compiler.column_literal(Things.doc, None) == "NULL"
    assert compiler.column_literal(Things.tags, [1, 2]) == "ARRAY[1, 2]"


# -- parameters next to a column -----------------------------------------------------


@pytest.mark.parametrize(
    ("column", "value", "sent", "as_type"),
    [
        (Things.small, 2**15 - 1, 2**15 - 1, None),
        (Things.small, -(2**15), -(2**15), None),
        (Things.small, 2**15, 2**15, "bigint"),
        (Things.small, -(2**15) - 1, -(2**15) - 1, "bigint"),
        (Things.n, 2**31 - 1, 2**31 - 1, None),
        (Things.n, 2**31, 2**31, "bigint"),
        (Things.n, 2**63 - 1, 2**63 - 1, "bigint"),
        (Things.n, -(2**63), -(2**63), "bigint"),
        (Things.n, 2**63, 2**63, "numeric"),
        (Things.n, -(2**63) - 1, -(2**63) - 1, "numeric"),
        (Things.big, 2**63 - 1, 2**63 - 1, None),
        (Things.big, 2**63, 2**63, "numeric"),
        (Things.n, 2.0, 2, None),
        (Things.n, Decimal("3"), 3, None),
        (Things.n, 3e9, 3_000_000_000, "bigint"),
        (Things.n, Decimal("3E+9"), 3_000_000_000, "bigint"),
    ],
)
def test_an_integer_goes_in_a_type_that_holds_it(
    column: ColumnBase, value: object, sent: int, as_type: str | None
) -> None:
    text, params = pg(same(column, value))
    assert params == (sent,) and type(params[0]) is int
    assert text.endswith(" = $1" if as_type is None else f" = CAST($1 AS {as_type})")


@pytest.mark.parametrize(
    ("column", "value", "error"),
    [
        (Things.n, 1.5, "Things.n is an integer column; a float"),
        (Things.n, Decimal("1.5"), "Things.n is an integer column; a Decimal"),
        (Things.n, True, "Things.n is an integer column; a bool"),
        (Things.tags, [1.5], "Things.tags is an integer column; a float"),
        (Things.price, 1.5, "Things.price expects Decimal | int; got float"),
        (Things.price, True, "Things.price expects Decimal | int; got bool"),
        (Things.day, dt.datetime(2024, 1, 1), "Things.day expects date; got datetime"),
    ],
)
def test_a_value_the_driver_would_change_is_refused(
    column: ColumnBase, value: object, error: str
) -> None:
    with pytest.raises(QueryError) as caught:
        pg(same(column, value))
    assert str(caught.value).startswith(error)


@pytest.mark.parametrize(
    ("node", "text", "params"),
    [
        (any_([1, 2]), "ANY (CAST($1 AS bigint[]))", ([1, 2],)),
        (all_([1, 2.5]), "ALL (CAST($1 AS double precision[]))", ([1, 2.5],)),
        (any_(["a"]), "ANY (CAST($1 AS text[]))", (["a"],)),
        (eq(Things.n, any_([1, 2])), '"things"."n" = ANY ($1)', ([1, 2],)),
        (
            eq(Things.n, any_([1, 2**40])),
            '"things"."n" = ANY (CAST($1 AS bigint[]))',
            ([1, 2**40],),
        ),
        (
            gt(Things.n, all_([1, 2**63])),
            '"things"."n" > ALL (CAST($1 AS numeric[]))',
            ([1, 2**63],),
        ),
        (
            eq(Things.n + 1, any_([1, 2])),
            '("things"."n" + $1) = ANY (CAST($2 AS bigint[]))',
            (1, [1, 2]),
        ),
        (
            in_(Things.n, [1, 2**40]),
            '"things"."n" IN ($1, CAST($2 AS bigint))',
            (1, 2**40),
        ),
    ],
)
def test_lists(node: Node, text: str, params: tuple[object, ...]) -> None:
    assert pg(node) == (text, params)


def test_whole_numbers_in_a_nested_array_are_integers() -> None:
    text, params = pg(same(Things.tags, [[1, 2.0], [Decimal(3), 4]]))
    assert (text, params) == ('"things"."tags" = $1', ([[1, 2], [3, 4]],))
    [[_, two], [three, _]] = cast_("list[list[object]]", params[0])
    assert type(two) is int and type(three) is int


# -- casts ---------------------------------------------------------------------------


def test_a_json_value_in_ddl_is_text() -> None:
    ddl = PostgresCompiler(inline_literals=True)
    for value, shown in (([1, 2], "[1, 2]"), ((1, 2), "[1, 2]"), ({"a": 1}, '{"a": 1}')):
        assert ddl.compile(Cast(Param(value), "jsonb")).sql == f"CAST('{shown}' AS jsonb)"
        assert ddl.compile(Cast(Param(value), "json")).sql == f"CAST('{shown}' AS json)"
    assert ddl.compile(Cast(Param([1, 2]), "int[]")).sql == "CAST(ARRAY[1, 2] AS int[])"
    assert ddl.compile(Cast(Param("a"), "jsonb")).sql == "CAST('a' AS jsonb)"
    assert ddl.compile(Cast(Things.n, "jsonb")).sql == 'CAST("things"."n" AS jsonb)'
    assert pg(Cast(Param([1, 2]), "jsonb")) == ("CAST($1 AS jsonb)", ([1, 2],))


# -- output names --------------------------------------------------------------------


@pytest.mark.parametrize("compiler", [SQLiteCompiler, MySQLCompiler])
def test_a_computed_column_has_a_name(qb: QueryBuilder, compiler: type[Compiler]) -> None:
    inner = qb.select({"m": Things.n}).from_(Things).subquery("s")
    for node, name in (
        (Things.n, None),
        (Things.n + 1, None),
        (nullable(Things.n), "n"),
        (cast(Things.n, text()), "n"),
        (nullable(cast(Things.n, text())), "n"),
        (coalesce(Things.n, 1), "coalesce"),
        (nullable(coalesce(Things.n, 1)), "coalesce"),
        (row_number().over(), "row_number"),
        (cast(row_number().over(), text()), "row_number"),
    ):
        written = compiler().compile(qb.select(node).from_(Things)).sql.replace("`", '"')
        head = written.split(" FROM ")[0]
        assert head.endswith(f' AS "{name}"') if name else ' AS "' not in head, written
    outer = qb.select(cast(inner.c("m", int), text())).from_(inner)
    assert ' AS "m" FROM ' in compiler().compile(outer).sql.replace("`", '"')


# -- an alias with the name of a table that has a schema -----------------------------


class AuxUsers(Table, name="users", schema="aux"):
    id = lite.integer().primary_key()


class AuxOther(Table, name="other", schema="aux"):
    id = lite.integer().primary_key()


class Other(Table, name="other"):
    id = lite.integer().primary_key()


@pytest.mark.parametrize("compiler", [SQLiteCompiler, MySQLCompiler, PostgresCompiler])
def test_an_alias_that_takes_the_name_of_a_table_in_its_schema(
    qb: QueryBuilder, compiler: type[Compiler]
) -> None:
    def query(inner: type[AuxOther] | type[Other]) -> Node:
        found = qb.select(inner.id).from_(inner).where(eq(AuxUsers.id, inner.id))
        return qb.select(AuxUsers.id).from_(AuxUsers).where(exists(found))

    # Only PostgreSQL reads "aux"."users"."id" in the table itself.
    taken = query(alias_table(AuxOther, "users"))
    if compiler is PostgresCompiler:
        assert '"aux"."users"."id" = "users"."id"' in compiler().compile(taken).sql
    else:
        with pytest.raises(QueryError) as caught:
            compiler().compile(taken)
        assert str(caught.value).replace("`", '"') == (
            'AuxUsers.id is written "aux"."users"."id", and where it is used the alias "users" '
            'of "aux"."other" takes that name too: give the alias another name'
        )
    for fine in (alias_table(AuxOther, "o"), alias_table(Other, "users"), AuxOther):
        assert compiler().compile(query(fine)).sql.count("SELECT") == 2


# -- values of placeholders ----------------------------------------------------------


def test_bind_keeps_what_is_known_of_the_query() -> None:
    p = Placeholder("a")
    for flag in ("raw", "locking", "dynamic", "opaque", "writes"):
        then = CompiledQuery("t ?", (None, 9), (p, None))
        query = replace(CompiledQuery("q ? ?", (5, None), (None, p), then=then), **{flag: True})
        done = query.bind({"a": 1})
        assert done == replace(
            CompiledQuery("q ? ?", (5, 1), (None, None)),
            then=CompiledQuery("t ?", (1, 9), (None, None)),
            **{flag: True},
        )
        assert not done.has_placeholders and query.has_placeholders


def test_bind_writes_a_mark_for_each_value_of_a_list() -> None:
    sql = "a IN (?) AND b = ? AND c IN (?)"
    one, two = Placeholder("one", in_list=True), Placeholder("two", in_list=True)
    query = CompiledQuery(
        sql, (None, 7, None), (one, None, two), lists=((0, 6), (2, sql.rindex("?")))
    )
    done = query.bind({"one": [1, 2, 3], "two": (4,)})
    assert done.sql == "a IN (?, ?, ?) AND b = ? AND c IN (?)"
    assert done.params == (1, 2, 3, 7, 4) and done.placeholders == (None,) * 5
    done = query.bind({"one": [], "two": [4, 5]})
    assert done.sql == "a IN (SELECT NULL WHERE FALSE) AND b = ? AND c IN (?, ?)"
    assert done.params == (7, 4, 5)


@pytest.mark.parametrize(
    ("slot", "value", "error"),
    [
        (Placeholder("a", in_list=True), 5, "need a sequence"),
        (Placeholder("a", in_list=True), "abc", "not a string"),
        (Placeholder("a", in_list=True), [1, None], "None in an"),
        (Placeholder("a", Things.n, in_list=True), [[1, 2]], "need a flat list"),
        (Placeholder("a", Things.n), 2**31, "Things.n holds integer values"),
        (Placeholder("a", Things.n), 1.5, "is an integer column"),
        (Placeholder("a", Things.name, validate_write=True), 5, "Things.name"),
        (Placeholder("a", page_count="limit"), -1, "limit must be a non-negative int"),
        (Placeholder("a", page_count="offset"), 2**63, "offset must be a non-negative int"),
        (Placeholder("a", page_count="limit"), True, "limit must be"),
    ],
)
def test_bind_refuses_a_wrong_value(slot: Placeholder, value: object, error: str) -> None:
    query = CompiledQuery("?", (None,), (slot,))
    with pytest.raises((QueryError, TypeError, ValueError), match=error):
        query.bind({"a": value})


def test_bind_encodes_the_value_as_the_column() -> None:
    for slot, value, sent in (
        (Placeholder("a", Things.n), 2.0, 2),
        (Placeholder("a", Things.n), 2**31 - 1, 2**31 - 1),
        (Placeholder("a", page_count="limit"), 0, 0),
        (Placeholder("a", page_count="limit"), 2**63 - 1, 2**63 - 1),
        (Placeholder("a", Things.name, validate_write=True), "x", "x"),
        (Placeholder("a"), 1.5, 1.5),
    ):
        [got] = CompiledQuery("?", (None,), (slot,)).bind({"a": value}).params
        assert got == sent and type(got) is type(sent)


# -- schema names and types ----------------------------------------------------------


def test_the_range_of_a_sequence() -> None:
    assert sequence_defaults("integer", 1) == (1, 2**31 - 1)
    assert sequence_defaults("smallint", 5) == (1, 2**15 - 1)
    assert sequence_defaults("integer", -1) == (-(2**31), -1)
    assert sequence_defaults("other", 1) == (1, 2**63 - 1)


def test_not_null_names_avoid_the_other_constraints() -> None:
    parts = {
        "name": "t",
        "primary_key": {"name": "t_a_not_null", "columns": ["a"]},
        "uniques": {"t_b_not_null": {}, "t_b_not_null1": {}},
        "checks": {"c": {}},
        "foreign_keys": {"f": {}},
    }
    table = cast_(TableSnap, cast_(object, parts))
    assert constraint_names(table) == [
        ("t_a_not_null", "primary key"),
        ("t_b_not_null", "unique constraint"),
        ("t_b_not_null1", "unique constraint"),
        ("c", "check"),
        ("f", "foreign key"),
    ]
    assert not_null_name(table, "a") == "t_a_not_null1"
    assert not_null_name(table, "b") == "t_b_not_null2"
    assert not_null_name(table, "c") is None
    table["primary_key"] = None
    assert not_null_name(table, "a") is None


@pytest.mark.parametrize(
    ("old", "new", "fits"),
    [
        ("integer", "text", True),
        ("uuid", "text", True),
        ("boolean", "text", True),
        ("character(3)", "text", True),
        ("numeric(5,2)", "text", True),
        ("jsonb", "text", False),
        ("smallint", "bigint", True),
        ("integer", "integer", True),
        ("bigint", "integer", False),
        ("integer", "numeric", True),
        ("real", "double precision", True),
        ("double precision", "real", False),
        ("character", "character(1)", True),
        ("character(2)", "character", False),
        ("character varying(5)", "character varying(5)", True),
        ("character varying(5)", "character varying(4)", False),
        ("character varying(5)", "character varying", True),
        ("character varying", "character varying(5)", False),
        ("character varying(5)", "character(9)", False),
        ("numeric(5,2)", "numeric(6,2)", True),
        ("numeric(5,2)", "numeric(6,3)", False),
        ("numeric(5)", "numeric(6,1)", False),
        ("numeric(5)", "numeric(6,0)", True),
        ("integer[]", "bigint[]", True),
        ("bigint[]", "integer[]", False),
        ("integer[]", "bigint", False),
    ],
)
def test_widens(old: str, new: str, fits: bool) -> None:
    assert widens(old, new) is fits
