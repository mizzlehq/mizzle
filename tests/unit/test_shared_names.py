"""Names and defaults that the database would refuse, or read in another way."""

import datetime as dt

import pytest

from mizzle import Constraint, QueryError, Table, index
from mizzle.core.errors import SchemaError
from mizzle.dialects.postgres import PostgresDialect
from mizzle.kit.dsl import to_snapshot
from mizzle.kit.snapshot import build_snapshot
from mizzle.pg import array, date, integer, timestamp


@pytest.mark.parametrize(
    "source",
    [
        "table a {\n x int\n @@index(x) @name(i)\n}\ntable b {\n x int\n @@index(x) @name(i)\n}\n",
        "table a {\n x int\n @@index(x) @name(b)\n}\ntable b {\n x int\n}\n",
        "table a {\n x int\n @@index(x) @name(b_pkey)\n}\ntable b {\n x int @id\n}\n",
        "enum a { x }\ntable a {\n x int\n}\n",
    ],
)
def test_two_things_of_one_name(source: str) -> None:
    with pytest.raises(SchemaError, match="rename one"):
        to_snapshot(source)


def test_the_same_names_in_two_schemas_are_fine() -> None:
    class One(Table, name="one"):
        x = integer()

        @classmethod
        def config(cls) -> list[Constraint]:
            return [index("i").on(cls.x)]

    class Two(Table, name="one", schema="s"):
        x = integer()

        @classmethod
        def config(cls) -> list[Constraint]:
            return [index("i").on(cls.x)]

    assert len(build_snapshot([One, Two], PostgresDialect())["tables"]) == 2


def test_sqlite_table_needs_a_stored_column() -> None:
    with pytest.raises(SchemaError, match="needs a column that is not generated"):
        to_snapshot("table t {\n x int @generated(1)\n}\n", dialect="sqlite")


def test_default_of_a_date_array_refuses_a_datetime() -> None:
    moment = dt.datetime(2024, 1, 2, 15)
    with pytest.raises(QueryError, match="expects date; got datetime"):
        array(date()).default([dt.date(2024, 1, 1), moment])
    assert array(timestamp()).default([moment]).default_value == [moment]


def test_long_names_that_postgresql_cuts_to_one() -> None:
    from mizzle.dialects.postgres.compiler import PostgresCompiler

    key = PostgresCompiler().name_key
    assert key("é" * 40 + "a") == key("é" * 40 + "b") != key("é" * 30)
    assert key("short") == "short"
