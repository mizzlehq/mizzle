import copy
import hashlib
import json
import re
from pathlib import Path
from typing import override

import pytest

from mizzle import Constraint, Table, index, policy, rls, role, sql
from mizzle.core.errors import MigrationError, SchemaError
from mizzle.core.snapshot import ForeignKeySnap, IndexSnap, Snapshot, empty_snapshot
from mizzle.core.steps import (
    AddEnumValue,
    AlterColumnType,
    CreateIndex,
    CreateTable,
    DropEnum,
    DropTable,
    RenameConstraint,
    RenameEnumValue,
    ReplaceEnum,
    Statement,
)
from mizzle.dialects.postgres import PostgresDialect
from mizzle.dialects.postgres.ddl import (
    escape_backslashes,
    normalize_default,
    normalize_type,
    same_type,
)
from mizzle.kit.codegen import render_schema_module
from mizzle.kit.config import load_config
from mizzle.kit.diff import StrictRenames, diff
from mizzle.kit.journal import BREAKPOINT, Migration, MigrationsDir, format_sql, parse_sql
from mizzle.kit.migrate import pending_migrations
from mizzle.kit.snapshot import build_snapshot
from mizzle.kit.sqltext import split_statements, transaction_control
from mizzle.pg import serial
from tests.models import Posts, Users

dialect = PostgresDialect()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("'user'::role", "'user'"),
        ("'-1'::integer", "-1"),
        ("now()", "now()"),
        ("'x'::character varying", "'x'"),
        ("'{}'::jsonb", "'{}'"),
        ("('2'::numeric)", "2"),
        ('\'happy\'::"App"."Mood"', "'happy'"),  # K4-4
        ("'happy'::app.\"Mood\"", "'happy'"),
        ("'happy'::\"App\".mood", "'happy'"),
        ("ARRAY[]::text[]", "ARRAY[]::text[]"),  # an empty ARRAY[] has no type without it
        ("ARRAY[]::character varying[]", "ARRAY[]::character varying[]"),
        ("ARRAY['a'::text]", "ARRAY['a'::text]"),
        ("'00123'::text", "'00123'"),  # S01: a bare 00123 is the number 123
        ("'1e3'::text", "'1e3'"),
        ("'-0'::text", "'-0'"),
        ("'1.50'::text", "1.50"),
        ("5 / 2::numeric", "5 / 2::numeric"),  # S02: the cast is on 2, not the whole value
        ("(5 / (2)::numeric)", "(5 / (2)::numeric)"),
        ("'a'::text || 'b'::text", "'a'::text || 'b'::text"),
        ("'x'::text::character varying", "'x'::text::character varying"),  # S18
        ("now()::date", "now()::date"),  # S15: only a literal's cast can go
        ("'abc'::character varying(1)", "'abc'::character varying(1)"),  # it truncates
        ("1.9::integer", "1.9::integer"),
        ("('1 day'::interval)", "'1 day'"),
        (None, None),
    ],
)
def test_normalize_default(raw: str | None, expected: str | None) -> None:
    assert normalize_default(raw) == expected


@pytest.mark.parametrize(
    ("raw", "column_type", "expected"),
    [
        ("'x'::text", "text", "'x'"),
        ("'x'::character varying", "character varying(5)", "'x'"),
        ("'ab'::bpchar", "character(2)", "'ab'"),
        ("'user'::role", "role", "'user'"),
        ("'{}'::text[]", "text[]", "'{}'"),
        ("'-1'::integer", "integer", "-1"),
        ("'1 day'::interval", "interval", "'1 day'"),
        # S17: a cast to another type converts: '00123'::int is 123 in a text column.
        ("'00123'::integer", "text", "'00123'::integer"),
        ("'1.9'::numeric::integer", "numeric", "'1.9'::numeric::integer"),
        ("'x'::text::character varying", "character varying(9)", "'x'::text::character varying"),
        ("'42'::text::integer", "integer", "'42'::text::integer"),  # S18: '42'::text is text
        ("'abc'::char", "character(5)", "'abc'::char"),  # S19: char is char(1)
        ("'0101'::bit", "bit varying", "'0101'::bit"),  # and bit is bit(1)
        ("'0101'::\"bit\"", "bit(4)", "'0101'"),  # as PostgreSQL prints it: no width
        ("'123'::jsonb", "jsonb", "'123'"),  # S20: and stays quoted on the second pass
        ("'123'", "jsonb", "'123'"),
        ("'101'", "bit(3)", "'101'"),
        ("'123'", "text", "123"),
        ("'1.9'", "integer", "'1.9'"),  # S24: no integer, and without quotes it rounds
        ("'32768'::smallint", "integer", "'32768'::smallint"),  # too big for smallint
        ("'1.5'::numeric", "integer", "'1.5'::numeric"),  # rounds to 2; '1.5' is an error
        ("'7'::smallint", "integer", "7"),
        ("'-1'::integer", "smallint", "-1"),  # how PostgreSQL prints -1 in a smallint column
        ("'0101'::varbit", "bit(4)", "'0101'"),
        ("'ab '::bpchar", "text", "'ab '::bpchar"),  # bpchar drops the trailing space
        ("'0.1'::real", "numeric", "'0.1'::real"),  # real is not exactly 0.1
        ("'1.9'::integer", "numeric", "'1.9'::integer"),  # not a whole number
    ],
)
def test_normalize_default_keeps_a_cast_to_another_type(
    raw: str, column_type: str, expected: str
) -> None:
    assert normalize_default(raw, column_type) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            r"""DEFAULT 'x\y' CHECK (("c\" <> '\'::text))""",
            r"""DEFAULT E'x\\y' CHECK (("c\" <> E'\\'::text))""",
        ),
        (r"x = E'a\\b' AND y = 'q' AND z = U&'\0041'", None),  # escapes, or no backslash
        (r"DO $x$ BEGIN PERFORM 'a\b'; END $x$", None),  # a body runs later
        (r"-- 'a\b'", None),
        (r"name'a\b' $1", r"name E'a\\b' $1"),
        # K9-2: N E'..' is no string, nor is a continued part with an E: both kept.
        (r"DEFAULT N'C:\dir'", None),
        ("'a'\n'\\b' || 'c\\d'", "'a'\n'\\b' || E'c\\\\d'"),
    ],
)
def test_ddl_strings_read_the_same_with_standard_conforming_strings_off(
    raw: str, expected: str | None
) -> None:
    # K8-3: a pulled default or check printed as 'x\y' lost the backslash there, or failed.
    assert escape_backslashes(raw) == (raw if expected is None else expected)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("varchar(255)", "character varying(255)"),
        ("numeric(10, 2)", "numeric(10,2)"),
        ("numeric(10)[]", "numeric(10,0)[]"),
        ("timestamptz", "timestamp with time zone"),
        ("text[]", "text[]"),
        ("varchar(5)[]", "character varying(5)[]"),
        ("integer[][]", "integer[]"),  # Q5-8: one array type, whatever the dimensions
        ("char(4)", "character(4)"),
        ("char(1)", "character(1)"),
        ("char", "character"),
        ("bpchar(2)", "character(2)"),
    ],
)
def test_normalize_type(raw: str, expected: str) -> None:
    assert normalize_type(raw) == expected


def snap() -> Snapshot:
    return build_snapshot([Users, Posts], dialect)


def test_initial_diff_creates_everything_in_order() -> None:
    steps = diff(empty_snapshot("postgresql"), snap())
    kinds = [type(s).__name__ for s in steps]
    assert kinds == ["CreateEnum", "CreateTable", "CreateTable", "AddForeignKey"]


def test_no_changes() -> None:
    assert diff(snap(), snap()) == []


def test_enum_value_added_and_removed() -> None:
    old, new = snap(), snap()
    new["enums"]["public.role"]["values"] = ["owner", "admin", "user"]
    [step] = diff(old, new)
    assert step == AddEnumValue("public", "role", "owner", None, "admin")
    # A removed value re-creates the type and converts its columns (it was refused).
    new["enums"]["public.role"]["values"] = ["admin"]
    steps = diff(old, new)
    replace = next(s for s in steps if isinstance(s, ReplaceEnum))
    assert replace.removed == ("user",) and replace.data_loss
    retype = next(s for s in steps if isinstance(s, AlterColumnType))
    assert (retype.old_type, retype.new_type, retype.via_text) == ("role__mizzle_old", "role", True)
    assert not retype.data_loss
    assert steps[-1] == DropEnum("public", "role__mizzle_old")
    # A rename resolved as one is RENAME VALUE only.
    new["enums"]["public.role"]["values"] = ["admin", "member"]
    renamed = diff(old, new, StrictRenames({"role.user": "member"}))
    assert renamed == [RenameEnumValue("public", "role", "user", "member")]
    with pytest.raises(MigrationError, match=r"--rename role\.user=member"):
        diff(old, new, StrictRenames())


def test_enum_reorder_does_not_hide_a_lossy_conversion() -> None:
    # B02: the enum is created again (values reordered) while its column moves to
    # varchar(3) in the same migration. The conversion was exempt from the data-loss
    # check as "the column of a re-created enum": 'admin' was cut to 'adm' without
    # --allow-data-loss. Only the conversion to the new enum itself is exempt.
    old, new = snap(), snap()
    new["enums"]["public.role"]["values"] = ["user", "admin"]
    new["tables"]["public.users"]["columns"]["role"]["type"] = normalize_type("varchar(3)")
    new["tables"]["public.users"]["columns"]["role"]["default"] = None
    steps = diff(old, new)
    assert any(isinstance(s, ReplaceEnum) for s in steps)
    retype = next(s for s in steps if isinstance(s, AlterColumnType))
    assert retype.new_type == "character varying(3)" and retype.data_loss


def test_two_constraints_with_one_generated_name_are_refused() -> None:
    # B03: unique company_employee_id and unique (company, employee_id) both get the name
    # items_company_employee_id_key; the second replaced the first in the snapshot, so
    # the migration created only one and duplicate ids were accepted.
    from mizzle import unique
    from mizzle.pg import integer

    class Items(Table, name="items"):
        id = serial().primary_key()
        company_employee_id = integer().unique()
        company = integer()
        employee_id = integer()

        @classmethod
        @override
        def config(cls) -> list[Constraint]:
            return [unique(cls.company, cls.employee_id)]

    with pytest.raises(SchemaError, match="items_company_employee_id_key"):
        build_snapshot([Items], dialect)


def test_constraint_rename_is_detected() -> None:
    old, new = snap(), snap()
    fk = new["tables"]["public.posts"]["foreign_keys"].pop("posts_author_id_fkey")
    fk["name"] = "posts_author_fk"
    new["tables"]["public.posts"]["foreign_keys"]["posts_author_fk"] = fk
    assert diff(old, new) == [
        RenameConstraint("public", "posts", "posts_author_id_fkey", "posts_author_fk")
    ]


def test_strict_renames_refuse_to_guess() -> None:
    old, new = snap(), snap()
    table = new["tables"].pop("public.posts")
    table["name"] = "articles"
    new["tables"]["public.articles"] = table
    with pytest.raises(MigrationError, match="--rename"):
        diff(old, new, StrictRenames())
    steps = diff(old, new, StrictRenames({"posts": "articles"}))
    assert [s.describe() for s in steps] == ["rename table posts to articles"] + [
        s.describe() for s in steps[1:]
    ]
    no_rename = diff(old, new)
    assert any(isinstance(s, DropTable) for s in no_rename)
    assert any(isinstance(s, CreateTable) for s in no_rename)


def test_index_changes_drop_and_create() -> None:
    old = snap()
    new = copy.deepcopy(old)
    new["tables"]["public.users"]["indexes"]["users_role_idx"] = {
        "name": "users_role_idx",
        "columns": ["role"],
        "unique": False,
        "where": None,
    }
    [step] = diff(old, new)
    assert isinstance(step, CreateIndex)


def test_sql_file_roundtrip() -> None:
    statements = [
        Statement("CREATE TABLE a (x int)"),
        Statement("ALTER TYPE t ADD VALUE 'v'", False),
    ]
    text = format_sql(statements, "-- header\n")
    assert BREAKPOINT in text
    parsed = parse_sql(text)
    assert [p.transactional for p in parsed] == [True, False]
    assert parse_sql("-- only comments\n") == []


def test_config_sources(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[tool.mizzle]\nschema = "a.b"\n')
    assert load_config(cwd=tmp_path).schema == ["a.b"]
    (tmp_path / "mizzle.toml").write_text('schema = ["x", "y"]\nout = "db/migrations"\n')
    config = load_config(cwd=tmp_path)
    assert config.schema == ["x", "y"]
    assert config.out == tmp_path / "db/migrations"
    (tmp_path / "mizzle.toml").write_text('schema = "x"\nbogus = 1\n')
    with pytest.raises(MigrationError, match="unknown settings"):
        load_config(cwd=tmp_path)


def test_config_is_not_read_from_parent_folders(tmp_path: Path) -> None:
    (tmp_path / "mizzle.toml").write_text('schema = "planted"\n')
    child = tmp_path / "child"
    child.mkdir()
    with pytest.raises(MigrationError, match="pass --config"):
        load_config(cwd=child)


def test_pulled_names_cannot_inject_code() -> None:
    from mizzle.kit.codegen import render_schema_module

    snapshot = empty_snapshot("postgresql")
    evil = "x\nimport os; os.system('echo pwned')"
    snapshot["tables"]["public.t"] = {
        "schema": "public",
        "name": "t",
        "columns": {"a": {"name": "a", "type": "integer", "not_null": False, "default": None}},
        "primary_key": None,
        "uniques": {},
        "checks": {},
        "foreign_keys": {
            evil: {
                "name": evil,
                "columns": ["a"],
                "ref_schema": "other",
                "ref_table": evil,
                "ref_columns": ["id"],
                "on_delete": None,
                "on_update": None,
            }
        },
        "indexes": {},
    }
    source = render_schema_module(snapshot)
    assert "\nimport os" not in source
    compile(source, "pulled.py", "exec")


def test_pulled_class_names_are_unique_identifiers() -> None:
    # (K9) T, t, t_, table/Table, none and 2fa need distinct, valid, non-shadowing classes.
    from mizzle.kit.codegen import render_schema_module

    snapshot = empty_snapshot("postgresql")
    names = ["T", "t", "t_", "table", "Table", "none", "2fa"]
    for name in names:
        snapshot["tables"][f"public.{name}"] = {
            "schema": "public",
            "name": name,
            "columns": {"a": {"name": "a", "type": "integer", "not_null": False, "default": None}},
            "primary_key": None,
            "uniques": {},
            "checks": {},
            "foreign_keys": {},
            "indexes": {},
        }
    source = render_schema_module(snapshot)
    exec(compile(source, "pulled.py", "exec"), {})
    classes = re.findall(r"^class (\w+)\(Table, name='([^']*)'", source, re.M)
    assert sorted(n for _, n in classes) == sorted(names)
    assert len({c for c, _ in classes}) == len(names)
    assert "Table" not in {c for c, _ in classes}


def test_init_creates_config_schema_and_folder(tmp_path: Path) -> None:
    from mizzle.kit.init import init_project

    done = init_project(tmp_path, schema_file=Path("app/db/schema.py"))
    assert done == [
        "wrote mizzle.toml",
        "wrote starter schema app/db/schema.py",
        "created migrations/",
    ]
    config = load_config(cwd=tmp_path)
    assert config.schema == ["app.db.schema"]
    assert config.out == tmp_path / "migrations"
    compile((tmp_path / "app/db/schema.py").read_text(), "schema.py", "exec")

    with pytest.raises(MigrationError, match="already set up"):
        init_project(tmp_path, schema_file=Path("app/db/schema.py"))
    (tmp_path / "app/db/schema.py").write_text("# mine\n")
    done = init_project(tmp_path, schema_file=Path("app/db/schema.py"), force=True)
    assert "kept existing app/db/schema.py" in done
    assert (tmp_path / "app/db/schema.py").read_text() == "# mine\n"  # never overwritten


def test_init_in_pyproject(tmp_path: Path) -> None:
    from mizzle.kit.init import init_project

    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\n')
    init_project(tmp_path, schema_file=Path("schema.py"), in_pyproject=True)
    assert load_config(cwd=tmp_path).schema == ["schema"]
    assert '[project]\nname = "x"\n' in (tmp_path / "pyproject.toml").read_text()


def _answers(monkeypatch: pytest.MonkeyPatch, *answers: str) -> list[str]:
    from mizzle.kit import cli

    left = list(answers)

    def answer(_prompt: str) -> str:
        if not left:
            raise EOFError
        return left.pop(0)

    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr("builtins.input", answer)
    return left


def test_init_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mizzle.kit.cli import main

    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\n')
    (tmp_path / "taken").write_text("")
    left = _answers(
        monkeypatch,
        *("5", "SQLite", "python", "my-app/schema.py", "app/schema.py", "taken", "moves"),
        *("postgresql://u:secret@h/d", "APP_DB", "2"),
    )
    assert main(["init"]) == 0
    out = capsys.readouterr().out
    assert left == [] and "secret" not in out and "export APP_DB=sqlite:///app.db" in out
    config = load_config(cwd=tmp_path)
    assert (config.dialect().name, config.schema) == ("sqlite", ["app.schema"])
    assert (config.out, config.url_env) == (tmp_path / "moves", "APP_DB")
    assert "mizzle.sqlite" in (tmp_path / "app/schema.py").read_text()
    assert not (tmp_path / "mizzle.toml").exists()
    assert main(["init"]) == 1  # set up already: it says so before it asks
    assert "already set up" in capsys.readouterr().err


def test_init_asks_only_what_no_option_gives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mizzle.kit.cli import main

    monkeypatch.chdir(tmp_path)
    left = _answers(monkeypatch, "", "", "")  # Enter: the default
    assert main(["init", "--dialect", "mysql", "--out", "moves"]) == 0
    config = load_config(cwd=tmp_path)
    assert left == [] and config.dialect().name == "mysql" and config.schema == ["db.schema"]
    assert main(["init", "--yes", "--force"]) == 0  # no answers are left
    assert load_config(cwd=tmp_path).dialect().name == "postgresql"


def test_init_writes_nothing_when_it_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mizzle.kit.cli import main

    monkeypatch.chdir(tmp_path)
    _answers(monkeypatch, "1")
    assert main(["init"]) == 130
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("dialect", ["postgresql", "sqlite", "mysql"])
def test_init_with_a_mizzle_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dialect: str,
) -> None:
    from mizzle.kit.cli import main

    monkeypatch.chdir(tmp_path)
    _answers(monkeypatch, "2", "db/tables.py", "", "", "")
    assert main(["init", "--dialect", dialect]) == 0
    assert "mizzle schema db/schema.mizzle" in capsys.readouterr().out
    assert load_config(cwd=tmp_path).schema == ["db.schema"]
    source, module = tmp_path / "db/schema.mizzle", tmp_path / "db/schema.py"
    made = module.read_text()
    assert "class Users(" in made and "table users {" in source.read_text()
    assert main(["format", "--check", "db/schema.mizzle"]) == 0
    assert main(["schema", "db/schema.mizzle"]) == 0  # it writes the same module
    assert module.read_text() == made

    # Both are there already: they stay.
    module.write_text("# mine\n")
    assert main(["init", "--yes", "--force", "--schema", "db/schema.mizzle"]) == 0
    assert module.read_text() == "# mine\n"
    # Only a Python module of the user: `mizzle schema` would replace it.
    source.unlink()
    (tmp_path / "mizzle.toml").unlink()
    assert main(["init", "--yes", "--schema", "db/schema.mizzle"]) == 1
    assert not source.exists() and not (tmp_path / "mizzle.toml").exists()


@pytest.mark.parametrize("file", ["db", "migrations", "db/schema.py/"])
def test_init_that_cannot_make_its_files_writes_nothing(tmp_path: Path, file: str) -> None:
    # The config was left, so the next init said "already set up".
    from mizzle.kit.init import init_project

    if file.endswith("/"):
        (tmp_path / file).mkdir(parents=True)
    else:
        (tmp_path / file).touch()
    with pytest.raises(MigrationError, match=r"is a (file|folder)"):
        init_project(tmp_path, schema_file=Path("db/schema.py"))
    assert not (tmp_path / "mizzle.toml").exists()


def test_init_does_not_write_a_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mizzle.kit.cli import main

    monkeypatch.chdir(tmp_path)
    assert main(["init", "--yes", "--url-env", "postgresql://u:secret@h/d"]) == 1
    output = capsys.readouterr()
    assert "name of the variable" in output.err and "secret" not in output.out + output.err
    assert not list(tmp_path.iterdir())


def test_init_rejects_bad_schema_paths(tmp_path: Path) -> None:
    from mizzle.kit.init import init_project

    for bad in ("schema.txt", "my-app/schema.py", "class/schema.py"):
        with pytest.raises(MigrationError):
            init_project(tmp_path, schema_file=Path(bad))


def test_dotenv_is_loaded_without_overriding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mizzle.kit.config import load_dotenv

    (tmp_path / ".env").write_text(
        "# comment\n"
        "export DATABASE_URL='postgresql://u:p@h/db'\n"
        "PLAIN=value # trailing comment\n"
        'QUOTED="a # not a comment"\n'
        "ALREADY=from-file\n"
        "not a variable line\n"
    )
    for key in ("DATABASE_URL", "PLAIN", "QUOTED"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ALREADY", "from-env")
    load_dotenv(tmp_path / ".env")
    import os

    assert os.environ["DATABASE_URL"] == "postgresql://u:p@h/db"
    assert os.environ["PLAIN"] == "value"
    assert os.environ["QUOTED"] == "a # not a comment"
    assert os.environ["ALREADY"] == "from-env"


def test_status_lists_migrations_without_a_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mizzle.kit.cli import main

    (tmp_path / "mizzle.toml").write_text('schema = "x"\nout = "migrations"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert main(["status"]) == 0
    assert "No migrations." in capsys.readouterr().out

    directory = MigrationsDir(tmp_path / "migrations", "postgresql")
    directory.write("create_users", [], empty_snapshot("postgresql"))
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "0001_create_users" in out
    assert "unknown" in out
    assert "Set $DATABASE_URL" in out


def test_studio_download_ui_uses_an_explicit_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mizzle.kit.cli import main

    ui = tmp_path / "ui"
    ui.mkdir()
    (ui / "index.html").write_text("<!doctype html>")
    (tmp_path / "mizzle.toml").write_text('schema = "x"\n')
    monkeypatch.chdir(tmp_path)
    assert main(["studio", "--download-ui", "--ui-path", str(ui)]) == 0
    out = capsys.readouterr().out
    assert "Studio UI at" in out
    assert str(ui) in out


def test_schema_file(tmp_path: Path) -> None:
    (tmp_path / "mizzle.toml").write_text('schema = "app.db.schema"\n')
    config = load_config(cwd=tmp_path)
    assert config.schema_file() == tmp_path / "app" / "db" / "schema.py"  # not created yet
    (tmp_path / "app" / "db").mkdir(parents=True)
    (tmp_path / "app" / "db" / "schema.py").write_text("")
    assert config.schema_file().resolve() == (tmp_path / "app" / "db" / "schema.py").resolve()


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        # K2: CASE ... END inside a BEGIN ATOMIC body does not close the body.
        (
            "CREATE FUNCTION f(x int) RETURNS int LANGUAGE sql BEGIN ATOMIC\n"
            "  SELECT CASE WHEN x > 0 THEN 1 ELSE 0 END;\nEND;\nSELECT 1;",
            None,
        ),
        (
            "CREATE FUNCTION f() RETURNS int BEGIN ATOMIC SELECT CASE 1 WHEN 1 THEN 2 END; END;"
            "\nCOMMIT;",
            "COMMIT",
        ),
        # K3: "begin atomic" in a string, comment or quoted name hides nothing.
        ("SELECT 'begin atomic';\nCOMMIT;", "COMMIT"),
        ("-- begin atomic\nCOMMIT;", "COMMIT"),
        ("/* begin atomic */ SELECT 1;\nCOMMIT;", "COMMIT"),
        ('SELECT 1 AS "begin atomic";\nCOMMIT;', "COMMIT"),
        ("SELECT $$begin atomic$$;\nCOMMIT;", "COMMIT"),
    ],
)
def test_transaction_control_reads_atomic_bodies(sql: str, expected: str | None) -> None:
    assert transaction_control(sql) == expected


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE FUNCTION f() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT 1; SELECT 2; END",
        "create /* x */ or replace procedure p() begin -- y;\n atomic; select 1; end",
        "CREATE FUNCTION f(x int) RETURNS int BEGIN ATOMIC\n"
        "  SELECT CASE WHEN x > 0 THEN CASE x WHEN 1 THEN 1 END END; SELECT 2; END",
        "CREATE FUNCTION f() RETURNS int BEGIN ATOMIC SELECT 1 AS end; SELECT t.end FROM t; END",
        "CREATE RULE r AS ON INSERT TO t DO ALSO (DELETE FROM a; DELETE FROM b)",
    ],
)
def test_split_statements_keeps_a_body_whole(statement: str) -> None:
    assert split_statements(f"SELECT 0; {statement}; COMMIT") == ["SELECT 0", statement, "COMMIT"]
    assert transaction_control(f"{statement}; COMMIT") == "COMMIT"
    assert transaction_control(statement) is None


@pytest.mark.parametrize(
    "statement",
    [
        # Only CREATE FUNCTION and PROCEDURE have such a body: elsewhere these are names, and
        # must not hide the COMMIT from read-only Studio.
        "SELECT begin atomic FROM t",
        "BEGIN ATOMIC",
        "CREATE TABLE function (begin atomic)",
        "CREATE FUNCTION f(begin atomic) RETURNS int LANGUAGE sql AS 'SELECT 1'",
        "CREATE VIEW v AS SELECT begin atomic FROM t",
        "SELECT (1",
        "CREATE FUNCTION f() RETURNS int BEGIN ATOMIC SELECT 1; END",
    ],
)
def test_split_statements_ends_at_the_semicolon(statement: str) -> None:
    assert split_statements(f"{statement}; COMMIT; SELECT 1") == [statement, "COMMIT", "SELECT 1"]


def test_migration_hash_ignores_crlf(tmp_path: Path) -> None:
    # K12: a CRLF checkout of an applied migration must not look edited.
    (tmp_path / "migration.sql").write_bytes(b"SELECT 1;\nSELECT 2;\n")
    migration = Migration(index=1, name="0001_x", path=tmp_path)
    lf = migration.hash()
    (tmp_path / "migration.sql").write_bytes(b"SELECT 1;\r\nSELECT 2;\r\n")
    assert migration.hash() == lf


def test_crlf_migration_sql_and_old_hash(tmp_path: Path) -> None:
    # K4-7: sql() gives LF, so a function body does not keep \r.
    raw = b"CREATE FUNCTION f() RETURNS int LANGUAGE sql AS $$\r\nSELECT 1\r\n$$;\r\n"
    (tmp_path / "migration.sql").write_bytes(raw)
    migration = Migration(index=1, name="0001_x", path=tmp_path)
    assert "\r" not in migration.sql()
    # K4-16: a hash an older mizzle stored (sha256 of the CRLF bytes) still matches.
    old = hashlib.sha256(raw).hexdigest()
    assert pending_migrations([migration], {"0001_x": old}) == []
    with pytest.raises(MigrationError):
        pending_migrations([migration], {"0001_x": "0" * 64})


@pytest.mark.parametrize("value", ['u."name"', "1.", '"u"', "1.5", "'x'", "a::text"])
def test_a_body_ends_after_any_case(value: str) -> None:
    body = f"CREATE FUNCTION f() RETURNS text BEGIN ATOMIC SELECT CASE WHEN a THEN {value} END; END"
    assert split_statements(f"{body}; SELECT 1") == [body, "SELECT 1"]
    assert transaction_control(f"{body}; COMMIT; SELECT 1") == "COMMIT"


@pytest.mark.parametrize(
    "body",
    [
        "SELECT a case;",
        "SELECT a end FROM u;",
        "SELECT CASE WHEN true THEN u.as END FROM u;",
        "SELECT CASE WHEN true THEN 1 END end; SELECT 2;",
        "",
    ],
)
def test_names_like_keywords_do_not_move_the_end_of_a_body(body: str) -> None:
    function = f"CREATE FUNCTION f() RETURNS int LANGUAGE sql BEGIN ATOMIC {body} END"
    other = "CREATE FUNCTION g() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT 1; END"
    assert split_statements(f"{function}; {other}; SELECT 1") == [function, other, "SELECT 1"]
    assert transaction_control(f"{function}; COMMIT; {other};") == "COMMIT"


def test_a_body_without_an_end_hides_no_commit() -> None:
    body = "CREATE FUNCTION f() RETURNS int BEGIN ATOMIC SELECT 1"
    assert transaction_control(f"{body}; COMMIT") == "COMMIT"


def test_commit_after_a_breakpoint_is_transaction_control(tmp_path: Path) -> None:
    # K4-17: no ';' before the breakpoint, so the COMMIT did not start a statement.
    sql = (
        "INSERT INTO t VALUES (1)\n-- mizzle:breakpoint\nCOMMIT\n"
        "-- mizzle:breakpoint\nINSERT INTO t VALUES (1)\n"
    )
    (tmp_path / "migration.sql").write_text(sql)
    migration = Migration(index=1, name="0001_x", path=tmp_path)
    with pytest.raises(MigrationError, match="contains COMMIT"):
        pending_migrations([migration], {})


def test_non_migration_folders_are_not_unlisted(tmp_path: Path) -> None:
    # K4-11: .cache or __pycache__ in migrations/ blocked every command.
    directory = MigrationsDir(tmp_path, "postgresql")
    for name in (".cache", "__pycache__", "meta", "0001_merged"):
        (tmp_path / name).mkdir()
    assert directory.unlisted() == ["0001_merged"]


def test_pulled_role_variables_never_shadow_imported_names() -> None:
    # K7-8: `policy = role("policy")` shadowed the policy() the table's config() calls.
    roles = [role("policy", login=True), role("role"), role("print")]

    class Items(Table, name="items"):
        id = serial().primary_key()

        @classmethod
        @override
        def config(cls) -> list[Constraint]:
            return [rls(), policy("p_admin", to=[roles[0]], using=sql("true"))]

    source = render_schema_module(build_snapshot([Items], dialect, objects=roles))
    for name in ("policy", "role", "print"):
        assert f"\n{name} = " not in source
    namespace: dict[str, object] = {}
    exec(compile(source, "pulled", "exec"), namespace)
    pulled = namespace["Items"]
    assert isinstance(pulled, type) and issubclass(pulled, Table)
    assert build_snapshot([pulled], dialect)["tables"]["public.items"].get("policies")


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        ("posint", "public.posint", True),  # K8-2: an older snapshot's spelling
        ("integer", "pg_catalog.int4", True),
        ("int4", "public.int4", False),  # K7-7: public.int4 can be a domain
        ("jsonpath", "public.jsonpath", False),  # K9-4: a built-in missing from the list
        ("oid8", "public.oid8", False),  # new built-ins in PostgreSQL 19
        ("regdatabase", "public.regdatabase", False),
        ("int4multirange", "public.int4multirange", False),
        ("xid8", "public.xid8", False),
    ],
)
def test_same_type(a: str, b: str, same: bool) -> None:
    assert same_type(a, b) is same


def test_rename_hints_and_flags_in_another_schema() -> None:
    # H11-2: the hint said --rename posts=articles for app.posts, which matched nothing;
    # app.posts=app.articles was taken for a move and refused.
    renames = StrictRenames()
    with pytest.raises(MigrationError, match=r"--rename app\.posts=articles "):
        renames("table", "app", ["posts"], ["articles"])
    with pytest.raises(MigrationError, match=r"--rename app\.posts\.name=title "):
        renames("column", "app.posts", ["name"], ["title"])
    with pytest.raises(MigrationError, match=r"--rename users\.name=title "):
        renames("column", "public.users", ["name"], ["title"])
    same = StrictRenames({"app.posts": "app.articles"})
    assert same("table", "app", ["posts"], ["articles"]) == {"posts": "articles"}
    assert same.unused() == []


def test_default_schema_cannot_shadow_table() -> None:
    class First(Table, name="items"):
        id = serial().primary_key()

    class Second(Table, name="items", schema="public"):
        other = serial()

    with pytest.raises(SchemaError, match="items"):
        build_snapshot([First, Second], dialect)


@pytest.mark.parametrize("quote", ["'", '"', "$body$", "$$", "/*"])
def test_migration_markers_inside_sql(quote: str) -> None:
    end = "*/" if quote == "/*" else quote
    body = f"SELECT {quote}first\n-- mizzle:no-transaction\n{BREAKPOINT}\nlast{end}"
    first, second = parse_sql(format_sql([Statement(body), Statement("SELECT 2", False)]))
    assert first.transactional and first.sql == body + ";"
    assert not second.transactional


def test_typegen_readonly_table() -> None:
    from mizzle.kit.codegen import render_types_module
    from mizzle.pg import integer

    class Job(Table):
        id = integer().generated_always_as_identity().primary_key()

    source = render_types_module([Job])
    compile(source, "job_types.py", "exec")


def test_typegen_duplicate_class_names() -> None:
    from mizzle.kit.codegen import render_types_module

    def item(schema: str) -> type[Table]:
        class Item(Table, schema=schema):
            id = serial()

        return Item

    source = render_types_module([item("shop"), item("archive")])
    for suffix in ("Row", "Insert", "Update"):
        assert len(set(re.findall(rf"class (\w+{suffix})\(", source))) == 2


def test_typegen_distinct_enum_imports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib
    from typing import get_type_hints

    from mizzle.kit.codegen import render_types_module

    monkeypatch.syspath_prepend(str(tmp_path))
    modules = []
    for schema in ("shop", "archive"):
        name = f"test_types_{schema}"
        (tmp_path / f"{name}.py").write_text(
            "from enum import StrEnum\nfrom mizzle import Table\nfrom mizzle.pg import pg_enum\n"
            f"class Status(StrEnum):\n    STATE = '{schema}'\n"
            f"class Item(Table, schema='{schema}'):\n"
            f"    state = pg_enum(Status, schema='{schema}').not_null()\n",
            encoding="utf-8",
        )
        modules.append(importlib.import_module(name))
    namespace = {}
    exec(render_types_module([m.Item for m in modules]), namespace)
    for module, name in zip(modules, ("ShopItem", "ArchiveItem"), strict=True):
        for suffix in ("Row", "Insert", "Update"):
            assert get_type_hints(namespace[name + suffix])["state"] is module.Status


def test_config_ignores_query_aliases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    from types import ModuleType

    from mizzle import alias

    schema = ModuleType("alias_schema")
    vars(schema).update(users=Users, manager=alias(Users, "manager"))
    monkeypatch.setitem(sys.modules, schema.__name__, schema)
    (tmp_path / "mizzle.toml").write_text('schema = "alias_schema"')
    assert load_config(cwd=tmp_path).load_tables() == [Users]


@pytest.mark.parametrize(
    "expression,depends",
    [
        ("'mood' <> label", False),
        ("$$mood$$ <> label", False),
        ('"mood" <> label', False),
        ("label IS NOT NULL /* mood */", False),
        ("'a'::other.mood < 'b'::other.mood", False),
        ("'a'::public.mood < 'b'::public.mood", True),
        ("'a'::/* comment */mood < 'b'::mood", True),
        ("CAST('a' AS \"mood\") < CAST('b' AS \"mood\")", True),
        ("mood 'a' < mood 'b'", True),
    ],
)
def test_enum_type_references(expression: str, depends: bool) -> None:
    from mizzle.core.steps import DropColumn
    from mizzle.kit.dsl import to_snapshot

    old = to_snapshot(
        "enum mood { a,b }\ntable tags {\n mood text\n label text\n ok bool @generated(true)\n}"
    )
    generated = old["tables"]["public.tags"]["columns"]["ok"].get("generated")
    assert generated is not None
    generated["expression"] = expression
    new = copy.deepcopy(old)
    new["enums"]["public.mood"]["values"].reverse()
    assert any(isinstance(step, DropColumn) for step in diff(old, new)) is depends


def test_typegen_preserves_array_dimensions_and_element_nullability() -> None:
    from typing import get_type_hints

    from mizzle.kit.codegen import render_types_module
    from mizzle.pg import array, integer, pg_enum
    from tests.models import Role

    class Demo(Table, name="demo"):
        matrix = array(array(pg_enum(Role)).not_null()).not_null()
        scalar = pg_enum(Role, type_name="state[]").not_null()
        numbers = array(integer()).not_null()

    scope = {}
    exec(render_types_module([Demo]), scope)
    for suffix in ("Row", "Insert", "Update"):
        assert get_type_hints(scope["Demo" + suffix]) == {
            "matrix": list[list[Role | None]],
            "scalar": Role,
            "numbers": list[int | None],
        }


def test_lock_warnings_name_steps_that_block_an_existing_table() -> None:
    # A migration that rewrites or scans a big table holds a lock that blocks the app
    # for as long as it runs. generate warns about each such step on a table that exists.
    # Which steps rewrite was checked on PostgreSQL 18 (relfilenode before and after).
    from mizzle.core.steps import (
        AddCheck,
        AddColumn,
        AddForeignKey,
        AddPrimaryKey,
        AlterColumnCollation,
        AlterColumnGenerated,
        AlterColumnIdentity,
        AlterColumnNullability,
        SetTableLogged,
    )
    from mizzle.kit.cli import lock_warnings

    fk: ForeignKeySnap = {
        "name": "posts_user_fk",
        "columns": ["user_id"],
        "ref_schema": "public",
        "ref_table": "users",
        "ref_columns": ["id"],
        "on_delete": None,
        "on_update": None,
    }
    index: IndexSnap = {
        "name": "posts_title_idx",
        "columns": ["title"],
        "unique": False,
        "where": None,
    }
    users = snap()["tables"]["public.users"]
    column = next(iter(users["columns"].values()))
    steps = [
        CreateTable(users),
        CreateIndex("public", "users", {**index, "name": "users_name_idx"}),  # new table: quiet
        CreateIndex("public", "posts", index),
        AlterColumnType("public", "posts", "title", "integer", "bigint"),  # rewrites
        AlterColumnType("public", "posts", "body", "character varying(10)", "text"),  # no
        AlterColumnType("public", "posts", "body", "text", "character varying"),  # no
        AlterColumnType("public", "posts", "n", "numeric(5,2)", "numeric(8,2)"),  # no
        AlterColumnType("public", "posts", "tags", "character varying(9)[]", "text[]"),
        AlterColumnNullability("public", "posts", "title", not_null=True),
        AlterColumnNullability("public", "posts", "title", not_null=False),  # no
        AddCheck("public", "posts", {"name": "c", "expression": "n > 0"}),
        AddCheck("public", "posts", {"name": "c2", "expression": "n > 0", "not_valid": True}),
        AddForeignKey("public", "posts", fk),
        AddPrimaryKey("public", "posts", {"name": "posts_pkey", "columns": ["id"]}),
        SetTableLogged("public", "posts", unlogged=True),
        AddColumn(
            "public", "posts", {**column, "type": "timestamptz", "default": "now()"}
        ),  # stable: no
        AddColumn("public", "posts", {**column, "default": "gen_random_uuid()"}),
        AlterColumnCollation("public", "posts", "title", "text", "C"),
        AlterColumnIdentity(
            "public", "posts", "id", None, {"always": True, "start": 1, "increment": 1}
        ),
        AlterColumnGenerated("public", "posts", "g", {"expression": "1", "stored": True}, None),
        AlterColumnGenerated(
            "public",
            "posts",
            "g",
            {"expression": "1", "stored": True},
            {"expression": "2", "stored": True},
        ),
    ]
    warnings = lock_warnings(steps)
    assert [w.split(":")[0] for w in warnings] == [
        "create index posts_title_idx",
        "change type of posts.title from integer to bigint",
        "change type of posts.tags from character varying(9)[] to text[]",
        "set not null on posts.title",
        "add check c",
        "add foreign key posts_user_fk",
        "add primary key on posts",
        "set posts unlogged",
        f"add column posts.{column['name']}",
        "change collation of posts.title to C",
        "add identity on posts.id",
        "change generated expression on posts.g",
    ]
    by_name = {w.split(":")[0]: w for w in warnings}
    assert "CONCURRENTLY" in warnings[0]
    assert "blocks writes" in by_name["add foreign key posts_user_fk"]  # SHARE ROW EXCLUSIVE
    assert "reads and writes" in by_name["add check c"]  # ACCESS EXCLUSIVE
    assert "reads and writes" in by_name["add primary key on posts"]
    assert "not_valid" in by_name["add check c"]


def test_dropping_not_valid_validates_the_constraint() -> None:
    # Removing not_valid=True once the rows are clean validates the constraint in place
    # (no lock on reads or writes). It used to drop it and add it again, checking every
    # row under an ACCESS EXCLUSIVE lock. Adding not_valid=True to a valid one is no change:
    # PostgreSQL cannot un-validate, and push must not drop what the database validated.
    from mizzle.core.steps import ValidateConstraint

    old, new = snap(), snap()
    posts_old, posts_new = old["tables"]["public.posts"], new["tables"]["public.posts"]
    [fk_name] = posts_old["foreign_keys"]
    posts_old["checks"]["posts_ck"] = {
        "name": "posts_ck",
        "expression": "id > 0",
        "not_valid": True,
    }
    posts_new["checks"]["posts_ck"] = {"name": "posts_ck", "expression": "id > 0"}
    posts_old["foreign_keys"][fk_name]["not_valid"] = True
    assert diff(old, new) == [
        ValidateConstraint("public", "posts", "posts_ck"),
        ValidateConstraint("public", "posts", fk_name),
    ]
    assert diff(new, old) == []
    [statement] = PostgresDialect().render([ValidateConstraint("public", "posts", "posts_ck")])
    assert statement.sql == 'ALTER TABLE "posts" VALIDATE CONSTRAINT "posts_ck"'


def test_a_new_migration_never_reuses_a_superseded_name(tmp_path: Path) -> None:
    # F11: 0002_add_col again after a squash read as applied (and edited) on a database
    # that ran the old 0002_add_col.
    directory = MigrationsDir(tmp_path, "postgresql")
    squashed = ["0001_create", "0002_add_col", "0001_squash"]
    directory.write("squash_2", [], empty_snapshot("postgresql"), supersedes=squashed)
    assert directory.write("add_col", [], empty_snapshot("postgresql")).name == "0002_add_col_2"
    assert directory.write("x", [], empty_snapshot("postgresql")).name == "0003_x"


def test_check_fix_refuses_a_folder_name_the_journal_cannot_hold(tmp_path: Path) -> None:
    # F16: --fix added "0002_seed.data", then every command failed "malformed journal entry".
    directory = MigrationsDir(tmp_path, "postgresql")
    directory.write("create", [], empty_snapshot("postgresql"))
    bad = tmp_path / "0002_seed.data"
    bad.mkdir()
    (bad / "migration.sql").write_text("SELECT 1;\n")
    (bad / "snapshot.json").write_text((tmp_path / "0001_create" / "snapshot.json").read_text())
    with pytest.raises(MigrationError, match=r"0002_seed\.data.*rename"):
        directory.repair()
    assert [m.name for m in directory.migrations(unlisted_ok=True)] == ["0001_create"]


def test_init_escapes_toml_values(tmp_path: Path) -> None:
    # F17: a backslash or quote in --out or --url-env wrote invalid TOML.
    from mizzle.kit.init import init_project

    init_project(tmp_path, schema_file=Path("schema.py"), out="db\\migrations", url_env='A"B')
    config = load_config(cwd=tmp_path)
    assert config.out == tmp_path / "db\\migrations"
    assert config.url_env == 'A"B'


def test_dotenv_quoted_value_with_a_trailing_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # F18: the quotes were kept when a comment followed the closing quote.
    import os

    from mizzle.kit.config import load_dotenv

    (tmp_path / ".env").write_text(
        "RV_URL=\"postgresql://u:p@db/app\" # local db\nRV_B='x # y' # c\n"
    )
    monkeypatch.delenv("RV_URL", raising=False)
    monkeypatch.delenv("RV_B", raising=False)
    load_dotenv(tmp_path / ".env")
    assert os.environ["RV_URL"] == "postgresql://u:p@db/app"
    assert os.environ["RV_B"] == "x # y"


def test_config_refuses_an_empty_schema_list(tmp_path: Path) -> None:
    # F19: schema = [] raised IndexError later on.
    (tmp_path / "mizzle.toml").write_text("schema = []\n")
    with pytest.raises(MigrationError, match="'schema'"):
        load_config(cwd=tmp_path)


def test_a_role_still_named_by_a_policy_is_not_dropped() -> None:
    # F06: role("r") -> role("r", existing=True) emitted DROP ROLE "r" although the policy
    # still names it (and mizzle never drops an existing=True role).
    from mizzle.core.schema.constraints import Role as DbRole

    def owned(reader: DbRole) -> Snapshot:
        class Docs(Table, name="docs"):
            id = serial().primary_key()

            @classmethod
            @override
            def config(cls) -> list[Constraint]:
                return [rls(), policy("p", to=[reader], using=sql("true"))]

        return build_snapshot([Docs], dialect)

    assert diff(owned(role("f06_r")), owned(role("f06_r", existing=True))) == []


@pytest.mark.parametrize(
    "spell",
    [
        "table `t{L}` {{ id integer }}",
        "table t {{ `c{L}` integer }}",
        'table t {{ id integer\n @@index(id) @name("i{L}") }}',
        'table t {{ id integer\n @@unique(id) @name("u{L}") }}',
        'table t {{ id integer\n @@check(id > 0) @name("c{L}") }}',
        'table t {{ id integer\n @@id(id) @name("p{L}") }}',
        "table r {{ id integer @id }}\n"
        'table t {{ id integer\n @@foreign_key(id) -> r(id) @name("f{L}") }}',
        "table t {{ id integer }}\nview `v{L}` {{ id integer }} as (SELECT 1 AS id)",
        "enum `e{L}` {{ a }}",
    ],
)
def test_a_name_longer_than_postgres_keeps_is_refused(spell: str) -> None:
    # F09: PostgreSQL shortens a name over 63 bytes, so status and push showed drift forever
    # (a long table name: drop table + create table each time).
    from mizzle.kit.dsl import to_snapshot

    to_snapshot(spell.format(L="x" * 62))  # 63 bytes: kept as written
    with pytest.raises(SchemaError, match="is too long"):
        to_snapshot(spell.format(L="é" * 32))


def test_a_role_switched_to_existing_is_not_dropped() -> None:
    # F06 follow-up: a role no policy names, switched to existing=True, was still dropped:
    # the snapshot did not say it is now managed elsewhere.
    from mizzle.core.schema.constraints import Role as DbRole

    def schema(reader: DbRole) -> Snapshot:
        class Docs(Table, name="docs"):
            id = serial().primary_key()

        return build_snapshot([Docs], dialect, objects=[reader])

    old, new = schema(role("f06_x")), schema(role("f06_x", existing=True))
    assert new.get("existing_roles") == ["f06_x"]
    assert diff(old, new) == []
    assert diff(old, schema(role("f06_y"))) != []  # a removed role is still dropped


def test_init_writes_valid_toml_for_non_bmp_and_control_characters(tmp_path: Path) -> None:
    # G21: json.dumps wrote "\ud835\udcc1" surrogate escapes, which TOML rejects.
    from mizzle.kit.init import init_project

    init_project(
        tmp_path, schema_file=Path("schema.py"), out="mig_\U0001d501\x7f\x01", url_env="DB"
    )
    assert load_config(cwd=tmp_path).out == tmp_path / "mig_\U0001d501\x7f\x01"


def test_dotenv_skips_a_utf8_bom(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # G24: the BOM became part of the first key, so it was skipped silently.
    import os

    from mizzle.kit.config import load_dotenv

    (tmp_path / ".env").write_bytes("\ufeffRV_BOM_URL=postgresql://h/db\n".encode())
    monkeypatch.delenv("RV_BOM_URL", raising=False)
    load_dotenv(tmp_path / ".env")
    assert os.environ["RV_BOM_URL"] == "postgresql://h/db"


def test_a_syntax_error_in_the_schema_module_is_a_clean_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # G25: only ImportError was caught, so a SyntaxError printed a traceback.
    module = "broken_schema_g25"
    (tmp_path / f"{module}.py").write_text("class A:\nx = 1\n")
    (tmp_path / "mizzle.toml").write_text(f'schema = "{module}"\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    config = load_config(cwd=tmp_path)
    with pytest.raises(MigrationError, match=rf"cannot import schema module '{module}'.*py:2"):
        config.load_tables()


def test_url_target_decodes_the_database_name() -> None:
    # G23: reset compared --database with the still percent-encoded path.
    from mizzle.kit.cli import _url_target

    assert _url_target("postgresql://u@db%2Dhost:5/rv2%5Fcli%5Fe") == ("db-host:5", "rv2_cli_e")


@pytest.mark.parametrize("sql_type", ["serial", "smallserial", "bigserial"])
def test_adding_a_serial_column_warns_of_a_rewrite(sql_type: str) -> None:
    # G19: ADD COLUMN serial fills every row from the sequence (relfilenode changes), but
    # without a default in the snapshot no warning was given.
    from mizzle.kit.cli import lock_warnings
    from mizzle.kit.dsl import to_snapshot

    old = to_snapshot("table t {\n id integer\n}")
    new = to_snapshot(f"table t {{\n id integer\n n {sql_type}\n}}")
    assert lock_warnings(diff(old, new)) == [
        "add column t.n: rewrites the table while it blocks reads and writes"
    ]


def test_an_index_on_a_new_materialized_view_gives_no_lock_warning() -> None:
    # G42: only CreateTable targets counted as new, so an index on a materialized view made
    # in the same migration was told to use CREATE INDEX CONCURRENTLY.
    from mizzle.kit.cli import lock_warnings
    from mizzle.kit.dsl import to_snapshot

    old = to_snapshot("table t {\n id serial @id\n}")
    new = to_snapshot(
        "table t {\n id serial @id\n}\n"
        "view mv @materialized {\n id integer\n @@index(id)\n} as (SELECT id FROM t)"
    )
    assert lock_warnings(diff(old, new)) == []


@pytest.mark.parametrize("existing", [False, True])
def test_a_role_name_longer_than_postgres_keeps_is_refused(existing: bool) -> None:
    # G41: a policy TO a 70-byte role (or an existing role that long) was kept as written,
    # so the policy drifted on every generate: PostgreSQL stores the shortened name.
    from mizzle.core.schema.constraints import Role as DbRole

    def schema(name: str) -> Snapshot:
        reader: DbRole | str = role(name, existing=True) if existing else name

        class Docs(Table, name="docs"):
            id = serial().primary_key()

            @classmethod
            @override
            def config(cls) -> list[Constraint]:
                return [rls(), policy("p", to=[reader], using=sql("true"))]

        return build_snapshot([Docs], dialect)

    schema("r" * 63)
    with pytest.raises(SchemaError, match="is too long"):
        schema("r" * 64)


@pytest.mark.parametrize("operation", ["generate", "drop", "clear", "squash"])
def test_failed_journal_write_preserves_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    directory = MigrationsDir(tmp_path, "postgresql")
    directory.write("create", [Statement("SELECT 1")], empty_snapshot("postgresql"))
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    def fail(_journal: object) -> None:
        raise OSError("failed to save journal")

    with monkeypatch.context() as patch:
        patch.setattr(directory, "_save_journal", fail)
        with pytest.raises(OSError, match="failed to save journal"):
            if operation == "generate":
                directory.write("more", [Statement("SELECT 2")], empty_snapshot("postgresql"))
            elif operation == "squash":
                directory.write(
                    "squash", [], empty_snapshot("postgresql"), supersedes=["0001_create"]
                )
            elif operation == "drop":
                directory.drop_latest()
            else:
                directory.clear()
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    assert [m.name for m in directory.migrations()] == ["0001_create"]


def test_incomplete_journal_write_keeps_previous_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = MigrationsDir(tmp_path, "sqlite")
    directory.write("create", [], empty_snapshot("sqlite"))
    original = directory.journal_path.read_bytes()
    write = Path.write_text

    def short_write(path: Path, data: str, *, encoding: str) -> int:
        if path.name == "journal.json":
            write(path, data[:5], encoding=encoding)
            raise OSError("disk full")
        return write(path, data, encoding=encoding)

    monkeypatch.setattr(Path, "write_text", short_write)
    with pytest.raises(OSError, match="disk full"):
        directory.write("more", [], empty_snapshot("sqlite"))
    assert directory.journal_path.read_bytes() == original
    assert [m.name for m in directory.migrations()] == ["0001_create"]


def test_squash_restores_folders_if_later_move_fails(tmp_path: Path) -> None:
    directory = MigrationsDir(tmp_path, "sqlite")
    one = directory.write("one", [Statement("SELECT 1")], empty_snapshot("sqlite"))
    two = directory.write("two", [], empty_snapshot("sqlite"))
    two.path.rename(tmp_path / "elsewhere")
    before = directory.journal()
    with pytest.raises(MigrationError, match="expected a migration folder"):
        directory.write("all", [], empty_snapshot("sqlite"), supersedes=[one.name, two.name])
    assert one.sql_path.read_text() == "SELECT 1;\n"
    assert directory.journal() == before
    assert not directory.unlisted()


@pytest.mark.parametrize("failure", ["snapshot.json", "journal.json"])
def test_repair_rolls_back_relinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    directory = MigrationsDir(tmp_path, "sqlite")
    for name in ("first", "second", "third"):
        directory.write(name, [], empty_snapshot("sqlite", name))
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    write = Path.write_text

    def short_write(path: Path, data: str, *, encoding: str) -> int:
        if path.name == failure and (failure == "journal.json" or "third" in data):
            write(path, data[:5], encoding=encoding)
            raise OSError("disk full")
        return write(path, data, encoding=encoding)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", short_write)
        with pytest.raises(OSError, match="disk full"):
            directory.repair()
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    directory.repair()
    assert [m.snapshot()["prev_id"] for m in directory.migrations()] == [None, "first", "second"]


def test_repair_keeps_squash_history_and_generated_hash(tmp_path: Path) -> None:
    directory = MigrationsDir(tmp_path, "sqlite")
    migration = directory.write(
        "all", [Statement("SELECT 1")], empty_snapshot("sqlite", "all"), supersedes=["0001_old"]
    )
    digest = migration.hash()
    migration.sql_path.write_text("SELECT 2;\n")
    directory.journal_path.unlink()
    directory.repair()
    assert directory.journal()["entries"][0]["hash"] == digest
    assert directory.migrations()[0].supersedes == ("0001_old",)


def test_bad_column_in_snapshot_is_reported(tmp_path: Path) -> None:
    directory = MigrationsDir(tmp_path, "postgresql")
    migration = directory.write("create", [], snap())
    migration.snapshot_path.write_text(
        migration.snapshot_path.read_text().replace('"type":', '"missing":', 1)
    )
    with pytest.raises(MigrationError, match=r"snapshot\.json"):
        directory.latest_snapshot()


def test_repair_refuses_duplicate_journal_indices(tmp_path: Path) -> None:
    directory = MigrationsDir(tmp_path, "sqlite")
    directory.write("create", [], empty_snapshot("sqlite", "first"))
    journal = directory.journal()
    journal["entries"].append(journal["entries"][0].copy())
    directory.journal_path.write_text(json.dumps(journal))
    with pytest.raises(MigrationError, match="duplicate"):
        directory.repair()
    assert directory.journal_path.read_text() == json.dumps(journal)


def test_repair_recognizes_legacy_record_schema_header(tmp_path: Path) -> None:
    directory = MigrationsDir(tmp_path, "postgresql")
    schema = snap()
    migration = directory.write(
        "manual",
        [Statement("SELECT 1")],
        schema,
        "-- Custom migration. Separate statements with: -- mizzle:breakpoint\n",
        custom=True,
    )
    migration.snapshot_path.write_text(json.dumps(schema))
    directory.journal_path.unlink()
    directory.repair()
    assert directory.migrations()[0].custom
    assert directory.latest_snapshot() == schema


@pytest.mark.parametrize("version", [True, 999])
def test_repair_will_not_modify_unknown_journal_version(tmp_path: Path, version: int) -> None:
    directory = MigrationsDir(tmp_path, "sqlite")
    directory.write("create", [], empty_snapshot("sqlite", "first"))
    journal = directory.journal()
    journal["version"] = version
    journal["entries"] = []
    directory.journal_path.write_text(json.dumps(journal))
    with pytest.raises(MigrationError, match="version"):
        directory.repair()
    assert directory.journal_path.read_text() == json.dumps(journal)


def test_migration_with_invalid_utf8_names_the_file(tmp_path: Path) -> None:
    migration = Migration(index=1, name="0001_bad", path=tmp_path)
    migration.sql_path.write_bytes(b"SELECT '\xff'")
    with pytest.raises(MigrationError, match=r"migration\.sql.*UTF-8"):
        migration.statements()


def test_a_comment_in_an_index_key_ends_before_the_next_key() -> None:
    class Words(Table, name="words"):
        id = serial().primary_key()

        @classmethod
        @override
        def config(cls) -> list[Constraint]:
            return [
                index("plain").on(sql("replace(s, '--', '')"), cls.id),
                index("noted")
                .on(sql("lower(s) -- fold"), cls.id)
                .using("btree", ("text_pattern_ops", None)),
            ]

    indexes = build_snapshot([Words], dialect)["tables"]["public.words"]["indexes"]
    # The same text as before: another would be a change in every existing project.
    assert indexes["plain"].get("expression") == "replace(s, '--', ''), \"id\""
    assert indexes["noted"].get("expression") == 'lower(s) -- fold\n text_pattern_ops, "id"'


@pytest.mark.parametrize(
    ("text", "spread"),
    [
        ("((ARRAY['a'::x, 'b,]'::x])::text[])", "(ARRAY[('a'::x)::text, ('b,]'::x)::text])"),
        (
            "(ARRAY[ARRAY[1, b], ARRAY[2.5, c]])::numeric(5,1)[]",
            "ARRAY[ARRAY[(1)::numeric(5,1), (b)::numeric(5,1)], "
            "ARRAY[(2.5)::numeric(5,1), (c)::numeric(5,1)]]",
        ),
        ("(ARRAY[E'a\\'\\\\'::x, b])::text[]", "ARRAY[(E'a\\'\\\\'::x)::text, (b)::text]"),
        # Of arrays PostgreSQL casts each to text[], and here nothing says they are none.
        ("(ARRAY[tags, other])::text[]", None),
        ("(ARRAY['{a}'::x[], b])::text[]", None),
        ("(ARRAY[a || 'x'::x])::text[]", None),
        ("(ARRAY[ARRAY['a'::x], tags])::text[]", None),
        ("(ARRAY[ARRAY['a'::x], ARRAY[b]])::text[]", None),
        ("(ARRAY['1 2'::int2vector])::text[]", None),
        ("(ARRAY[f(a, b)])::text", "(ARRAY[f(a, b)])::text"),
        ("f(ARRAY[a])::text[]", "f(ARRAY[a])::text[]"),
        ("'(ARRAY[a])::text[]'", "'(ARRAY[a])::text[]'"),
        ('"f x"(ARRAY[a])::text[]', '"f x"(ARRAY[a])::text[]'),
    ],
)
def test_a_cast_of_an_array_is_one_of_its_elements(text: str, spread: str | None) -> None:
    from mizzle.kit.sqltext import has_array_cast, spread_array_casts

    want = spread or text
    assert has_array_cast(want) == (spread is None)
    assert spread_array_casts(text) == want
    assert spread_array_casts(want) == want


@pytest.mark.parametrize(
    ("query", "names"),
    [
        ("select v from t a, lateral (select 1 from s.w) b", {(None, "t"), ("s", "w")}),
        ('with c as (select 1 from q) select c.x from c join "V w" on true', {"q", "V w"}),
        ("select extract(year from d), a is distinct from b from t", {"t"}),
        ("select 1 from f(x) union all table z", {"z"}),
        # A WITH name hides a relation only where it is in force.
        ("with a as (select 1 from a) select 1 from a", {"a"}),
        ("with a (x) as not materialized (select 1 from a), b as (select 1 from a) table b", {"a"}),
        ("with b as (select 1 from a), a as (select 1 from b) select 1 from a", {"a"}),
        (
            "with recursive a as (select 1 from a union select 1 from b), b as (table q) table a",
            {"q"},
        ),
        ("select 1 from (with a as (select 1 from q) select 1 from a) s, a", {"q", "a"}),
        ("with a as (select 1) select 1 from (select 1 from a) s join b on true", {"b"}),
        ("with a as (with a as (select 1 from a) table a) select 1 from a", {"a"}),
        ("select 1 from t window w as (order by x), v as (order by y) union table v", {"t", "v"}),
    ],
)
def test_relations_are_what_a_query_reads(query: str, names: set[object]) -> None:
    from mizzle.kit.sqltext import relations

    assert relations(query) == {(None, n) if isinstance(n, str) else n for n in names}
