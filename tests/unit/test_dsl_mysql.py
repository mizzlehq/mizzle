"""The .mizzle language for MySQL."""

import pytest

from mizzle.core.errors import SchemaError
from mizzle.dialects.mysql.text import user_variables
from mizzle.kit.diff import diff
from mizzle.kit.dsl import format_mizzle, to_mizzle, to_python, to_snapshot
from mizzle.kit.lsp import _completion

FILE = r"""
enum mood { happy, "it's \\ ok" }

table users @comment("people") @storage(collate: "utf8mb4_bin") {
  id       serial @id @unsigned
  email    varchar(255) @unique
  name     text? @default("it's \\ me")
  mood     mood @default(happy)
  other    mood? @default("it's \\ ok")
  age      tinyint? @unsigned
  score    decimal(8, 2) @default(0)
  born     date? @default(now())
  seen     timestamp(3) @default(now()) @on_update_now
  zoned    timestamptz? @default(now())
  ok       bool @default(true)
  data     json?
  code     char(3) @collate("ascii_bin")
  kinds    `set('x','y')`?
  y        year?
  twice    int? @generated(age * 2) @virtual
  raw      varbinary(9)?
  @@index(score, email DESC) @name("two")
  @@index(lower(email), (age + 1) DESC) @name("three")
  @@index(age)
  @@unique(email, code)
  @@check(score >= 0)
}

table posts {
  id      bigserial @id
  user_id int @unsigned -> users.id @on_delete(cascade)
}
"""


def types(text: str) -> dict[str, tuple[str, str | None]]:
    table = to_snapshot(text, dialect="mysql")["tables"]["default.users"]
    return {n: (c["type"], c["default"]) for n, c in table["columns"].items()}


def test_types_and_defaults() -> None:
    assert types(FILE) == {
        "id": ("int unsigned auto_increment", None),
        "email": ("varchar(255)", None),
        "name": ("text", r"('it''s \\ me')"),
        "mood": (r"enum('happy','it''s \\ ok')", "'happy'"),
        "other": (r"enum('happy','it''s \\ ok')", r"'it''s \\ ok'"),
        "age": ("tinyint unsigned", None),
        "score": ("decimal(8,2)", "'0.00'"),
        "born": ("date", "(curdate())"),
        "seen": ("datetime(3)", "CURRENT_TIMESTAMP(3)"),
        "zoned": ("timestamp(6)", "CURRENT_TIMESTAMP(6)"),
        "ok": ("tinyint(1)", "'1'"),
        "data": ("json", None),
        "code": ("char(3)", None),
        "kinds": ("set('x','y')", None),
        "y": ("year", None),
        "twice": ("int", None),
        "raw": ("varbinary(9)", None),
    }


def test_index_keys() -> None:
    indexes = to_snapshot(FILE, dialect="mysql")["tables"]["default.users"]["indexes"]
    assert indexes["two"].get("expression") == "`score`, `email` DESC"
    assert indexes["three"].get("expression") == "(lower(email)), (age + 1) DESC"
    assert indexes["users_age_idx"]["columns"] == ["age"]


def test_a_file_reads_back() -> None:
    snapshot = to_snapshot(FILE, dialect="mysql")
    text = to_mizzle(snapshot)
    assert "@unsigned" in text
    assert "@on_update_now" in text
    assert "lower(email), age + 1 DESC" in text
    again = to_snapshot(text, dialect="mysql")
    assert diff(snapshot, again) == diff(again, snapshot) == []
    assert to_mizzle(again) == text
    formatted = format_mizzle(FILE, dialect="mysql")
    assert format_mizzle(formatted, dialect="mysql") == formatted


def test_python_module() -> None:
    code = to_python(FILE, dialect="mysql")
    assert "class Mood(enum.StrEnum)" in code
    assert "serial(unsigned=True)" in code
    assert "from mizzle.mysql import" in code
    compile(code, "schema.py", "exec")


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("a text[]", "no array types"),
        ("a jsonb", "unsupported MySQL type 'jsonb'"),
        ("a varchar", "needs a size"),
        ("a text @unsigned", "takes no @unsigned"),
        ("a text @on_update_now", "@on_update_now goes with"),
        ("a int @identity", "@identity is not for MySQL"),
        ("a int @default('1'::int)", "no :: casts"),
        ("a int @unique(deferrable)", "@deferrable is not for MySQL"),
        ("a int -> t.id @on_delete(set_default)", "no set_default"),
        ("a int\n  A int", "MySQL ignores case"),
        ("a text @unique", "text"),
        ("@@index(id) @where(id > 1)", "@where is not for MySQL"),
        ("@@index(id) @using(gin)", "@using is not for MySQL"),
        ("@@rls", "no row-level security"),
    ],
)
def test_errors_have_their_line(line: str, message: str) -> None:
    text = "table t {\n  id int @id\n  " + line + "\n}\n"
    with pytest.raises(SchemaError, match=r"^schema\.mizzle:\d: ") as exc:
        to_snapshot(text, dialect="mysql")
    assert message in str(exc.value)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("view v {\n id int\n} as (select 1)", "views"),
        ("role admin", "roles"),
        ("enum a.b { x }\ntable t { id int @id }", "no schema"),
        ("table t @unlogged { id int @id }", "@unlogged is not for MySQL"),
        ("table t @storage(strict: true) { id int @id }", "not a MySQL storage option"),
    ],
)
def test_refused_blocks(text: str, message: str) -> None:
    with pytest.raises(SchemaError, match=message):
        to_snapshot(text, dialect="mysql")


@pytest.mark.parametrize("dialect", ["postgresql", "sqlite"])
def test_mysql_rules_stay_in_mysql(dialect: str) -> None:
    for rule in ("@unsigned", "@on_update_now"):
        with pytest.raises(SchemaError, match="for MySQL only"):
            to_snapshot(f"table t {{\n id integer @id {rule}\n}}", dialect=dialect)
    with pytest.raises(SchemaError, match="storage option"):
        to_snapshot('table t @storage(collate: "x") {\n id integer @id\n}', dialect=dialect)


def test_uuid_stays_a_uuid() -> None:
    code = to_python("table t {\n id uuid @id\n other char(36)\n}", dialect="mysql")
    assert "id = uuid().primary_key()" in code
    assert "other = char(36)" in code


def test_user_variables() -> None:
    text = (
        "SET @a = @@x, @`b c` = '@no'; GRANT x TO me@host, 'me'@'host'; /* @no */ SELECT 1 INTO @A"
    )
    assert list(user_variables(text)) == ["a", "b c", "a"]


def test_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mizzle.kit.lsp._dialect", lambda: "mysql")

    def labels(text: str) -> set[object]:
        lines = text.split("\n")
        return {i["label"] for i in _completion(text, len(lines) - 1, len(lines[-1]))}

    assert labels("") == {"table", "enum"}
    offered = labels("table t {\n  id ")
    assert {"mediumtext", "year", "varchar", "timestamptz"} <= offered
    assert not {"jsonb", "create_all", "custom"} & offered
    assert {"unsigned", "on_update_now"} <= labels("table t {\n  id int @")
    assert "identity" not in labels("table t {\n  id int @")
    assert "policy" not in labels("table t {\n  @@")
    monkeypatch.setattr("mizzle.kit.lsp._dialect", lambda: "postgresql")
    assert "unsigned" not in labels("table t {\n  id int @")
