"""push, pull --update, reset and squash end to end (the sixth review round): the text push
runs is the text as declared, pulled histories build a database, and only real changes show."""

import copy
import json
import shutil
import uuid
from collections.abc import Mapping
from pathlib import Path

import asyncpg
import pytest

from mizzle.core.snapshot import Snapshot
from mizzle.kit.dsl import to_python
from mizzle.kit.journal import MigrationsDir
from mizzle.kit.sqltext import selects_star
from tests.integration.test_kit_cli import cli, kit_url
from tests.integration.test_kit_unmanaged import execute, fetch_one, live

__all__ = ["kit_url"]  # fixture

type Output = pytest.CaptureFixture[str]


@pytest.fixture
def home(tmp_path: Path, kit_url: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", kit_url)
    declare(tmp_path, "table unused {\n id serial @id\n}")
    return tmp_path


def declare(home: Path, source: str) -> None:
    """Make ``source`` (schema language) the project's schema, in a module not imported yet."""
    module = f"declared_{uuid.uuid4().hex[:8]}"
    (home / f"{module}.py").write_text(to_python(source, "s.mizzle"))
    (home / "mizzle.toml").write_text(f'schema = "{module}"\nout = "migrations"\n')


async def pushed(capsys: Output, *args: str) -> str:
    """The SQL one push applied."""
    capsys.readouterr()
    code = await cli("push", "--force", "--allow-data-loss", "--no-renames", *args)
    done = capsys.readouterr()
    assert code == 0, done
    return done.out


async def assert_settled(capsys: Output) -> None:
    assert (await pushed(capsys)).strip() == "Database is up to date."


async def schema(url: str) -> Mapping[str, object]:
    snapshot = await live(url)
    return {k: v for k, v in snapshot.items() if k not in ("id", "prev_id")}


async def empty(url: str) -> None:
    await execute(url, "DROP SCHEMA public CASCADE; CREATE SCHEMA public")


# -- the text push runs (M1) ------------------------------------------------------------

_EVERYTHING = """
table t {
  id serial @id
  k TYPE @default(DEFAULT)
  g boolean? @generated(k = 'LIT')
  @@check(k <> 'LIT') @name("c")
  @@index(id) @where(k <> 'LIT') @name("i")
  @@index((k = 'LIT')) @name("e")
  @@rls
  @@policy(p) @using(k <> 'LIT') @with_check(k <> 'LIT')
}
view v {
  id integer
} as (select id from t where k <> 'LIT')
view mv @materialized {
  id integer
  k TYPE
  @@index(id) @where(k <> 'LIT') @name("w")
} as (select id, k from t)
"""
_UUID = "00000000-0000-0000-0000-000000000000"


@pytest.mark.parametrize(
    ("before", "after", "text"),
    [
        (("text", '"a"'), ("e", "a"), "a"),
        (("text", '"1"'), ("integer", "1"), "1"),
        (("text", f'"{_UUID}"'), ("uuid", f"'{_UUID}'"), _UUID),
        (("date", "'2026-01-01'"), ("timestamp", "'2026-01-01'"), "2025-12-31 18:00"),
        (("integer", "1"), ("numeric(10,2)", "1"), "1"),
        (("text", '"1"'), ("varchar(20)", '"1"'), "1"),
        (("varchar(10)", '"1"'), ("varchar(20)", '"1"'), "1"),
        (("integer", "1"), ("text", '"1"'), "1"),
    ],
    ids=["enum", "integer", "uuid", "timestamp", "numeric", "varchar", "wider", "to-text"],
)
async def test_push_of_a_type_change_builds_what_generate_builds(
    home: Path,
    kit_url: str,
    capsys: Output,
    before: tuple[str, str],
    after: tuple[str, str],
    text: str,
) -> None:
    # M1: the declared text was printed for the table with its old type, and that text ran:
    # a check on a new timestamp column kept '2025-12-31'::date, and text to an enum, an
    # integer or a uuid failed with "operator does not exist".
    def source(kind: tuple[str, str]) -> str:
        enums = "enum e { a, b }\n" if kind[0] == "e" else ""
        body = _EVERYTHING.replace("TYPE", kind[0]).replace("DEFAULT", kind[1])
        return enums + body.replace("LIT", text)

    declare(home, source(before))
    await pushed(capsys)
    declare(home, source(after))
    await pushed(capsys)
    by_push = await schema(kit_url)
    await assert_settled(capsys)

    await empty(kit_url)
    declare(home, source(before))
    assert await cli("generate") == 0 and await cli("migrate") == 0
    declare(home, source(after))
    assert await cli("generate", "--allow-data-loss", "--no-renames") == 0
    assert await cli("migrate") == 0
    assert await schema(kit_url) == by_push
    assert await cli("doctor") == 0


# -- only real changes (M4, M5, M7, L2) ----------------------------------------------------


@pytest.mark.parametrize("command", ["push", "generate"])
@pytest.mark.parametrize("declared", [True, False])
async def test_a_select_star_view_follows_its_table(
    home: Path, kit_url: str, capsys: Output, command: str, declared: bool
) -> None:
    # M4: push stopped with "declares columns ['m'] that its query does not return", and
    # generate left the view without the column.
    async def apply() -> None:
        if command == "push":
            await pushed(capsys)
        else:
            assert await cli("generate") == 0 and await cli("migrate") == 0

    table = "table t {\n id serial @id\n n integer\n}\n"
    views = "view v {\n id integer\n n integer\n} as (select * from t)\n"
    views += "view w {\n id integer\n n integer\n} as (select v.* from v)\n"
    declare(home, table + views)
    await apply()
    if declared:
        views = views.replace("n integer", "n integer\n m integer?")
    declare(home, table.replace("n integer", "n integer\n m integer?") + views)
    await apply()
    for name in ("v", "w"):
        assert list((await live(kit_url)).get("views", {})[f"public.{name}"]["columns"]) == [
            "id",
            "n",
            "m",
        ]
    await assert_settled(capsys)


async def test_a_view_that_never_returns_a_declared_column_is_still_refused(
    home: Path, capsys: Output
) -> None:
    table = "table t {\n id serial @id\n}\n"
    for query in ("select id from t", "select count(*) as id from t", "select * from t"):
        extra = " m integer?\n" if "select *" not in query else ""
        declare(home, table)
        await pushed(capsys)
        declare(
            home,
            table.replace("}", f"{extra}}}")
            + f"view v {{\n id integer\n m integer?\n}} as ({query})",
        )
        assert await cli("push", "--force") == 1
        assert "does not return" in capsys.readouterr().err


def test_selects_star() -> None:
    for text in (
        "SELECT * FROM t",
        "select distinct on (a) * from t",
        "select a, t.* from t",
        "TABLE t",
        'select "x".* from "x"',
    ):
        assert selects_star(text)
    for text in ("select count(*) from t", "select (a) * b, 2 * c from t", "select '*' from t"):
        assert not selects_star(text)


async def test_a_type_with_its_own_collation_does_not_drift(
    home: Path, kit_url: str, capsys: Output
) -> None:
    # M5: name is COLLATE "C" in the catalog, and a domain has its own: push "changed" them
    # every time. One that differs from the type's own is still seen.
    await execute(kit_url, 'CREATE DOMAIN lab AS text COLLATE "C"')
    declare(
        home,
        'table t {\n id serial @id\n n name\n ns name[]\n l lab\n own name @collate("C")\n'
        ' plain lab @collate("default")\n x text @collate("default")\n}',
    )
    await pushed(capsys)
    await assert_settled(capsys)
    columns = (await live(kit_url))["tables"]["public.t"]["columns"]
    assert {n: c.get("collation") for n, c in columns.items() if "collation" in c} == {
        "plain": "default"
    }


async def test_unchanged_checks_and_indexes_stay_next_to_new_ones(
    home: Path, capsys: Output
) -> None:
    # M7: one new column, check or type made every other check of the table (and a rename
    # all of them, and its policies) read as changed: dropped and added again, with a scan.
    source = """table t {
      id serial @id
      s text
      @@check(s <> '') @name("c1")
      @@index(id) @where(s <> '') @name("i1")
      @@rls
      @@policy(p) @using(s <> '')
    }"""
    declare(home, source)
    await pushed(capsys)
    grown = source.replace("s text", "s text\n m integer?\n k mood?").replace(
        '@name("c1")', '@name("c1")\n @@check(m > 0) @name("c2")'
    )
    declare(home, "enum mood { ok }\n" + grown)
    done = await pushed(capsys)
    assert 'CONSTRAINT "c2"' in done and "DROP" not in done and "i1" not in done, done
    assert "POLICY" not in done
    declare(home, "enum mood { ok }\n" + grown.replace("table t ", "table u "))
    capsys.readouterr()
    assert await cli("push", "--force", "--rename", "t=u") == 0
    done = capsys.readouterr().out
    assert "RENAME TO" in done and "DROP" not in done and "POLICY" not in done, done
    await assert_settled(capsys)


async def test_default_null_is_no_default(home: Path, capsys: Output) -> None:
    # L2: PostgreSQL stores nothing for DEFAULT NULL: doctor and push crashed with "not
    # enough values to unpack".
    declare(home, "table t {\n id serial @id\n a text? @default(NULL)\n b integer? @default(1)\n}")
    assert await cli("generate") == 0 and await cli("migrate") == 0
    assert await cli("doctor") == 0
    await assert_settled(capsys)
    declare(home, "table t {\n id serial @id\n a text?\n b integer? @default(NULL)\n}")
    assert '"b" DROP DEFAULT' in await pushed(capsys)
    await assert_settled(capsys)


# -- no temporary tables (M6) ----------------------------------------------------------------


@pytest.mark.parametrize("why", ["no-temp", "read-only"])
async def test_a_role_without_temporary_tables_sees_no_false_drift(
    home: Path,
    kit_url: str,
    pg_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: Output,
    why: str,
) -> None:
    # M6: nothing could be normalized, so every check, view and index read as changed, and
    # push made them again on every run.
    source = """table t {
      id serial @id
      name text @default("x")
      f float(24)? @default(1e-7)
      nul text? @default(NULL)
      @@check(name <> '') @name("c")
      @@index(id) @where(id > 0) @name("w")
      @@index(name) @ops(text_ops) @name("o")
      @@rls
      @@policy(p) @using(name <> '')
    }
    view v {
      id integer
    } as (select id from t)"""
    role = f"mizzle_m6_{uuid.uuid4().hex[:6]}"
    base, _, database = kit_url.rpartition("/")
    await execute(
        kit_url,
        f"CREATE ROLE {role} LOGIN PASSWORD 'pw'; ALTER SCHEMA public OWNER TO {role}; "
        f"REVOKE TEMP ON DATABASE {database} FROM PUBLIC",
    )
    monkeypatch.setenv(
        "DATABASE_URL", f"postgresql://{role}:pw@{base.rpartition('@')[2]}/{database}"
    )
    try:
        declare(home, source)
        assert await cli("generate") == 0 and await cli("migrate") == 0
        if why == "read-only":
            await execute(
                kit_url,
                f"GRANT TEMP ON DATABASE {database} TO {role}; "
                f"ALTER ROLE {role} SET default_transaction_read_only = on",
            )
        capsys.readouterr()
        assert await cli("doctor") == 0
        done = capsys.readouterr()
        assert "are not compared" in done.err and "drift:       none" in done.out
        assert await cli("push", "--force") == 0
        assert "Database is up to date." in capsys.readouterr().out
        if why == "read-only":
            return
        # What has another name is made, never taken for a rename of the one that goes.
        declare(
            home,
            source.replace(
                "@@check(name <> '') @name(\"c\")", '@@check(id > 5) @name("d")'
            ).replace('@where(id > 0) @name("w")', '@where(id > 7) @name("z")'),
        )
        done_sql = await pushed(capsys)
        assert 'DROP CONSTRAINT "c"' in done_sql and "CHECK (id > 5)" in done_sql
        assert 'DROP INDEX "w"' in done_sql and "WHERE id > 7" in done_sql
        assert "VIEW" not in done_sql and "POLICY" not in done_sql
        assert (await pushed(capsys)).strip() == "Database is up to date."
    finally:
        await execute(kit_url, f"REASSIGN OWNED BY {role} TO CURRENT_USER; DROP OWNED BY {role}")
        await execute(pg_url, f"DROP ROLE {role}")


# -- what pull reads (M9, operator class parameters) -------------------------------------------


@pytest.mark.parametrize("out", ["pulled.py", "pulled.mizzle"])
async def test_pull_keeps_collation_schemas_and_opclass_parameters(
    home: Path, kit_url: str, capsys: Output, out: str
) -> None:
    # M9: the collation came back as "sci", which another database has not on its path. The
    # siglen of an operator class went without a warning.
    prepare = (
        'CREATE EXTENSION pg_trgm; CREATE SCHEMA shop; CREATE COLLATION shop."s.ci" FROM "C"; '
        'CREATE COLLATION ci FROM "C"; CREATE COLLATION "x.y" FROM "C"; '
    )
    await execute(
        kit_url,
        prepare + 'CREATE TABLE t (id int PRIMARY KEY, a text COLLATE shop."s.ci", b text COLLATE '
        'ci, c text COLLATE "x.y", d text COLLATE "C"); '
        'CREATE INDEX i1 ON t (d COLLATE shop."s.ci" DESC); '
        "CREATE INDEX i2 ON t USING gist (b gist_trgm_ops (siglen='32'), d gist_trgm_ops); "
        'CREATE INDEX i3 ON t (d COLLATE "default"); CREATE INDEX i4 ON t (lower(a))',
    )
    before = await schema(kit_url)
    assert await cli("pull", "--out", out) == 0
    if out.endswith(".mizzle"):
        declare(home, (home / out).read_text())
    else:
        (home / "mizzle.toml").write_text('schema = "pulled"\nout = "migrations"\n')
        (home / "pulled.py").rename(home / (name := f"pulled_{uuid.uuid4().hex[:6]}.py"))
        (home / "mizzle.toml").write_text(f'schema = "{name[:-3]}"\nout = "migrations"\n')
    capsys.readouterr()
    assert await cli("generate") == 0
    assert "No schema changes." in capsys.readouterr().out
    await assert_settled(capsys)
    await execute(
        kit_url, "DROP SCHEMA public CASCADE; DROP SCHEMA shop CASCADE; CREATE SCHEMA public"
    )
    await execute(kit_url, prepare)
    assert await cli("migrate") == 0
    assert await schema(kit_url) == before
    assert "siglen='32'" in json.dumps(before)
    assert await cli("doctor") == 0


# -- pulled histories (M2, M3, M8) --------------------------------------------------------------


async def pulled_history(home: Path, url: str) -> None:
    await execute(
        url, "CREATE TYPE mood AS ENUM ('a'); CREATE TABLE a (id int PRIMARY KEY, m mood)"
    )
    (home / "mizzle.toml").write_text(
        f'schema = "pulled_{uuid.uuid4().hex[:6]}"\nout = "migrations"\n'
    )
    assert await cli("pull", "--update") == 0
    await execute(url, "ALTER TYPE mood ADD VALUE 'b'")
    await execute(
        url,
        "ALTER TABLE a ADD COLUMN note text DEFAULT 'x' CHECK (note <> ''), ADD COLUMN gone int; "
        "CREATE TABLE b (id int PRIMARY KEY)",
    )
    assert await cli("pull", "--update", "--name", "more") == 0
    await execute(url, "ALTER TABLE a DROP COLUMN gone; CREATE INDEX a_note ON a (lower(note))")
    assert await cli("pull", "--update", "--name", "less") == 0


def comment_out(home: Path) -> None:
    """The records as an older mizzle wrote them."""
    directory = MigrationsDir(home / "migrations", "postgresql")
    journal = directory.journal()
    for entry, migration in list(zip(journal["entries"], directory.migrations(), strict=True))[1:]:
        body = migration.sql().split("\n", 3)[3]
        migration.sql_path.write_text(
            "-- Pulled from the database: another app already applied these changes.\n"
            "-- Kept as a record only; every statement is commented out, so migrate runs nothing.\n"
            + "".join(f"-- {line}\n" if line else "--\n" for line in body.splitlines())
            + "\n"
        )
        entry["hash"] = migration.hash()
    directory.journal_path.write_text(json.dumps(journal))


async def test_a_pulled_history_builds_an_empty_database_and_reset_keeps_it(
    home: Path, kit_url: str, capsys: Output
) -> None:
    # M2, M3: the records were commented out, so migrate on an empty database and reset
    # made only the baseline, and said that everything was applied.
    await pulled_history(home, kit_url)
    whole = await schema(kit_url)
    database = kit_url.rpartition("/")[2]
    # The owner's database has it all: recorded, nothing runs.
    capsys.readouterr()
    assert await cli("migrate", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "record baseline" in out and "record pulled changes" in out and "ALTER" not in out
    assert await cli("migrate") == 0
    assert await schema(kit_url) == whole
    assert await cli("doctor") == 0
    assert await cli("reset", "--force", "--database", database) == 0
    assert await schema(kit_url) == whole
    await empty(kit_url)
    capsys.readouterr()
    assert await cli("migrate", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "ADD VALUE" in out and 'CREATE TABLE "b"' in out and "-- record" not in out
    assert await cli("migrate") == 0
    assert await schema(kit_url) == whole
    assert await cli("doctor") == 0


async def test_a_record_is_not_taken_for_applied_where_its_changes_are_missing(
    home: Path, kit_url: str, capsys: Output
) -> None:
    # M3: a database that has the baseline alone. It belongs to the app that owns the
    # schema, so its changes are not made there either: migrate says what is missing.
    await pulled_history(home, kit_url)
    await empty(kit_url)
    await execute(
        kit_url, "CREATE TYPE mood AS ENUM ('a'); CREATE TABLE a (id int PRIMARY KEY, m mood)"
    )
    before = await schema(kit_url)
    assert await cli("migrate") == 1
    assert "the database does not have them" in capsys.readouterr().err
    assert await schema(kit_url) == before
    # The owner applies its changes: now they are only recorded.
    await execute(kit_url, "ALTER TYPE mood ADD VALUE 'b'")
    await execute(
        kit_url,
        "ALTER TABLE a ADD COLUMN note text DEFAULT 'x' CHECK (note <> ''); "
        "CREATE TABLE b (id int PRIMARY KEY); CREATE INDEX a_note ON a (lower(note))",
    )
    assert await cli("migrate") == 0
    assert await cli("doctor") == 0


async def test_an_older_commented_out_record_is_refused_before_anything_changes(
    home: Path, kit_url: str, capsys: Output
) -> None:
    await pulled_history(home, kit_url)
    comment_out(home)
    whole = await schema(kit_url)
    database = kit_url.rpartition("/")[2]
    assert await cli("check") == 0
    assert await cli("migrate") == 0  # the owner's database, as before
    assert await cli("reset", "--force", "--database", database) == 1
    assert "every statement is commented out" in capsys.readouterr().err
    assert await schema(kit_url) == whole
    shutil.copytree(home / "migrations", home / "kept")
    await empty(kit_url)
    for args in (("migrate", "--dry-run"), ("migrate",)):
        assert await cli(*args) == 1
        assert "mizzle squash" in capsys.readouterr().err
    assert (await live(kit_url))["tables"] == {}
    assert await cli("squash") == 0 and await cli("migrate") == 0
    assert await schema(kit_url) == whole


async def test_a_squashed_baseline_is_only_recorded_on_the_whole_schema(
    home: Path, kit_url: str, capsys: Output
) -> None:
    # M8: squash lost the baseline mark, so a database with the schema but no history failed
    # with "already exists". With the mark, one with the baseline alone must not pass for it.
    await pulled_history(home, kit_url)
    module = (home / "mizzle.toml").read_text().split('"')[1]
    source = (home / f"{module}.py").read_text()
    (home / f"{module}_b.py").write_text(source.replace("(note <> ''::text)", "note <> 'no'"))
    (home / "mizzle.toml").write_text(f'schema = "{module}_b"\nout = "migrations"\n')
    await execute(kit_url, "CREATE TABLE theirs (id int)")
    assert await cli("generate", "--name", "check") == 0
    assert await cli("squash") == 0
    assert (await fetch_one(kit_url, "SELECT to_regclass('__mizzle_migrations')"))[0] is None
    capsys.readouterr()
    assert await cli("migrate") == 1  # the check is still the old one
    assert "add check a_note_check" in capsys.readouterr().err
    await execute(
        kit_url,
        "ALTER TABLE a DROP CONSTRAINT a_note_check, "
        "ADD CONSTRAINT a_note_check CHECK (note <> 'no')",
    )
    assert await cli("migrate") == 0
    whole = copy.deepcopy(await live(kit_url))
    del whole["tables"]["public.theirs"]
    await empty(kit_url)
    assert await cli("migrate") == 0
    rebuilt: Snapshot = await live(kit_url)
    assert rebuilt["tables"] == whole["tables"] and rebuilt["enums"] == whole["enums"]
    assert (await fetch_one(kit_url, "SELECT count(*) FROM __mizzle_migrations"))[0] == 1


async def test_a_custom_migration_that_makes_part_of_a_record_is_refused(
    home: Path, kit_url: str, capsys: Output
) -> None:
    # Building from nothing, a record of which only a part is there can neither run nor pass.
    await execute(kit_url, "CREATE TABLE a (id int PRIMARY KEY)")
    (home / "mizzle.toml").write_text(
        f'schema = "pulled_{uuid.uuid4().hex[:6]}"\nout = "migrations"\n'
    )
    assert await cli("pull", "--update") == 0
    assert await cli("generate", "--custom", "--name", "idx") == 0
    [custom] = home.glob("migrations/0002_idx/migration.sql")
    custom.write_text("CREATE INDEX a_idx ON a (id);\n")
    await execute(kit_url, "CREATE INDEX a_idx ON a (id); ALTER TABLE a ADD COLUMN note text")
    assert await cli("pull", "--update") == 0
    await empty(kit_url)
    capsys.readouterr()
    assert await cli("migrate") == 1
    assert "note" in capsys.readouterr().err


async def test_can_normalize_leaves_nothing_behind(kit_url: str) -> None:
    from mizzle.dialects.postgres.driver import PostgresDriver
    from mizzle.dialects.postgres.introspect import can_normalize

    driver = await PostgresDriver.connect(kit_url, pool_size=1)
    try:
        async with driver.acquire() as conn:
            assert await can_normalize(conn)
            await conn.execute("SET default_transaction_read_only = on", [])
            assert not await can_normalize(conn)
    finally:
        await driver.close()
    conn = await asyncpg.connect(kit_url)
    assert await conn.fetchval("SELECT to_regclass('pg_temp.__mizzle_norm')") is None
    await conn.close()
