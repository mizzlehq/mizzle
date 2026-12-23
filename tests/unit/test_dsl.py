import enum
import importlib.util
import inspect
import io
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from mizzle import Table, sql
from mizzle.core.errors import SchemaError
from mizzle.core.snapshot import Snapshot
from mizzle.dialects.postgres import PostgresDialect
from mizzle.kit.dsl import format_mizzle, load, to_mizzle, to_python, to_snapshot
from mizzle.kit.snapshot import build_snapshot
from mizzle.pg import integer, pg_enum
from tests.integration.test_fuzz_migrations import Spec, sanitize, schemas, snapshot_of

EXAMPLE = Path(__file__).parents[2] / "examples" / "schema-language"
dialect = PostgresDialect()
LONG = "a" * 64  # a name the database would shorten


def tables_of(module_path: Path) -> list[type[Table]]:
    spec = importlib.util.spec_from_file_location(module_path.stem, module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return [
        v
        for v in vars(module).values()
        if inspect.isclass(v) and issubclass(v, Table) and "__table__" in vars(v)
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
        ("table t {\n  a integer @on_delete(cascade)\n}", ":2: reference options need a reference"),
        ("table t {\n  a integer -> t.a @on_delete(boom)\n}", ":2: @on_delete(boom): use one of"),
        ("enum e { x }\ntable t {\n  a e @default(y)\n}", ":3: 'y' is not a value of enum 'e'"),
        ("table t {\n  a integer\n  @@index(b)\n}", ":3: @@index: no column 'b' in 't'"),
        ("table t {\n  a integer\n", ":1: table 't' has no closing '}'"),
        ("tabel t {}", ":1: expected 'table', 'view', 'enum' or 'role', found 'tabel'"),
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
    # A foreign key to a table that was not pulled has nothing to point at.
    snapshot = to_snapshot("table a {\n  id integer @id\n}\ntable b {\n  a integer -> a.id\n}")
    del snapshot["tables"]["public.a"]
    with pytest.raises(SchemaError, match=r"cannot write these yet: public\.b: foreign key"):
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
    with pytest.raises(SchemaError, match=r"cannot write these yet: name 'evil"):
        to_mizzle(snapshot)


def views_of(snapshot: Snapshot) -> dict[str, dict[str, object]]:
    views = snapshot.get("views", {})
    return {k: {f: x for f, x in v.items() if f != "columns"} for k, v in views.items()}


@settings(
    max_examples=150,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(schemas())
def test_random_schemas_round_trip(spec: Spec) -> None:
    # Any schema mizzle can hold is written as .mizzle and read back the same: tables,
    # enums, roles, views and schemas.
    snapshot = snapshot_of(sanitize(spec))
    back = to_snapshot(to_mizzle(snapshot))
    for key in ("tables", "enums", "roles"):
        assert back.get(key, {}) == snapshot.get(key, {}), key
    assert sorted(back["schemas"]) == sorted(snapshot["schemas"])
    assert views_of(back) == views_of(snapshot)


def test_every_feature() -> None:
    text = """
    role app_user @login @no_inherit

    enum shop.status { open, "on hold", closed }

    table shop.`Odd Name` @comment("a \\"quoted\\" note") @unlogged @storage(fillfactor: 70) {
      id      integer        @identity(by_default, start: 100, increment: 5, cycle)
      price   numeric(10, 2)
      qty     integer
      total   numeric        @generated(price * qty) @virtual
      code    text           @collate("C") @comment("SKU") @unique(nulls_not_distinct)
      status  shop.status    @default(open)
      `a b`   text?          @id(deferrable)
      @@check(qty > 0)
      @@check(price >= 0) @name("price_ok") @not_valid
      @@index(lower(code)) @name("code_lower") @using(btree) @ops(text_pattern_ops)
      @@index(price, qty) @with(fillfactor: 90) @nulls_not_distinct @unique
      @@rls(force)
      @@policy(own) @for(select) @to(app_user) @using(qty > 0)
      @@policy("no deletes") @for(delete) @using(false) @restrictive
    }

    table lines {
      a    integer @initially_deferred -> shop.`Odd Name`.id @deferrable
      b    text
      @@foreign_key(a, b) -> shop.`Odd Name`(id, `a b`) @name("lines_fk") @on_delete(cascade)
    }

    view busy @materialized {
      id integer
      @@index(id) @unique
    } as (
      SELECT id FROM shop."Odd Name" WHERE qty > 10
    )
    """
    snapshot = to_snapshot(text)
    table = snapshot["tables"]["shop.Odd Name"]
    assert table.get("comment") == 'a "quoted" note' and table.get("unlogged")
    assert table["columns"]["id"].get("identity") is not None
    assert table["columns"]["total"].get("generated") == {
        "expression": "price * qty",
        "stored": False,
    }
    assert table["columns"]["code"].get("collation") == "C"
    assert sorted(table["checks"]) == ["Odd Name_check", "price_ok"]
    assert table.get("rls") == {"enabled": True, "force": True}
    assert sorted(table.get("policies", {})) == ["no deletes", "own"]
    assert snapshot["enums"]["shop.status"]["values"] == ["open", "on hold", "closed"]
    assert snapshot.get("roles", {})["app_user"]["login"]
    assert snapshot.get("views", {})["public.busy"]["materialized"]
    assert snapshot["tables"]["public.lines"]["foreign_keys"]["lines_fk"]["ref_columns"] == [
        "id",
        "a b",
    ]
    back = to_snapshot(to_mizzle(snapshot))
    for key in ("tables", "enums", "roles"):
        assert back.get(key) == snapshot.get(key), key
    assert views_of(back) == views_of(snapshot)


def test_a_file_name_cannot_add_code_to_the_python_module() -> None:
    # The file name goes into the module's docstring. A name with \""" and a line break
    # ended the docstring, and the rest of the name ran as Python on import.
    import ast

    evil = 'x"""\nimport os; os.system("echo owned")  #.mizzle'
    module = ast.parse(to_python("table t {\n  a integer\n}", evil))
    assert not [n for n in module.body if isinstance(n, ast.Import) and n.names[0].name == "os"]
    first = module.body[0]
    assert isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)


# -- review findings ------------------------------------------------------------------


def round_trip(snapshot: Snapshot) -> Snapshot:
    back = to_snapshot(to_mizzle(snapshot))
    assert back["tables"] == snapshot["tables"]
    assert back["enums"] == snapshot["enums"]
    return back


def test_an_enum_whose_name_needs_quotes_is_still_an_enum() -> None:
    # `My Role` and shop.`My Role` were read as custom types, not the enum.
    snapshot = to_snapshot(
        "enum `My Role` { a, b }\nenum shop.`Kind` { x }\n"
        "table t {\n  r `My Role` @default(a)\n  k shop.`Kind`?\n}"
    )
    columns = snapshot["tables"]["public.t"]["columns"]
    assert columns["r"]["type"] == '"My Role"' and columns["k"]["type"] == 'shop."Kind"'
    round_trip(snapshot)


def test_two_unique_constraints_on_one_column_are_both_written() -> None:
    snapshot = to_snapshot(
        'table t {\n  email text @unique\n  @@unique(email) @name("t_email_uq")\n}'
    )
    assert sorted(snapshot["tables"]["public.t"]["uniques"]) == ["t_email_key", "t_email_uq"]
    round_trip(snapshot)


def test_types_a_builder_would_refuse_are_written_as_sql() -> None:
    # interval(3) and a vector without dimensions: written as plain words, they failed to
    # read back (one with a TypeError traceback).
    snapshot = to_snapshot("table t {\n  a integer\n}")
    columns = snapshot["tables"]["public.t"]["columns"]
    for name, sql_type in (("d", "interval(3)"), ("v", "vector"), ("h", "halfvec")):
        columns[name] = {"name": name, "type": sql_type, "not_null": False, "default": None}
    round_trip(snapshot)


def test_a_bare_vector_is_a_clear_error() -> None:
    with pytest.raises(SchemaError, match=r"x\.mizzle:2: vector needs a size"):
        load("table t {\n  v vector\n}", "x.mizzle")


def test_an_enum_without_its_closing_brace_is_an_error() -> None:
    with pytest.raises(SchemaError, match=r"x\.mizzle:1: enum 'role' has no closing '\}'"):
        load("enum role { admin, member", "x.mizzle")


def test_ops_default_alone_means_no_operator_class() -> None:
    snapshot = to_snapshot("table t {\n  a text\n  @@index(a) @using(gin) @ops(default)\n}")
    [index_snap] = snapshot["tables"]["public.t"]["indexes"].values()
    assert not any(index_snap.get("opclasses", []))


def test_made_up_names_fit_in_63_bytes() -> None:
    long_a, long_b = "a" * 30, "b" * 30
    snapshot = to_snapshot(
        f"table {'t' * 20} {{\n  {long_a} integer\n  {long_b} integer\n"
        f"  @@index({long_a}, {long_b})\n  @@check({long_a} > 0)\n}}"
    )
    table = snapshot["tables"][f"public.{'t' * 20}"]
    assert all(len(n.encode()) <= 63 for n in [*table["indexes"], *table["checks"]])
    round_trip(snapshot)


def test_an_index_cannot_share_a_unique_constraint_name() -> None:
    # A unique constraint creates an index of its own name: CREATE failed with
    # 'relation "t_a_key" already exists'.
    with pytest.raises(SchemaError, match="t_a_key"):
        to_snapshot("table t {\n  a text @unique\n  @@index(a) @unique\n}")


# -- formatter ------------------------------------------------------------------------

MESSY = """


// accounts
enum   role{admin,member}
table users   @comment("people") {
      id serial @id
   email     varchar(255)   @unique    // sign-in name
  comment text?



        role role @default(member)
  @@index( email )   @name("by_email")
}
view active_users {
id integer
} as (
  select id
    from users   -- two spaces stay

  where role = 'admin'
)
"""

MESSY_FORMATTED = """// accounts
enum role{admin,member}
table users @comment("people") {
  id      serial       @id
  email   varchar(255) @unique // sign-in name
  comment text?

  role role @default(member)
  @@index( email ) @name("by_email")
}
view active_users {
  id integer
} as (
  select id
    from users   -- two spaces stay

  where role = 'admin'
)
"""


def test_format_lays_out_a_file() -> None:
    # Indents, spaces between parts, lined-up columns, blank lines. Text in ( ) is SQL
    # and stays as written; so does a column named like a keyword.
    assert format_mizzle(MESSY) == MESSY_FORMATTED
    assert format_mizzle(MESSY_FORMATTED) == MESSY_FORMATTED


def test_format_refuses_a_file_that_does_not_load() -> None:
    with pytest.raises(SchemaError, match=r"x\.mizzle:2: "):
        format_mizzle("table t {\n  a integer @nope\n}", "x.mizzle")


def test_the_examples_are_formatted() -> None:
    for path in ("examples/schema-language/app.mizzle",):
        text = Path(path).read_text()
        assert format_mizzle(text) == text, path


@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(schemas())
def test_a_pulled_file_is_already_formatted(spec: Spec) -> None:
    text = to_mizzle(snapshot_of(sanitize(spec)))
    assert format_mizzle(text) == text


@settings(max_examples=200, deadline=None)
@given(st.data())
def test_spaces_and_blank_lines_do_not_change_the_result(data: st.DataObject) -> None:
    # Random spaces, tabs and blank lines between the parts of each line, outside ( ).
    lines: list[str] = []
    sql = False
    for line in MESSY_FORMATTED.split("\n"):
        sql = sql or line.endswith("as (")
        if sql or "(" in line:
            lines.append(line)
            continue
        spaces = st.sampled_from([" ", "  ", "\t", " \t "])
        gaps = data.draw(st.lists(spaces, min_size=8, max_size=8))
        code, slashes, comment = line.partition("//")  # a comment's text is the user's
        words = [*code.split(), *([slashes + comment] if slashes else [])]
        lines.append(gaps[0] + "".join(w + gaps[(i + 1) % 8] for i, w in enumerate(words)))
        if line.endswith("{"):  # blank lines the formatter removes
            lines.extend([""] * data.draw(st.integers(0, 2)))
    assert format_mizzle("\n".join(lines)) == MESSY_FORMATTED


def test_the_format_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mizzle.kit.cli import main

    messy, tidy = tmp_path / "a.mizzle", tmp_path / "b.mizzle"
    messy.write_text(MESSY)
    tidy.write_text(MESSY_FORMATTED)
    assert main(["format", "--check", str(messy), str(tidy)]) == 1
    assert capsys.readouterr().out == f"Would format {messy}\n"
    assert messy.read_text() == MESSY
    assert main(["format", str(messy), str(tidy)]) == 0
    assert messy.read_text() == MESSY_FORMATTED
    assert main(["format", "--check", str(messy)]) == 0
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(MESSY.encode())))
    capsys.readouterr()
    assert main(["format", "-"]) == 0
    assert capsys.readouterr().out == MESSY_FORMATTED
    messy.write_text("table t {\n  a integer @nope\n}\n")
    assert main(["format", str(messy)]) == 1
    assert f"{messy}:2: unknown attribute @nope" in capsys.readouterr().err


@pytest.mark.parametrize("type_text", ["cosine_distance", "l2_distance(1, 2)", "inner_product"])
def test_a_function_in_mizzle_pg_is_not_a_type(type_text: str) -> None:
    # cosine_distance and friends are vector operators, not column types. They were read as
    # types: "needs a size", then a TypeError traceback. Like citext, an unknown name is a
    # type as written.
    snapshot = to_snapshot(f"table t {{\n  a {type_text}\n}}", "x.mizzle")
    assert snapshot["tables"]["public.t"]["columns"]["a"]["type"] == type_text.replace(" ", "")


def python_snapshot(tmp_path: Path, source: str) -> Snapshot:
    """The snapshot of the Python module the source turns into."""
    out = tmp_path / f"schema_{abs(hash(source))}.py"
    out.write_text(to_python(source))
    return build_snapshot(tables_of(out), dialect)


def test_role_flags_take_nothing_in_parentheses() -> None:
    # S05: @login(false) checked only that @login was there, and made a login role.
    for flag in ("login", "create_db", "create_role", "no_inherit"):
        with pytest.raises(SchemaError, match=rf"x\.mizzle:1: @{flag} takes nothing in \( \)"):
            to_snapshot(f"role reviewer @{flag}(false)", "x.mizzle")


@pytest.mark.parametrize(
    "line",
    [
        "@@policy(p) @for(select) @using()",
        "@@policy(p) @to()",
        "@@policy(p) @with_check()",
        "@@policy(p) @for()",
        "@@index(id) @unique @where()",
        "@@index(id) @using()",
        "@@index(id) @name()",
    ],
)
def test_an_empty_value_in_parentheses_is_an_error(line: str) -> None:
    # S06: @using() made a policy without a condition, @to() one for PUBLIC, and @where()
    # an index over every row.
    with pytest.raises(SchemaError, match=r"x\.mizzle:4: @\w+\(\) is empty"):
        to_snapshot(f"table t {{\n  id int\n  @@rls\n  {line}\n}}", "x.mizzle")


def test_empty_values_on_columns_and_tables_are_errors() -> None:
    for source in (
        "table t @comment() {\n  id int\n}",
        "table t {\n  id int @comment()\n}",
        "table t {\n  id int @collate()\n}",
    ):
        with pytest.raises(SchemaError, match=r"\(\) is empty"):
            to_snapshot(source, "x.mizzle")


def test_two_policies_with_one_name_are_an_error() -> None:
    # S07: the second policy replaced the first.
    source = "table t {\n  n int\n  @@rls\n  @@policy(p) @using(n=1)\n  @@policy(p) @using(n=2)\n}"
    with pytest.raises(SchemaError, match="policy 'p' is defined twice"):
        to_snapshot(source, "x.mizzle")


def test_two_primary_keys_are_an_error() -> None:
    # S08: the second @@id replaced the first.
    with pytest.raises(SchemaError, match="more than one primary key"):
        to_snapshot("table t {\n  a int\n  b int\n  @@id(a)\n  @@id(b)\n}", "x.mizzle")
    with pytest.raises(SchemaError, match="more than one primary key"):
        to_snapshot("table t {\n  a int @id\n  b int\n  @@id(b)\n}", "x.mizzle")


def test_a_column_takes_one_reference() -> None:
    # S09: the second -> replaced the first.
    source = "table a { id int @id }\ntable b { id int @id }\ntable c {\n  x int -> a.id -> b.id\n}"
    with pytest.raises(SchemaError, match=r"x\.mizzle:4: a column takes one -> reference"):
        to_snapshot(source, "x.mizzle")


def test_a_reference_to_a_table_with_a_non_latin_name(tmp_path: Path) -> None:
    # S10: the relation name came from ASCII words only, so it was empty: IndexError.
    source = "table `用户` { id int @id }\ntable posts { uid int -> `用户`.id }"
    assert python_snapshot(tmp_path, source)["tables"] == to_snapshot(source)["tables"]


@pytest.mark.parametrize("type_name", ["vector", "halfvec", "sparsevec"])
def test_a_quoted_vector_without_a_size_imports(tmp_path: Path, type_name: str) -> None:
    # S11: `vector` was written as pg.vector() with no size: TypeError on import.
    source = f"table t {{ x `{type_name}` }}"
    assert python_snapshot(tmp_path, source)["tables"] == to_snapshot(source)["tables"]


def test_a_view_column_takes_no_attributes() -> None:
    # S13: @typo on a view column was ignored.
    with pytest.raises(SchemaError, match=r"x\.mizzle:1: unknown attribute @typo on view"):
        to_python("view v { id integer @typo } as (SELECT 1 AS id)", "x.mizzle")


@pytest.mark.parametrize(
    "line",
    ["@@policy(p) @for(select) @using", "@@policy(p) @to", "@@index(id) @unique @where"],
)
def test_an_attribute_that_needs_a_value_cannot_be_bare(line: str) -> None:
    # S16: a bare @using made a policy without a condition, as @using() did (S06).
    with pytest.raises(SchemaError, match=r"x\.mizzle:4: @\w+ needs a value"):
        to_snapshot(f"table t {{\n  id int\n  @@rls\n  {line}\n}}", "x.mizzle")


@pytest.mark.parametrize(
    "options", ["increment: 0", "always, by_default", "start: 200, start: 1", "cycle, cycle"]
)
def test_identity_rejects_invalid_or_repeated_options(options: str) -> None:
    with pytest.raises(SchemaError, match=r"x\.mizzle:2: .*identity"):
        to_python(f"table t {{\n id integer @identity({options})\n}}", "x.mizzle")


@pytest.mark.parametrize(
    ("source", "line"),
    [
        ("view v {\n id integer -> missing.id\n} as (SELECT 1 AS id)", 2),
        ("view v { id integer } as (\n  )", 1),
        ("view v { id integer } as (\n  -- TODO\n)", 1),  # only a comment
        ("enum status { , }", 1),
        ('enum status { waiting,\n "waiting", done }', 2),
    ],
)
def test_invalid_views_and_duplicate_enum_labels_report_the_line(source: str, line: int) -> None:
    with pytest.raises(SchemaError, match=rf"x\.mizzle:{line}:"):
        to_python(source, "x.mizzle")


@pytest.mark.parametrize(
    "source",
    [
        "table t { a varchar(N) }",
        "table t { a integer @identity(start: N) }",
        "table t @storage(fillfactor: N) { a integer }",
        "table t {\n a integer\n @@index(a) @with(fillfactor: N)\n}",
    ],
)
def test_long_numeric_options_are_parsed_or_diagnosed(source: str) -> None:
    # S35: accept padding, but don't send an unbounded digit string to int().
    padded = source.replace("N", "0" * 4300 + "50")
    assert to_snapshot(padded)["tables"] == to_snapshot(source.replace("N", "50"))["tables"]
    with pytest.raises(SchemaError, match=r"x\.mizzle:\d+:"):
        to_python(source.replace("N", "9" * 4301), "x.mizzle")


def test_an_integer_cast_is_not_a_cast_to_an_enum_named_integer(tmp_path: Path) -> None:
    # S32: retain the explicit built-in cast so the server can reject the type mismatch.
    source = """enum integer { "123" }
table t { v integer @default('123'::integer) }"""
    assert python_snapshot(tmp_path, source)["tables"] == to_snapshot(source)["tables"]


def test_generated_python_keeps_the_builtin_text_decoder(tmp_path: Path) -> None:
    # S30: PostgreSQL prints the enum as public.text and the built-in as text.
    source = "enum text { yes, no }\ntable t {\n answer text\n note `text`\n}"
    out = tmp_path / "schema_out.py"
    out.write_text(to_python(to_mizzle(to_snapshot(source))))
    [table] = tables_of(out)
    columns = table.__table__.columns
    assert columns["note"].enum is None
    assert columns["answer"].enum is not None
    snapshot = build_snapshot([table], dialect)
    assert snapshot["tables"]["public.t"]["columns"]["answer"]["type"] == "public.text"


@pytest.mark.parametrize(
    "source",
    [
        "table demo { v bit(0) }",
        "table demo @storage(fillfactor: 50, fillfactor: 80) { id int }",
        "table demo {\n id int\n @@index(id) @with(fillfactor: 50, FILLFACTOR: 80)\n}",
        "view v @materialized {\n a int\n b int\n @@index(a) @name(ix) @unique\n"
        " @@index(b) @name(ix)\n} as (SELECT 1 AS a, 2 AS b)",
    ],
)
def test_schema_option_errors(source: str) -> None:
    with pytest.raises(SchemaError):
        to_python(source)


@pytest.mark.parametrize("modifier", ["", "@materialized"])
def test_enum_used_only_by_view(tmp_path: Path, modifier: str) -> None:
    source = (
        f"enum shop.status {{ active, gone }}\nview v {modifier} {{ state shop.status }} "
        "as (SELECT 'active'::shop.status AS state)"
    )
    snap = python_snapshot(tmp_path, source)
    assert snap["enums"] == to_snapshot(source)["enums"]
    assert snap["schemas"] == ["shop"]


@pytest.mark.parametrize("ref", [" -> shop.users.id", "\n @@foreign_key(uid) -> shop.users(id)"])
def test_dotted_table_names(ref: str) -> None:
    source = "table `shop.users` { id int @id }\ntable orders { uid int" + ref + " }"
    with pytest.raises(SchemaError, match="no table"):
        to_snapshot(source)
    both = "table shop.users { id int @id }\n" + source
    for target, schema, name in [
        ("shop.users", "shop", "users"),
        ("`shop.users`", "public", "shop.users"),
    ]:
        snap = to_snapshot(both.replace("-> shop.users", "-> " + target))
        [fk] = snap["tables"]["public.orders"]["foreign_keys"].values()
        assert (fk["ref_schema"], fk["ref_table"]) == (schema, name)
        round_trip(snap)


def test_dotted_enum_names(tmp_path: Path) -> None:
    source = (
        "enum `shop.status` { draft, ready }\nenum shop.status { cold, hot }\n"
        "table items {\n a `shop.status` @default(ready)\n b shop.status[]\n}"
    )
    snap = to_snapshot(source)
    cols = snap["tables"]["public.items"]["columns"]
    assert cols["a"]["type"] == '"shop.status"'
    assert cols["b"]["type"] == "shop.status[]"
    assert python_snapshot(tmp_path, source)["tables"] == snap["tables"]
    round_trip(snap)


@pytest.mark.parametrize(
    ("source", "where", "sql"),
    [
        ("table t {\n  a int @default(\n    0 -- zero\n  )\n}", "default", "0"),
        ("table t {\n  a int\n  @@check(\n    a > 0 -- ) or (\n  )\n}", "check", "a > 0"),
        ("table t {\n  a int @generated(1 -- one\n    + 2)\n}", "generated", "1\n    + 2"),
        ("table t @storage(fillfactor: 70 -- full enough\n) {\n  a int\n}", "options", "70"),
    ],
)
def test_sql_comments_inside_parens_are_left_out(source: str, where: str, sql: str) -> None:
    # F34: a -- comment on the last line commented out the ")" the DDL adds, and a ")"
    # inside the comment closed the ( ).
    snap = to_snapshot(source)
    t = snap["tables"]["public.t"]
    a = t["columns"]["a"]
    found = {
        "default": a["default"],
        "check": next(iter(t["checks"].values()), {"expression": ""})["expression"],
        "generated": a.get("generated", {"expression": ""})["expression"],
        "options": t.get("options", {}).get("fillfactor"),
    }
    assert found[where] == sql
    formatted = format_mizzle(source)
    assert format_mizzle(formatted) == formatted
    assert {**to_snapshot(formatted), "id": ""} == {**snap, "id": ""}


def test_a_comment_only_sql_text_is_empty() -> None:
    with pytest.raises(SchemaError, match=r"x\.mizzle:2: @default\(\) is empty"):
        to_python("table t {\n  a int @default(-- none\n  )\n}", "x.mizzle")


def test_slashes_inside_parens_are_sql() -> None:
    # F35: inside ( ) // was a comment for finding the ")" but still sent to PostgreSQL.
    snap = to_snapshot("table t {\n  a int @default(4 // 2)\n  b int\n}")
    assert snap["tables"]["public.t"]["columns"]["a"]["default"] == "4 // 2"
    assert list(snap["tables"]["public.t"]["columns"]) == ["a", "b"]
    snap = to_snapshot("table t {\n  a int\n  @@check(\n    a > 0 // 2\n  )\n}")
    assert snap["tables"]["public.t"]["checks"]["t_check"]["expression"] == "a > 0 // 2"


@pytest.mark.parametrize(
    "source",
    [
        "table t @storage(\n  fillfactor: 70) {\n  id   int\n  name text\n}\n",
        "table t { id int @default(\n  0) }\n",
    ],
)
def test_format_counts_braces_after_sql_lines(source: str) -> None:
    # F36: a { or } after the ")" on a line kept as written was not counted.
    text = source + "\ntable u {\n  id          int\n  longer_name text\n}\n"
    assert format_mizzle(text) == text


@pytest.mark.parametrize(
    ("source", "line"),
    [
        ("role a\nrole b\n\ntable t {\n  id int\n  @@policy(p) @to(a b) @using(true)\n}", 6),
        ("table t {\n  id int\n  @@index(id) @with(fillfactor: 70,\n    x y)\n}", 4),
        ("table t {\n  id int\n  @@index(id) @with(fillfactor: 70\n    x: 1)\n}", 4),
        ("table t {\n\n  id int @identity(always by_default)\n}", 3),
        ("table t {\n\n  id int @unique(deferrable initially_deferred)\n}", 3),
        # G07: the line of the "(" and the lines strip() took off the front count too.
        ("table t {\n  a int\n  @@index(a) @with(\n    fillfactor: 70\n    x: 1\n  )\n}", 5),
        (
            "table t {\n  a int\n  b int\n  @@index(\n    a,\n    b\n"
            "  ) @with(fillfactor: 70, x y)\n}",
            7,
        ),
        (
            "role r1\nrole r2\ntable t {\n  a int\n  @@policy(p) @using(\n    a > 0\n"
            "  ) @to(r1, r2 r3)\n}",
            7,
        ),
    ],
)
def test_errors_in_option_lists_report_the_file_line(source: str, line: int) -> None:
    # F37: these counted lines from 1 inside the ( ).
    with pytest.raises(SchemaError, match=rf"^x\.mizzle:{line}: "):
        to_python(source, "x.mizzle")


def test_lists_inside_parens_span_lines() -> None:
    # F38
    source = (
        "role r1\nrole r2\ntable t {\n  a int @identity(start: 100,\n    increment: 5)\n"
        "  b int\n  @@id(a,\n       b)\n  @@index(a,\n    b)\n"
        "  @@policy(p) @to(r1,\n    r2) @using(true)\n}"
    )
    t = to_snapshot(source)["tables"]["public.t"]
    assert t["primary_key"] is not None and t["primary_key"]["columns"] == ["a", "b"]
    assert [i["columns"] for i in t["indexes"].values()] == [["a", "b"]]
    assert t.get("policies", {})["p"]["roles"] == ["r1", "r2"]
    identity = t["columns"]["a"].get("identity")
    assert identity is not None and (identity["start"], identity["increment"]) == (100, 5)


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (
            "role r\n\ntable order_items {\n  a int\n  b int @generated(a * 2) @default(1)\n}",
            "x.mizzle:5: order_items.b is a generated column",
        ),
        ("table order_items {\n  a int\n  b text @identity\n}", "x.mizzle:3: order_items.b"),
        (
            'table t {\n  a int\n  @@check(a > 0)\n  @@check(a < 9) @name("t_check")\n}',
            "x.mizzle:4: t: two checks",
        ),
        (
            "table t {\n  a int\n  @@index(a) @ops(default, text_pattern_ops)\n}",
            "x.mizzle:3: index 't_a_idx'",
        ),
        # G08: the table in its schema, and the object a name or role message is about.
        (
            "table t {\n  a int\n}\n\ntable shop.t {\n  a int\n  @@check(a > 0)\n"
            '  @@check(a < 9) @name("t_check")\n}',
            "x.mizzle:8: shop.t: two checks",
        ),
        (f"table name {{\n  id int\n}}\n\ntable t {{\n  {LONG} int\n}}", "x.mizzle:6: name 'a"),
        (f'table t {{\n  id int\n\n  @@index(id) @name("{LONG}")\n}}', "x.mizzle:4: name 'a"),
        (f"\n\ntable {LONG} {{\n  id int\n}}", "x.mizzle:3: name 'a"),
        ("table role {\n  id int\n}\nrole a @login\nrole a\n", "x.mizzle:5: role 'a'"),
    ],
)
def test_builder_errors_report_the_file_line(source: str, message: str) -> None:
    # F39: these had no file:line and named the Python class.
    with pytest.raises(SchemaError) as exc:
        to_python(source, "x.mizzle")
    assert str(exc.value).startswith(message)


def test_end_of_file_and_byte_order_mark() -> None:
    # F40
    with pytest.raises(SchemaError, match=r"expected '\{', found end of file"):
        to_snapshot("table t")
    text = "\ufefftable t {\n  id int\n}\n"
    assert to_snapshot(text)["tables"] == to_snapshot(text[1:])["tables"]
    assert format_mizzle(text) == text[1:]


@pytest.mark.parametrize(
    ("source", "where", "sql"),
    [
        ("table t {\n  a text @default($$x -- y$$)\n}", "default", "$$x -- y$$"),
        ("table t {\n  a text\n  @@check(a <> $$x -- y$$\n  )\n}", "check", "a <> $$x -- y$$"),
        ("table t {\n  a int\n  @@check(/* a -- b */ a > 0)\n}", "check", "/* a -- b */ a > 0"),
        (
            "table t {\n  a int\n  @@check(/* a /* ) */ -- */ a > 0)\n}",
            "check",
            "/* a /* ) */ -- */ a > 0",
        ),
        ("table t {\n  a text @default(E'it\\'s -- x')\n}", "default", "E'it\\'s -- x'"),
        (
            "table t {\n  a text\n  @@check(a <> $q$x\n    -- ) {\n  $q$)\n  b int\n}",
            "check",
            "a <> $q$x\n    -- ) {\n  $q$",
        ),
        (
            "table t {\n  a text\n  @@check(a > '' /* (\n  -- } */)\n  b int\n}",
            "check",
            "a > '' /* (\n  -- } */",
        ),
    ],
)
def test_dollar_quotes_block_comments_and_e_strings_inside_parens(
    source: str, where: str, sql: str
) -> None:
    # G05: -- inside them started a comment.
    snap = to_snapshot(source)
    t = snap["tables"]["public.t"]
    found = (
        t["columns"]["a"]["default"] if where == "default" else t["checks"]["t_check"]["expression"]
    )
    assert found == sql
    formatted = format_mizzle(source)
    assert format_mizzle(formatted) == formatted
    assert {**to_snapshot(formatted), "id": ""} == {**snap, "id": ""}


@pytest.mark.parametrize("sql", ["$q$x\n    -- ) {\n  $q$", "/* (\n  -- } */ true"])
def test_format_reads_past_sql_that_spans_lines(sql: str) -> None:
    # G05: a ( or -- inside a $$ string or /* */ comment kept the ( ) open or closed.
    source = f"table t {{\n  a text\n  @@check({sql})\n  b    int\n}}\n"
    assert format_mizzle(source) == source.replace("b    int", "b int")


def test_a_value_may_follow_its_key_on_the_next_line() -> None:
    # G06
    t = to_snapshot("table t @storage(fillfactor:\n  70) {\n  a int @identity(start:\n    5)\n}")[
        "tables"
    ]["public.t"]
    assert t.get("options") == {"fillfactor": "70"}
    identity = t["columns"]["a"].get("identity")
    assert identity is not None and identity["start"] == 5


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("table", "x.mizzle:1: expected a table name, found end of file"),
        ("table\nt {}", "x.mizzle:1: expected a table name, found end of line"),
        ("table t {\n  a varchar(", "x.mizzle:2: expected a whole number, found end of file"),
    ],
)
def test_a_missing_name_or_number_says_what_came_instead(source: str, message: str) -> None:
    # G09: these said found ''.
    with pytest.raises(SchemaError) as exc:
        to_python(source, "x.mizzle")
    assert str(exc.value) == message


def test_a_default_of_two_quoted_names_is_sql() -> None:
    # G10: "a" || "b" was read as the text a" || "b.
    cols = to_snapshot('table t {\n  a text @default("a" || "b")\n  b text @default("x")\n}')[
        "tables"
    ]["public.t"]["columns"]
    assert cols["a"]["default"] == '"a" || "b"'
    assert cols["b"]["default"] == "'x'"


def test_non_ascii_names_inside_parens() -> None:
    # G11: PostgreSQL takes them unquoted.
    t = to_snapshot("table t {\n  `prix_é` int\n  @@check(prix_é > 0)\n}")["tables"]["public.t"]
    assert t["checks"]["t_check"]["expression"] == "prix_é > 0"


@pytest.mark.parametrize(
    ("source", "message"),
    [
        # H25: both tables became class Users (or MyT), so the first one got the error.
        (
            "table auth.users {\n  id uuid @id\n}\n\ntable users {\n  id text @id @identity\n}",
            "x.mizzle:6: users.id: identity needs",
        ),
        (
            "table my_t {\n  a int\n}\ntable `my t` {\n  a text @identity\n}",
            "x.mizzle:5: `my t`.a: identity needs",
        ),
        # H26: newlines inside a $$ string or /* */ comment were not counted.
        ("table t {\n  a text @default($$x\ny$$)\n  b int\n  c int @wat\n}", "x.mizzle:5: "),
        ("table t {\n  a text @default(/* x\ny */ 'a')\n  c int -> nope.id\n}", "x.mizzle:4: "),
        # H27: no line, or the wrong one.
        (
            "table t {\n  a int\n}\n\nview v {\n  a int\n  @@index(a)\n} as (SELECT 1 AS a)",
            "x.mizzle:7: only a materialized view takes @@index",
        ),
        (
            'table my {\n  a int\n}\ntable `my t` {\n  a int\n  @@check(a > 0) @name("c")\n'
            '  @@check(a < 9) @name("c")\n}',
            "x.mizzle:7: `my t`: two checks",
        ),
        (
            'table `x.y` {\n  a int\n  @@check(a > 0) @name("c")\n  @@check(a < 9) @name("c")\n}',
            "x.mizzle:4: `x.y`: two checks",
        ),
        (f"table t {{\n  id int\n\n  @@policy(p) @to({LONG})\n}}", f"x.mizzle:4: name '{LONG}'"),
        # H28: a missing comma made one value of two options.
        (
            "table t @storage(fillfactor: 70 autovacuum_enabled: false) {\n  a int\n}",
            "x.mizzle:1: missing ',' before 'autovacuum_enabled'",
        ),
        (
            "table t {\n  a int @identity(\n    start: 5 increment: 2)\n}",
            "x.mizzle:3: missing ',' before 'increment'",
        ),
        # H30: "\d" read as d.
        ('table t {\n  a int @comment("a\\db")\n}', "x.mizzle:2: unknown escape '\\d'"),
        # H31: the second @@rls replaced the first.
        ("table t {\n  a int\n  @@rls\n  @@rls(force)\n}", "x.mizzle:4: @@rls is given twice"),
    ],
)
def test_review_three_errors_report_the_file_line(source: str, message: str) -> None:
    with pytest.raises(SchemaError) as exc:
        to_python(source, "x.mizzle")
    assert str(exc.value).startswith(message)


def test_a_comment_with_a_newline_or_backslash_round_trips() -> None:
    # H30: "a\nb" read as anb, and pull could not write a comment over two lines.
    source = 'table t @comment("x\\ny") {\n  a integer @comment("a\\nb\\t\\\\c\\"")\n}\n'
    snap = to_snapshot(source)
    assert snap["tables"]["public.t"].get("comment") == "x\ny"
    assert snap["tables"]["public.t"]["columns"]["a"].get("comment") == 'a\nb\t\\c"'
    assert to_mizzle(snap) == source
    assert {**to_snapshot(to_mizzle(snap)), "id": ""} == {**snap, "id": ""}


def test_format_writes_one_line_ending() -> None:
    # H29
    source = "table t {\r\n  a int\r\n  @@check(a > 0\r\n    AND a < 9)\r\n  b   text // x\r\n}\r\n"
    assert format_mizzle(source) == source.replace("\r\n", "\n").replace("b   text", "b text")


@pytest.mark.parametrize("decl,target", [("users", "main.users"), ("main.users", "users")])
def test_sqlite_main_is_the_default_reference_schema(decl: str, target: str) -> None:
    source = f"""table {decl} {{ id int @id }}
table posts {{
  author int -> {target}.id
  editor int
  @@foreign_key(editor) -> {target}(id)
}}
"""
    keys = to_snapshot(source, dialect="sqlite")["tables"]["main.posts"]["foreign_keys"]
    assert len(keys) == 2
    assert all(k["ref_schema"] == "main" and k["ref_table"] == "users" for k in keys.values())


def test_sqlite_public_is_not_an_alias_for_main() -> None:
    source = "table users { id int @id }\ntable posts { author int -> public.users.id }"
    with pytest.raises(SchemaError, match="no table"):
        to_snapshot(source, dialect="sqlite")


def test_sqlite_json_type_cannot_be_shadowed_by_object_column(tmp_path: Path) -> None:
    from mizzle.sqlite import SQLiteDialect

    text = "table docs {\n  object text\n  data json\n}"
    out = tmp_path / "sqlite_schema.py"
    out.write_text(to_python(text, dialect="sqlite"))
    tables = tables_of(out)
    assert "object" not in tables[0].__table__.columns
    assert (
        build_snapshot(tables, SQLiteDialect())["tables"]
        == to_snapshot(text, dialect="sqlite")["tables"]
    )


@pytest.mark.parametrize("number", [2**63, -(2**63) - 1])
def test_sqlite_integer_default_does_not_round_to_real(number: int) -> None:
    with pytest.raises(SchemaError, match="64"):
        to_snapshot(f"table numbers {{ n int @default({number}) }}", dialect="sqlite")


@pytest.mark.parametrize("number", [2**63 - 1, -(2**63)])
def test_sqlite_integer_default_at_boundary(number: int) -> None:
    snap = to_snapshot(f"table numbers {{ n int @default({number}) }}", dialect="sqlite")
    assert snap["tables"]["main.numbers"]["columns"]["n"]["default"] == str(number)


@pytest.mark.parametrize(
    "sql_type",
    [
        "timestamp(7)",
        "timestamptz(8)",
        "timetz(7)",
        "time(12)",
        "numeric(0)",
        "numeric(1001)",
        "decimal(7,1001)",
        "numeric(7,-1001)",
        "varchar(0)",
        "char(10485761)",
        "varbit(0)",
        "bit(83886081)",
        "vector(0)",
        "halfvec(0)",
        "sparsevec(0)",
    ],
)
def test_invalid_column_sizes_name_the_line(sql_type: str) -> None:
    with pytest.raises(SchemaError, match=r"sizes\.mizzle:2: .*must be"):
        to_python(f"table prices {{\n  n {sql_type}\n}}", "sizes.mizzle")


def test_negative_numeric_scale_round_trips_as_decimal(tmp_path: Path) -> None:
    from decimal import Decimal

    source = "table prices {\n  amount decimal(7, -2)\n  history numeric(9,-3)[]\n}"
    snapshot = to_snapshot(source)
    formatted = to_mizzle(snapshot)
    assert "numeric(7,-2)" in formatted
    assert to_snapshot(formatted)["tables"] == snapshot["tables"]
    out = tmp_path / "prices.py"
    out.write_text(to_python(formatted))
    [table] = tables_of(out)
    assert build_snapshot([table], dialect)["tables"] == snapshot["tables"]
    for column in table.__table__.columns.values():
        assert Decimal in (column.base_column().accepts or ())


def test_custom_negative_modifier_keeps_its_quoting() -> None:
    round_trip(to_snapshot("table t { a `amount(4,-1)` }"))


def test_view_columns_are_not_null_unless_marked(tmp_path: Path) -> None:
    # L1: NOT NULL (the default) was lost, so `?` changed nothing.
    source = (
        "table t {\n  id   integer @id\n  name text?\n}\n\n"
        "view v {\n  id   integer\n  name text?\n} as (\n  SELECT id, name FROM t\n)\n"
    )
    snap = to_snapshot(source)
    columns = snap.get("views", {})["public.v"]["columns"]
    assert (columns["id"]["not_null"], columns["name"]["not_null"]) == (True, False)
    python = to_python(source)
    assert "id = integer().not_null()" in python and "name = text()\n" in python
    assert to_mizzle(snap) == source
    out = tmp_path / "views.py"
    out.write_text(python)
    assert build_snapshot(tables_of(out), dialect).get("views") == snap.get("views")


def test_view_nullability_changes_no_migration() -> None:
    # A journal written before L1 recorded every view column as nullable.
    from mizzle.kit.diff import diff, no_renames

    source = "table t {\n  id integer @id\n}\nview v {\n  id integer\n} as (SELECT id FROM t)\n"
    new = to_snapshot(source)
    old = to_snapshot(source.replace("id integer\n} as", "id integer?\n} as"))
    assert not dialect.render(diff(old, new, no_renames))


@pytest.mark.parametrize(
    "keys, ops, expected",
    [
        ("a DESC", "text_pattern_ops", "a text_pattern_ops DESC"),
        ("lower(a), b", "text_pattern_ops", "lower(a) text_pattern_ops, b text_pattern_ops"),
        ("lower(a), b", "text_pattern_ops, default", "lower(a) text_pattern_ops, b"),
        (
            "a DESC NULLS LAST, coalesce(a, ','), b",
            "default, text_pattern_ops, varchar_pattern_ops",
            "a DESC NULLS LAST, coalesce(a, ',') text_pattern_ops, b varchar_pattern_ops",
        ),
        ("(a || 'x')", "text_pattern_ops", "(a || 'x') text_pattern_ops"),
    ],
)
def test_ops_go_on_each_expression_key(keys: str, ops: str, expected: str) -> None:
    # L2: @ops went after the whole key list, after DESC, or on the last key only.
    source = f'table t {{\n  a text\n  b text\n  @@index({keys}) @ops({ops}) @name("x")\n}}'
    assert to_snapshot(source)["tables"]["public.t"]["indexes"]["x"].get("expression") == expected


def test_ops_count_must_match_expression_keys() -> None:
    source = 'table t {\n  a text\n  @@index(lower(a), a) @ops(a_ops, b_ops, c_ops) @name("x")\n}'
    with pytest.raises(SchemaError, match=r"x\.mizzle:3: index 'x': 2 keys but 3 opclasses"):
        to_snapshot(source, "x.mizzle")


def test_pulled_sqlite_schema_has_no_main_prefix() -> None:
    # L3: pull wrote `table main.u` and `-> main.u.id`, which read back as a schema "main".
    source = (
        "table u {\n  id integer @id\n}\n\n"
        "table t {\n  id integer @id\n  u  integer -> u.id\n"
        "  v  integer\n  w  integer\n  @@foreign_key(v, w) -> t(id, u)\n}\n"
    )
    snap = to_snapshot(source, dialect="sqlite")
    text = to_mizzle(snap)
    assert "main." not in text
    assert to_snapshot(text, dialect="sqlite")["tables"] == snap["tables"]


@pytest.mark.parametrize("default", ['"nope"', "'nope'"])
def test_quoted_enum_default_must_be_a_label(default: str) -> None:
    # L4: "nope" skipped the label check.
    source = f'enum status {{ open, "on hold" }}\ntable t {{\n  s status @default({default})\n}}'
    with pytest.raises(SchemaError, match=r"x\.mizzle:3: 'nope' is not a value of enum 'status'"):
        to_snapshot(source, "x.mizzle")


@pytest.mark.parametrize("default", ['"on hold"', "'on hold'", "open"])
def test_quoted_enum_default_is_the_member(default: str) -> None:
    source = f'enum status {{ open, "on hold" }}\ntable t {{\n  s status @default({default})\n}}'
    value = default.strip("\"'")
    assert to_snapshot(source)["tables"]["public.t"]["columns"]["s"]["default"] == f"'{value}'"


@pytest.mark.parametrize(
    "storage, dialect_name, message",
    [
        ("strict: true", "postgresql", "x.mizzle:1: @storage(strict): not a PostgreSQL"),
        ("without_rowid: true", "postgresql", "x.mizzle:1: @storage(without_rowid): not a"),
        ("fillfactor: 70", "sqlite", "x.mizzle:1: @storage(fillfactor): not a SQLite"),
    ],
)
def test_storage_options_belong_to_their_dialect(
    storage: str, dialect_name: str, message: str
) -> None:
    # L5: @storage(strict: true) made WITH (strict=true) for PostgreSQL.
    source = f"table t @storage({storage}) {{\n  id integer @id\n}}"
    with pytest.raises(SchemaError) as exc:
        to_snapshot(source, "x.mizzle", dialect=dialect_name)
    assert str(exc.value).startswith(message)


@pytest.mark.parametrize(
    "source, message",
    [
        ("table t {\n  id int @id\n}\nenum e { a }", "x.mizzle:4: enum 'e': SQLite has no enums"),
        ("table t {\n  id int @id\n}\nrole app", "x.mizzle:4: role 'app': SQLite has no roles"),
        ("table t {\n  id int @id\n  @@rls\n}", "x.mizzle:3: @@rls: SQLite has no row-level"),
        ("table t {\n  id int @id\n  @@policy(p)\n}", "x.mizzle:3: @@policy: SQLite has no"),
        ("table t {\n  id int @id\n  a text[]\n}", "x.mizzle:3: column 'a': SQLite has no array"),
        ("table s.t {\n  id int @id\n}", "x.mizzle:1: SQLite has no schema 's', only main"),
        ("table t {\n  id int @id\n}\nview v {\n  id int\n} as (SELECT 1)", "x.mizzle:4: SQLite"),
        ("table t @unlogged {\n  id int @id\n}", "x.mizzle:1: @unlogged is PostgreSQL only"),
        ("table t {\n  id int @identity\n}", "x.mizzle:2: @identity is PostgreSQL only"),
        ("table t {\n  a int @unique(deferrable)\n}", "x.mizzle:2: @deferrable is PostgreSQL"),
        ("table t {\n  a int\n  @@index(a) @using(gin)\n}", "x.mizzle:3: @using is PostgreSQL"),
        ("table t {\n  a int\n  @@check(a > 0) @not_valid\n}", "x.mizzle:3: @not_valid is"),
    ],
)
def test_sqlite_refuses_postgresql_features_at_their_line(source: str, message: str) -> None:
    # L6: no line, or a misleading message ("supports only the main database" for an enum).
    with pytest.raises(SchemaError) as exc:
        to_snapshot(source, "x.mizzle", dialect="sqlite")
    assert str(exc.value).startswith(message)


def test_sqlite_takes_a_btree_index_by_name() -> None:
    source = "table t {\n  a int\n  @@index(a) @using(btree)\n}"
    assert to_snapshot(source, dialect="sqlite")["tables"]["main.t"]["indexes"]


@pytest.mark.parametrize(
    "source, message",
    [
        (
            "table t @storage(strict: true) {\n  id int @id\n  flag bool\n}",
            "x.mizzle:3: table 't' column 'flag': SQLite STRICT tables require native storage",
        ),
        (
            "table t @storage(without_rowid: true) {\n  id int\n}",
            "x.mizzle:1: table 't': SQLite WITHOUT ROWID requires a primary key",
        ),
        (
            "table t {\n  id serial\n  b int @id\n}",
            "x.mizzle:2: table 't' column 'id': SQLite serial() requires a single-column",
        ),
        (
            "table t @storage(without_rowid: true) {\n  id serial @id\n}",
            "x.mizzle:2: table 't' column 'id': SQLite WITHOUT ROWID cannot use AUTOINCREMENT",
        ),
        ("table t @storage(strict: false) {\n  id int @id\n}", "x.mizzle:1: table 't': SQLite"),
    ],
)
def test_sqlite_table_errors_name_their_line(source: str, message: str) -> None:
    # L2: SQLite's CREATE TABLE checks had no file, line, table or column.
    with pytest.raises(SchemaError) as exc:
        to_snapshot(source, "x.mizzle", dialect="sqlite")
    assert str(exc.value).startswith(message)


def test_sqlite_takes_btree_in_any_case() -> None:
    # L4: @using(BTREE) was refused as PostgreSQL only.
    source = "table t {\n  a int\n  @@index(a) @using( BTREE )\n}"
    assert to_snapshot(source, dialect="sqlite")["tables"]["main.t"]["indexes"]


@pytest.mark.parametrize(
    "keys, expected",
    [
        ("lower(a) DESC /* why */", "lower(a) text_pattern_ops DESC /* why */"),
        ("lower(a) /* x */ DESC", "lower(a) /* x */ text_pattern_ops DESC"),
        ("lower(a) DESC -- why\n", "lower(a) text_pattern_ops DESC"),
        ("coalesce(a, '/* -- */')", "coalesce(a, '/* -- */') text_pattern_ops"),
    ],
)
def test_ops_go_before_a_trailing_comment(keys: str, expected: str) -> None:
    # L5: the operator class went after a trailing /* */ comment.
    source = f'table t {{\n  a text\n  @@index({keys}) @ops(text_pattern_ops) @name("x")\n}}'
    assert to_snapshot(source)["tables"]["public.t"]["indexes"]["x"].get("expression") == expected


@pytest.mark.parametrize("default", ["NULL", "null"])
def test_enum_default_null_is_sql(default: str) -> None:
    # L6: @default(NULL) on an enum column was checked as a label.
    source = f"enum mood {{ happy, sad }}\ntable t {{\n  m mood? @default({default})\n}}"
    assert to_snapshot(source)["tables"]["public.t"]["columns"]["m"]["default"] == default


CASED = """enum orderState { newOrder, done }

table Users {
  id serial @id
  createdAt text @unique
  created_at text
  state orderState @default(newOrder)
}

table orderItems {
  itemId integer @id
  userId integer -> Users.id @on_delete(cascade)
  plainName text
  @@index(userId, plainName)
  @@unique(itemId, userId)
  @@foreign_key(userId, plainName) -> pair(leftId, rightName) @name("pairFk")
  @@check("plainName" <> '')
}

table pair {
  leftId integer
  rightName text
  @@id(leftId, rightName)
}

view userNames @materialized {
  fullName text
  @@index(fullName)
} as (SELECT "createdAt" AS "fullName" FROM "Users")
"""


def test_casing_keeps_the_written_names(tmp_path: Path) -> None:
    # L1: under casing = "snake_case" the column createdAt became created_at.
    out = tmp_path / "cased.py"
    out.write_text(to_python(CASED, casing="snake_case"))
    assert "createdAt = text(name='createdAt')" in out.read_text()
    expected = to_snapshot(CASED)
    assert strip_ids(build_snapshot(tables_of(out), dialect, "snake_case")) == strip_ids(expected)
    # A name that casing gives anyway stays short, and no casing changes nothing.
    assert "    created_at = text().not_null()" in out.read_text()
    assert "createdAt = text()" in to_python(CASED)


def strip_ids(snapshot: Snapshot) -> dict[str, object]:
    return {k: v for k, v in snapshot.items() if k not in ("id", "prev_id")}


@pytest.mark.parametrize(
    "default",
    ["now()", "(now())", "now() /* today */", "/* a */ (( NOW /* b */ (\n) ))", "now() -- x\n"],
)
@pytest.mark.parametrize("kind", ["date", "timestamp"])
def test_sqlite_translates_a_default_that_is_only_now(default: str, kind: str) -> None:
    # L3: only the exact text now() was translated; the rest failed on INSERT.
    source = f"table t {{\n  id serial @id\n  a {kind} @default({default})\n}}"
    snap = to_snapshot(source, dialect="sqlite")
    expected = "CURRENT_DATE" if kind == "date" else "CURRENT_TIMESTAMP"
    assert snap["tables"]["main.t"]["columns"]["a"]["default"] == expected


@pytest.mark.parametrize(
    "line",
    [
        "a date @default(now()::date)",
        "a date @default(coalesce(now(), 1))",
        "a text @default('x'::text)",
        "a text @generated(b::text)",
        "@@check(b > NOW ())",
        "@@index(b) @where(b > now())",
        "@@index(lower(b::text)) @name(i)",
    ],
)
def test_sqlite_refuses_postgresql_sql_at_its_line(line: str) -> None:
    with pytest.raises(SchemaError, match=r"^x\.mizzle:3: .*SQLite has no (now\(\)|::)"):
        to_snapshot(f"table t {{\n  b text\n  {line}\n}}", "x.mizzle", dialect="sqlite")


@pytest.mark.parametrize(
    "default",
    [
        "'now() ::'",
        '"now()"',
        "my_now()",
        "datetime('now')",
        "1 /* now() :: */",
        "upper('::' || 'now(')",
    ],
)
def test_sqlite_keeps_sql_that_only_looks_like_now(default: str) -> None:
    source = f"table t {{\n  now text\n  a text @default({default})\n  @@check(now > '')\n}}"
    got = to_snapshot(source, dialect="sqlite")["tables"]["main.t"]["columns"]["a"]["default"]
    assert got == default.replace('"', "'")
    to_snapshot("table t {\n  `a::b` int\n  @@check([a::b] > 0)\n}", dialect="sqlite")


@pytest.mark.parametrize(
    "keys, expected",
    [
        ("lower(a)DESC", "lower(a) text_pattern_ops DESC"),
        (
            "lower(a) DESC /* x */ NULLS LAST",
            "lower(a) text_pattern_ops DESC /* x */ NULLS LAST",
        ),
        ("lower(a) nulls/**/first /* y */", "lower(a) text_pattern_ops nulls/**/first /* y */"),
        ('"desc" COLLATE "C"ASC', '"desc" COLLATE "C" text_pattern_ops ASC'),
        ("(a || ' DESC') /* DESC */", "(a || ' DESC') text_pattern_ops /* DESC */"),
    ],
)
def test_ops_go_before_the_direction_however_it_is_written(keys: str, expected: str) -> None:
    # L4: DESC without a space before it, or a comment inside DESC NULLS LAST.
    source = f'table t {{\n  a text\n  @@index({keys}) @ops(text_pattern_ops) @name("x")\n}}'
    assert to_snapshot(source)["tables"]["public.t"]["indexes"]["x"].get("expression") == expected


@pytest.mark.parametrize(
    "source, message",
    [
        ("table n {\n  x int\n  n int @default(9223372036854775808)\n}", "3: table 'n' column 'n'"),
        ("table t {\n  a int\n}\ntable T {\n  a int\n}", "4: table 'T': table 't' has this"),
        ("table t {\n  a int\n  A int\n}", "3: table 't' column 'A': the same name as 'a'"),
        ("table t {\n  a int\n  @@index(a) @name(T)\n}", "3: index 'T': table 't' has this"),
        (
            "table t {\n  a int\n  @@index(a) @name(x)\n  @@index(a) @name(X)\n}",
            "4: index 'X': index 'x' has this name",
        ),
        (
            "table t {\n  a int\n  @@index(a) @name(x)\n}\n"
            "table u {\n  a int\n  @@index(a) @name(x)\n}\n"
            "table v {\n  a int\n  @@index(a) @name(x)\n}",
            "7: index 'x': index 'x' has this name",
        ),
        ("\ntable __mizzle_migrations {\n  a int\n}", "2: table '__mizzle_migrations': mizzle"),
        ("\ntable SQLite_x {\n  a int\n}", "2: table 'SQLite_x': SQLite reserves"),
        ("table t {\n  a int\n  @@index(a) @name(sqlite_i)\n}", "3: index 'sqlite_i': SQLite"),
        ("\ntable t {\n}", "2: table 't' has no columns"),
    ],
)
def test_sqlite_name_and_value_errors_have_their_line(source: str, message: str) -> None:
    # L5: these had no line, the line of another table, or failed only in the migration.
    with pytest.raises(SchemaError) as exc:
        to_snapshot(source, "x.mizzle", dialect="sqlite")
    assert str(exc.value).startswith(f"x.mizzle:{message}")


def test_an_empty_table_and_a_repeated_index_have_their_line() -> None:
    with pytest.raises(SchemaError, match=r"^x\.mizzle:2: table 't' has no columns"):
        to_snapshot("\ntable t {\n}", "x.mizzle")
    source = "table t {\n  a int\n  @@index(a) @name(x)\n  @@index(a) @name(x) @unique\n}"
    with pytest.raises(SchemaError, match=r"^x\.mizzle:4: t: two indexes are both named 'x'"):
        to_snapshot(source, "x.mizzle")
    same = "table t {\n  a int\n  @@index(a)\n  @@index(a)\n}"  # the same one twice is one
    assert len(to_snapshot(same)["tables"]["public.t"]["indexes"]) == 1


def test_sqlite_takes_names_that_only_look_reserved() -> None:
    source = (
        "table sqlitex {\n  sqlite_a int\n  @@check(sqlite_a > 0) @name(sqlite_c)\n"
        "  @@unique(sqlite_a) @name(sqlitex)\n}"
    )
    assert to_snapshot(source, dialect="sqlite")["tables"]


@pytest.mark.parametrize(
    "label, default, expected",
    [
        ("null", "null", "'null'"),
        ("NULL", "NULL", "'NULL'"),
        ("null", "NULL", "NULL"),
        ("sad", "null", "null"),
    ],
)
def test_enum_default_null_is_a_label_when_there_is_one(
    label: str, default: str, expected: str
) -> None:
    # L7: @default(null) became SQL NULL for an enum with a label null.
    source = f"enum mood {{ {label}, happy }}\ntable t {{\n  m mood? @default({default})\n}}"
    assert to_snapshot(source)["tables"]["public.t"]["columns"]["m"]["default"] == expected


@pytest.mark.parametrize(
    "source, expected",
    [
        (  # the blank line goes after a real {, stays after a comment that ends in {
            "table t {\n\n\n  a int // {\n\n  longer text\n}\n",
            "table t {\n  a int // {\n\n  longer text\n}\n",
        ),
        (
            "table t { // the { first }\n\n  a int\n\n} // }\n\n// {\n\ntable u {\n  a int\n}\n",
            "table t { // the { first }\n  a int\n} // }\n\n// {\n\ntable u {\n  a int\n}\n",
        ),
        (  # // } is no closing brace: the blank line before it stays
            "table t {\n  a int\n\n  // }\n  longer text\n}\n",
            "table t {\n  a int\n\n  // }\n  longer text\n}\n",
        ),
        (
            "table t {\n  a int @default(\n  1) // {\n\n  b text\n}\n",
            "table t {\n  a int @default(\n  1) // {\n\n  b text\n}\n",
        ),
        (
            "table t @storage(\n  fillfactor: 70) { // x\n\n  a int\n}\n",
            "table t @storage(\n  fillfactor: 70) { // x\n  a int\n}\n",
        ),
    ],
)
def test_format_ignores_braces_in_comments(source: str, expected: str) -> None:
    # L9: a blank line after a comment ending in { was removed, so a second run
    # lined up more columns.
    assert format_mizzle(source) == expected
    assert format_mizzle(expected) == expected


def test_a_column_named_list_does_not_hide_the_builtin() -> None:
    # config()'s annotation is read in the class body before Python 3.14.
    code = to_python("table t {\n  list text\n  @@index(list)\n}\n")
    assert "list_ = text(" in code and "\n    list = " not in code


def test_text_that_reads_back_only_as_a_quoted_value() -> None:
    source = (
        'table t {\n  a text @default("x\\r\\ny\'z\\\\q\\n") '
        '@comment("a\u00a0b \U0001f468\u200d\U0001f469")\n}\n'
    )
    snapshot = to_snapshot(source)
    written = to_mizzle(snapshot)
    assert "\r" not in written
    assert to_snapshot(written)["tables"] == snapshot["tables"]
    snapshot["tables"]["public.t"]["columns"]["a"]["default"] = "lower('x\ry')"
    with pytest.raises(SchemaError, match="cannot write these yet: public"):
        to_mizzle(snapshot)


def test_carriage_return_in_a_literal_survives_a_migration_file() -> None:
    from mizzle.dialects.postgres.ddl import escape_backslashes, literal

    assert literal("a\r\nb") == "E'a\\r\nb'"
    assert escape_backslashes("CHECK (a <> 'x\r\ny')") == "CHECK (a <> E'x\\r\ny')"


@pytest.mark.parametrize("ops", ["ext.gin_trgm_ops", "ext.a_ops, default", "ext.a_ops, b_ops"])
def test_an_operator_class_can_name_its_schema(ops: str) -> None:
    source = (
        f'table t {{\n  a text\n  b text\n  @@index(a, b) @using(gin) @ops({ops}) @name("x")\n}}'
    )
    snapshot = to_snapshot(source)
    names = [None if o == "default" else o for o in ops.split(", ")]
    index = snapshot["tables"]["public.t"]["indexes"]["x"]
    assert index.get("opclasses") == (names * 2 if len(names) == 1 else names)
    written = to_mizzle(snapshot)
    assert f"@ops({ops})" in written
    assert to_snapshot(written)["tables"] == snapshot["tables"]
    assert format_mizzle(written) == written


@pytest.mark.parametrize("ops", ["ext.", ".a_ops", "a.b.c", "ext a_ops"])
def test_a_broken_operator_class_name_is_refused(ops: str) -> None:
    with pytest.raises(SchemaError):
        to_snapshot(f"table t {{\n  a text\n  @@index(a) @ops({ops})\n}}")


def test_only_operator_classes_take_a_schema() -> None:
    with pytest.raises(SchemaError):
        to_snapshot("table t {\n  a text\n  @@rls\n  @@policy(p) @to(a.b) @using(true)\n}")


@pytest.mark.parametrize(
    ("source", "line"),
    [
        ("enum users { a }\n\ntable users {\n a int\n}\n", 3),
        ("table users {\n users int\n}\ntable b {\n a int\n @@index(a) @name(users)\n}\n", 6),
        ("table a {\n x int @id\n}\ntable b {\n x int\n @@unique(x) @name(a_pkey)\n}\n", 6),
        ("table a_b {\n c int @unique\n}\ntable a {\n b_c int @unique\n}\n", 4),
        (  # the same name for a check, and in another schema, is no clash
            "table a {\n x int\n @@index(x) @name(n)\n}\n"
            "table c {\n x int\n @@index(x) @name(n)\n}\n"
            "table d {\n x int\n @@check(x > 0) @name(n)\n}\n",
            7,
        ),
        ("enum s.st { a }\ntable s.st {\n a int\n}\n\ntable st {\n a int\n}\n", 2),
        (
            "table `terms of use` {\n a int\n @@index(a)\n}\n"
            "table `terms of use_a_idx` {\n a int\n}\n",
            5,
        ),
    ],
)
def test_a_name_used_twice_has_a_line(source: str, line: int) -> None:
    with pytest.raises(SchemaError, match=rf"f\.mizzle:{line}: .* both named"):
        to_snapshot(source, "f.mizzle")


@pytest.mark.parametrize("dialect", ["postgresql", "sqlite"])
def test_a_line_end_in_the_default_of_a_varchar(dialect: str) -> None:
    source = 'table t {\n  id int @id\n  a varchar(20) @default("it\'s\\nb")\n}\n'
    if dialect == "sqlite":
        source = source.replace("varchar(20)", "`VARCHAR(20)`")
    snapshot = to_snapshot(source, dialect=dialect)
    written = to_mizzle(snapshot)
    assert '@default("it\'s\\nb")' in written
    assert to_snapshot(written, dialect=dialect)["tables"] == snapshot["tables"]


def test_format_of_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mizzle.kit.cli import main

    def run(data: bytes, *args: str) -> int:
        monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(data)))
        return main(["format", "-", *args])

    assert run(b"table t {\n a int\n}\n", "--check") == 1
    assert capsys.readouterr().out == "Would format stdin.mizzle\n"
    assert run(b"table t {\n  a int\n}\n", "--check") == 0
    assert run(b"\xff") == 1
    assert "stdin.mizzle: a .mizzle file must be UTF-8" in capsys.readouterr().err


def test_a_default_cast_to_bpchar_keeps_its_meaning() -> None:
    snapshot = to_snapshot('table t {\n  id int @id\n  a text @default("x")\n}\n')
    column = snapshot["tables"]["public.t"]["columns"]["a"]
    column["default"] = "'a\nb   '::bpchar"  # a text column gets no spaces from it
    for kind in ("text", "character varying(9)", "character varying"):
        column["type"] = kind
        with pytest.raises(SchemaError, match="cannot write"):
            to_mizzle(snapshot)
    column["type"] = "character(9)"
    assert '@default("a\\nb   ")' in to_mizzle(snapshot)


def test_format_of_stdin_is_utf8(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mizzle.kit.cli import main

    out = io.BytesIO()
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO("// é 用户\n".encode())))
    monkeypatch.setattr("sys.stdout", io.TextIOWrapper(out, encoding="cp1252"))
    assert main(["format", "-"]) == 0
    assert out.getvalue().decode() == "// é 用户\n"


@pytest.mark.parametrize("option", ["self", "class"])
def test_index_options_named_like_python_words(option: str) -> None:
    source = f"table t {{\n  a int\n  @@index(a) @name(i) @with({option}: 1)\n}}\n"
    names: dict[str, object] = {}
    exec(to_python(source), names)
    assert to_snapshot(source)["tables"]["public.t"]["indexes"]["i"].get("options") == {option: "1"}


@pytest.mark.parametrize(
    ("line", "source"),
    [
        (4, "table t {\n  id integer @id\n}\ntable `a.b`.t {\n  id integer @id\n}\n"),
        (4, "table t {\n  id integer @id\n}\nenum `a.b`.e { a }\n"),
        (3, 'table t {\n  id integer @id\n  a text @default("x\0")\n}\n'),
        (3, "table t {\n  id integer @id\n  @@check(id <> '\0')\n}\n"),
        (
            4,
            'table t {\n  id integer @id\n  @@check(id > 0) @name("c")\n'
            '  @@check(id > 1) @name("c")\n}\n',
        ),
    ],
)
def test_these_errors_name_their_line_too(line: int, source: str) -> None:
    with pytest.raises(SchemaError, match=rf"^s\.mizzle:{line}: "):
        to_snapshot(source, "s.mizzle")


@pytest.mark.parametrize(
    "name",
    [
        "\u0939\u093f\u0928\u094d\u0926\u0940",
        "\u0e0a\u0e37\u0e48\u0e2d",
    ],
)
def test_a_name_with_combining_marks_in_a_check(name: str) -> None:
    source = f"table t {{\n  id     integer @id\n  `{name}` integer\n\n  @@check({name} > 0)\n}}\n"
    [table] = to_snapshot(source)["tables"].values()
    assert [c["expression"] for c in table["checks"].values()] == [f"{name} > 0"]
    assert f"@@check({name} > 0)" in format_mizzle(source)


def test_a_null_default_of_an_enum_with_a_label_null() -> None:
    class Answer(enum.StrEnum):
        NULL = "null"

    for default, text in [(sql("null"), "null"), (Answer.NULL, "'null'")]:

        class T(Table, name="t"):
            id = integer().primary_key()
            a = pg_enum(Answer, type_name="answer").default(default)

        snapshot = build_snapshot([T], PostgresDialect())
        [table] = to_snapshot(to_mizzle(snapshot))["tables"].values()
        assert table["columns"]["a"]["default"] == text
