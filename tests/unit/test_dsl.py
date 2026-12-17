import importlib.util
import inspect
from pathlib import Path

import pytest

from mizzle import Table
from mizzle.core.errors import SchemaError
from mizzle.dialects.postgres import PostgresDialect
from mizzle.kit.dsl import load, to_mizzle, to_python
from mizzle.kit.snapshot import build_snapshot

EXAMPLE = Path(__file__).parents[2] / "examples" / "schema-language"
dialect = PostgresDialect()


def tables_of(module_path: Path) -> list[type[Table]]:
    spec = importlib.util.spec_from_file_location(module_path.stem, module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return [
        v
        for v in vars(module).values()
        if inspect.isclass(v) and issubclass(v, Table) and v is not Table
    ]


def test_the_generated_python_is_the_same_schema(tmp_path: Path) -> None:
    # The .mizzle file and the Python written from it give the same snapshot.
    text = (EXAMPLE / "app.mizzle").read_text()
    out = tmp_path / "schema_out.py"
    out.write_text(to_python(text))
    expected = build_snapshot(load(text), dialect)
    assert build_snapshot(tables_of(out), dialect)["tables"] == expected["tables"]
    assert build_snapshot(tables_of(out), dialect)["enums"] == expected["enums"]


def test_the_example_is_up_to_date() -> None:
    text = (EXAMPLE / "app.mizzle").read_text()
    assert to_python(text, "app.mizzle") == (EXAMPLE / "app.py").read_text()


def test_columns() -> None:
    [t] = load(
        """
        table things {
          id    uuid @id @default(gen_random_uuid())
          code  char(3)
          price numeric(10, 2)? @default(0)
          at    timestamptz(3)?
          note  text @default("it's \\"ok\\"")
          tags  int[]
          other citext?
        }
        """
    )
    columns = build_snapshot([t], dialect)["tables"]["public.things"]["columns"]
    assert {k: (c["type"], c["not_null"], c["default"]) for k, c in columns.items()} == {
        "id": ("uuid", True, "gen_random_uuid()"),
        "code": ("character(3)", True, None),
        "price": ("numeric(10,2)", False, "0"),
        "at": ("timestamp(3) with time zone", False, None),
        "note": ("text", True, "'it''s \"ok\"'"),
        "tags": ("integer[]", True, None),
        "other": ("citext", False, None),
    }


def test_table_directives_and_schema() -> None:
    [t] = load(
        """
        table shop.items {
          a integer
          b integer
          c text?
          @@id(a, b)
          @@unique(c)
          @@index(b, a)
        }
        """
    )
    snap = build_snapshot([t], dialect)["tables"]["shop.items"]
    assert snap["primary_key"] is not None and snap["primary_key"]["columns"] == ["a", "b"]
    assert [u["columns"] for u in snap["uniques"].values()] == [["c"]]
    assert snap["indexes"]["items_b_a_idx"]["columns"] == ["b", "a"]


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("table t {\n  a integer -> nope.id\n}", ":2: -> nope.id: no table 'nope'"),
        ("table t {\n  a integer -> t.b\n}", ":2: -> t.b: no column 'b' in 't'"),
        ("table t {\n  a integer @wat\n}", ":2: unknown attribute @wat"),
        ("table t {\n  a integer(4)\n}", ":2: integer takes no size"),
        ("table t {\n  a integer\n  a text\n}", ":3: column 'a' is defined twice"),
        ("table t {\n  a integer @on_delete(cascade)\n}", ":2: @on_delete and @on_update need"),
        ("table t {\n  a integer -> t.a @on_delete(boom)\n}", ":2: @on_delete(boom): use one of"),
        ("enum e { x }\ntable t {\n  a e @default(y)\n}", ":3: 'y' is not a value of enum 'e'"),
        ("table t {\n  a integer\n  @@index(b)\n}", ":3: @@index: no column 'b' in 't'"),
        ("table t {\n  a integer\n", ":1: table 't' has no closing '}'"),
        ("tabel t {}", ":1: expected 'table' or 'enum', found 'tabel'"),
        ("table t {\n  a integer extra\n}", ":2: unexpected 'extra'"),
        ("table t {\n  a integer\n  @@index(lower(a))\n}", ":3: @@index on expressions needs"),
        (
            "table t {\n  a integer\n  @@id(a) @using(gin)\n}",
            ":3: unknown attribute @using on @@id",
        ),
    ],
)
def test_errors_name_the_line(source: str, message: str) -> None:
    with pytest.raises(SchemaError) as error:
        load(source, "x.mizzle")
    assert f"x.mizzle{message}" in str(error.value)


def test_a_snapshot_written_as_mizzle_reads_back_the_same() -> None:
    # pull --out app.mizzle: every table, index and name survives the round trip.
    text = """
    enum mood { happy, "very sad" }

    table users {
      id     serial @id
      email  text   @unique
      config jsonb? @default('{}')
      mood   mood   @default('happy'::mood)
      tags   text[] @default(ARRAY[]::text[])
      @@index(lower(email)) @unique @name("users_email_lower")
      @@index(tags) @using(gin)
      @@index(id) @where(id > 10) @name("big_ids")
    }

    table app.posts {
      a    integer
      b    integer
      user integer? -> users.id @on_delete(set_null)
      @@id(a, b) @name("posts_key")
      @@unique(a, user)
      @@index(a, b DESC) @name("posts_a_b")
    }
    """
    before = build_snapshot(load(text), dialect)
    after = build_snapshot(load(to_mizzle(before)), dialect)
    assert after["tables"] == before["tables"]
    assert after["enums"] == before["enums"]
    assert "config_ = " in to_python(text)  # config is a Table method: the attribute gets _


def test_to_mizzle_names_what_it_cannot_write() -> None:
    [t] = load("table t {\n  a integer\n}")
    snapshot = build_snapshot([t], dialect)
    snapshot["tables"]["public.t"]["checks"]["t_a_check"] = {
        "name": "t_a_check",
        "expression": "a > 0",
    }
    with pytest.raises(SchemaError, match=r"cannot write these yet: public.t: check t_a_check"):
        to_mizzle(snapshot)


@pytest.mark.parametrize(
    "default",
    [
        '"a\\" ) @unique //',  # SQL: the name a\ then ")"; the .mizzle reader: one string
        "'line one\nline two'",  # a string over two lines
        "1 ) @check(x",
    ],
)
def test_to_mizzle_refuses_sql_that_would_not_read_back(default: str) -> None:
    # A default or index from a pulled database is written as raw SQL. If the .mizzle
    # reader would split it differently, the text could add attributes of its own.
    [t] = load("table t {\n  a integer\n}")
    snapshot = build_snapshot([t], dialect)
    snapshot["tables"]["public.t"]["columns"]["a"]["default"] = default
    with pytest.raises(SchemaError, match=r"cannot write these yet: public\.t\.a: default"):
        to_mizzle(snapshot)


def test_to_mizzle_refuses_a_name_with_a_line_break() -> None:
    [t] = load("table t {\n  a integer\n  b integer\n  @@unique(a, b)\n}")
    snapshot = build_snapshot([t], dialect)
    [u] = snapshot["tables"]["public.t"]["uniques"].values()
    u["name"] = "evil\n}\ntable x {"
    with pytest.raises(SchemaError, match=r"cannot write these yet: public\.t: unique"):
        to_mizzle(snapshot)
