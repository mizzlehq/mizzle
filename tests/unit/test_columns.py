import enum
from typing import Any

import pytest

from mizzle.core.errors import QueryError
from mizzle.core.naming import snake_case
from mizzle.core.schema.types import integer, numeric, text, varchar
from mizzle.core.sql.nodes import Raw
from mizzle.dialects.postgres.types import array, jsonb, pg_enum, serial


class Color(enum.StrEnum):
    RED = "red"
    DARK_BLUE = "dark_blue"


class Thing:
    id = serial().primary_key()
    count = integer().not_null()
    note = text()
    color = pg_enum(Color).not_null()
    colors = array(pg_enum(Color).not_null())
    meta = jsonb[dict[str, Any]]()


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("BlogPost", "blog_post"),
        ("HTTPLog", "http_log"),
        ("createdAt", "created_at"),
        ("users", "users"),
    ],
)
def test_snake_case(name: str, expected: str) -> None:
    assert snake_case(name) == expected


def test_nullability() -> None:
    assert Thing.note.nullable
    assert not Thing.count.nullable
    assert Thing.id.is_primary_key and not Thing.id.nullable


def test_required_on_insert() -> None:
    assert Thing.count.required_on_insert
    assert not Thing.id.required_on_insert  # serial is generated
    assert not Thing.note.required_on_insert  # nullable
    assert not integer().not_null().default(0).required_on_insert
    assert not integer().not_null().default_fn(lambda: 1).required_on_insert


def test_set_name_records_attr_and_owner() -> None:
    assert Thing.count.attr == "count"
    assert Thing.count.table is Thing
    assert Thing.count.qualified_name == "Thing.count"


def test_db_name_and_casing() -> None:
    col = integer()
    col.attr = "authorId"
    assert col.db_name() == "authorId"
    assert col.db_name("snake_case") == "author_id"
    assert text("explicit").db_name("snake_case") == "explicit"


def test_unloaded_instance_attribute_raises() -> None:
    row = Thing()
    with pytest.raises(AttributeError, match=r"Thing\.count was not selected"):
        _ = row.count


def test_validate_types() -> None:
    Thing.count.validate(5)
    Thing.note.validate(None)
    Thing.count.validate(Raw(("1",)))  # SQL expressions are not type-checked
    with pytest.raises(QueryError, match=r"Thing\.count expects int; got str"):
        Thing.count.validate("5")
    with pytest.raises(QueryError, match="got bool"):
        Thing.count.validate(True)
    with pytest.raises(QueryError, match="NOT NULL"):
        Thing.count.validate(None)
    with pytest.raises(QueryError):
        Thing.color.validate("red")  # must be the enum, not its value
    Thing.meta.validate({"any": "json"})


def test_validate_checks_array_elements() -> None:
    # F29: asyncpg's int encoder calls int(), so [1.9, True] was stored as [1, 1].
    from decimal import Decimal

    from mizzle.pg import custom

    numbers = array(integer())
    numbers.validate([1, None, 3])
    numbers.validate([[1, None], [2, 3]])  # extra dimensions
    for bad in (1.9, Decimal("2.7"), True, "4"):
        with pytest.raises(QueryError, match=f"expects int; got {type(bad).__name__}"):
            numbers.validate([1, bad])
    with pytest.raises(QueryError, match="got float"):
        numbers.validate([[1], [2.5]])
    Thing.colors.validate([Color.RED, None])  # NULL elements are allowed
    with pytest.raises(QueryError, match=r"Thing\.colors element expects Color; got str"):
        Thing.colors.validate(["red"])
    with pytest.raises(QueryError, match="got int"):
        array(array(integer())).validate([[1], 2])
    array(custom("my_vector", py_type=list)).validate([[1, 2], [3, 4]])  # a list is one value
    array(custom("citext")).validate([["a", None], [1]])  # untyped: anything goes


def test_sql_types() -> None:
    assert varchar(255).sql_type == "varchar(255)"
    assert numeric(10, 2).sql_type == "numeric(10, 2)"
    assert Thing.color.sql_type == "color"
    assert Thing.colors.sql_type == "color[]"
    assert Thing.meta.sql_type == "jsonb"


def test_enum_codec() -> None:
    assert Thing.color.encode(Color.DARK_BLUE) == "dark_blue"
    assert Thing.color.decode("red") is Color.RED
    assert Thing.colors.encode([Color.RED]) == ["red"]
    assert Thing.colors.decode(["red", "dark_blue"]) == [Color.RED, Color.DARK_BLUE]
    assert Thing.color.decode(None) is None


def test_array_codecs_apply_at_matrix_leaves() -> None:
    from datetime import UTC, datetime

    from mizzle.pg import timestamp

    colors = array(pg_enum(Color))
    matrix = [[Color.RED, None], [Color.DARK_BLUE, Color.RED]]
    labels = [["red", None], ["dark_blue", "red"]]
    assert colors.encode(matrix) == labels
    assert colors.decode(labels) == matrix
    stamps = array(timestamp(tz=True))
    assert stamps.decode([[datetime.max, None]]) == [[datetime.max.replace(tzinfo=UTC), None]]


def test_untyped_custom_array_codecs_apply_at_matrix_leaves() -> None:
    from mizzle.pg import custom

    # custom() without py_type accepts any value, so a nested list is a dimension.
    names = array(custom("citext", decode=str.upper, encode=str.lower))
    assert names.decode([["a", None], ["b", "c"]]) == [["A", None], ["B", "C"]]
    assert names.encode([["A", None], ["B", "C"]]) == [["a", None], ["b", "c"]]
    # With py_type=list a list is one value of the element type.
    vectors = array(custom("my_vector", py_type=list, decode=tuple))
    assert vectors.decode([[1, 2], [3, 4]]) == [(1, 2), (3, 4)]
