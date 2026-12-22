"""Migrations, push and pull against a real MySQL server."""

import asyncio
import os
import re
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from mizzle import Database, Table, check, sql
from mizzle import mysql as my
from mizzle.core.errors import SchemaError
from mizzle.core.schema.constraints import Constraint
from mizzle.core.snapshot import Snapshot, empty_snapshot
from mizzle.kit.codegen import render_schema_module
from mizzle.kit.diff import RenameKind, diff
from mizzle.kit.dsl import to_mizzle
from mizzle.kit.journal import MigrationsDir, parse_sql
from mizzle.kit.migrate import apply_statements
from mizzle.kit.snapshot import build_snapshot

URL = os.environ.get("MIZZLE_TEST_MYSQL_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="MIZZLE_TEST_MYSQL_URL is not set")
NAME = "mizzle_kit"
KIT_URL = re.sub(r"/[^/]*$", f"/{NAME}", URL)
dialect = my.MySQLDialect()


async def fresh() -> None:
    async with await Database.connect(URL) as db, db.driver.acquire() as conn:
        for name in (NAME, f"{NAME}_2"):
            await conn.execute(f"DROP DATABASE IF EXISTS {name}", [])
        await conn.execute(f"CREATE DATABASE {NAME}", [])


@pytest.fixture
def project(tmp_path: Path) -> Iterator[Path]:
    asyncio.run(fresh())
    yield tmp_path


@pytest.fixture
async def db() -> AsyncIterator[Database]:
    await fresh()
    async with await Database.connect(KIT_URL) as db:
        yield db


async def run(db: Database, *statements: str) -> None:
    async with db.driver.acquire() as conn:
        for statement in statements:
            await conn.execute(statement, [])


async def rows(db: Database, query: str) -> list[tuple[object, ...]]:
    async with db.driver.acquire() as conn:
        return [tuple(row) for row in await conn.fetch(query, [])]


def cli(root: Path, *args: str, fails: bool = False) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "mizzle", *args],
        cwd=root,
        env={**os.environ, "DATABASE_URL": KIT_URL, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    output = result.stdout + result.stderr
    assert result.returncode == int(fails), output
    assert "Traceback" not in output, output
    return output


async def in_kit(*statements: str) -> list[list[tuple[object, ...]]]:
    async with await Database.connect(KIT_URL) as db, db.driver.acquire() as conn:
        return [[tuple(r) for r in await conn.fetch(s, [])] for s in statements]


def test_project(project: Path) -> None:
    cli(project, "init", "--dialect", "mysql")
    path = project / "db/schema.py"
    cli(project, "generate")
    assert "CREATE TABLE `users`" in cli(project, "migrate", "--dry-run")
    cli(project, "migrate")
    assert "up to date" in cli(project, "migrate")
    assert "MySQL 8" in cli(project, "doctor")
    assert "up to date" in cli(project, "push", "--force")
    asyncio.run(in_kit("INSERT INTO users(email, name) VALUES ('user@example.org', 'Ann')"))
    path.write_text(
        path.read_text()
        .replace("import serial", "import integer, serial")
        .replace(
            "name = varchar(255)",
            "nickname = varchar(99)\n    age = integer().not_null().default(21)",
        )
    )
    assert "can lose data" in cli(
        project, "generate", "--rename", "users.name=nickname", fails=True
    )
    cli(project, "generate", "--rename", "users.name=nickname", "--allow-data-loss")
    cli(project, "migrate")
    cli(project, "doctor")
    [found] = asyncio.run(in_kit("SELECT email, nickname, age FROM users"))
    assert found == [("user@example.org", "Ann", 21)]
    assert "No schema changes" in cli(project, "generate")
    cli(project, "check")
    cli(project, "status", "--check")
    cli(project, "reset", "--force", "--database", NAME)
    cli(project, "doctor")
    assert asyncio.run(in_kit("SELECT * FROM users")) == [[]]
    cli(project, "squash")
    cli(project, "migrate")
    cli(project, "doctor")


OTHER = """
CREATE TABLE parents (id bigint unsigned NOT NULL AUTO_INCREMENT, k varchar(20), PRIMARY KEY (id),
  UNIQUE KEY parents_k_key (k), KEY two (k DESC, id), KEY low ((lower(k)))) COMMENT='it''s';
CREATE TABLE things (
 id int NOT NULL AUTO_INCREMENT, date date DEFAULT '2024-02-29',
 text text DEFAULT ('a ''long'' \\\\ n'),
 name varchar(30) NOT NULL DEFAULT 'it''s \\\\ 100%' COMMENT 'the \\\\ x''s\\nline',
 data json DEFAULT (JSON_OBJECT('a', 1)), raw blob DEFAULT (X'00275c'),
 price decimal(8,3) DEFAULT -1.25,
 ratio double DEFAULT 1e20, small float DEFAULT 0.1, at datetime(3) DEFAULT '2024-02-29 01:02:03',
 seen timestamp(6) NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 made datetime NOT NULL DEFAULT CURRENT_TIMESTAMP, clock time DEFAULT '10:00:00',
 ok tinyint(1) NOT NULL DEFAULT 1, tiny tinyint unsigned DEFAULT 3,
 mood enum('a','it''s','B b') DEFAULT 'it''s',
 kinds set('x','y') DEFAULT 'x,y', flags bit(4) DEFAULT b'101', y year DEFAULT 2024,
 big bigint DEFAULT -5,
 size int NOT NULL DEFAULT (1+2), twice int GENERATED ALWAYS AS (size*2) STORED,
 thrice int GENERATED ALWAYS AS (size*3) VIRTUAL, parent_id bigint unsigned,
 u varchar(9) COLLATE utf8mb4_bin,
 l varchar(9) CHARACTER SET latin1, code char(3), pin binary(4), PRIMARY KEY (id),
 UNIQUE KEY un (name, date),
 KEY pr (price, ratio DESC), CONSTRAINT c1 CHECK (size > 0 and name <> 'x''\\\\'),
 CONSTRAINT things_parent_id_fkey FOREIGN KEY (parent_id) REFERENCES parents(id) ON DELETE CASCADE);
CREATE TABLE pairs (a int, b int, id int, PRIMARY KEY (a, b), CONSTRAINT odd FOREIGN KEY (id)
  REFERENCES things(id) ON UPDATE SET NULL);
CREATE TABLE old_style (id int PRIMARY KEY, a varchar(9), b varchar(9) COLLATE utf8mb4_0900_ai_ci)
 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE cut (id int PRIMARY KEY) PARTITION BY HASH (id) PARTITIONS 2
"""


def test_pull_of_a_foreign_database(project: Path) -> None:
    skipped = (
        "CREATE VIEW v AS SELECT id FROM things",
        "ALTER TABLE things ADD KEY pre (text(10)), ADD FULLTEXT KEY ft (text), "
        "ADD CONSTRAINT c2 CHECK (size < 99) NOT ENFORCED",
        "CREATE TRIGGER tr BEFORE INSERT ON pairs FOR EACH ROW SET NEW.b = 1",
    )
    asyncio.run(in_kit(*(s.sql for s in parse_sql(OTHER, "mysql")), *skipped))
    (project / "mizzle.toml").write_text('dialect = "mysql"\nschema = "schema"\nout = "m"\n')
    output = cli(project, "pull")
    for what in (
        "view v",
        "prefix index pre",
        "FULLTEXT index ft",
        "check c2",
        "trigger tr",
        "partitions of cut",
    ):
        assert what in output
    code = (project / "schema.py").read_text()
    assert "bigserial(unsigned=True).primary_key()" in code
    assert "class ThingMood(enum.StrEnum)" in code
    assert ".on_update_now()" in code
    assert "storage={'collate': 'utf8mb4_unicode_ci'}" in code
    # The pulled module says the same as the database, and as the recorded snapshot.
    assert "No schema changes" in cli(project, "generate")
    assert "up to date" in cli(project, "push", "--force")
    # So does a .mizzle file of the snapshot.
    snapshot = MigrationsDir(project / "m", "mysql").migrations()[0].snapshot("mysql")
    (project / "app.mizzle").write_text(to_mizzle(snapshot))
    python = (project / "schema.py").read_text()
    cli(project, "schema", "app.mizzle", "--out", "schema.py")
    assert "No schema changes" in cli(project, "generate")
    (project / "schema.py").write_text(python)
    assert "Up to date" in cli(project, "pull", "--update")
    cli(project, "migrate")
    cli(project, "doctor")
    # The baseline builds the same database from nothing.
    asyncio.run(in_kit("DROP VIEW v"))
    asyncio.run(in_kit("DROP TABLE pairs, things, parents, old_style, cut, __mizzle_migrations"))
    cli(project, "migrate")
    cli(project, "doctor")
    asyncio.run(in_kit("ALTER TABLE parents ADD COLUMN extra int"))
    assert "Recorded" in cli(project, "pull", "--update")
    assert "extra = integer()" in (project / "schema.py").read_text()
    cli(project, "migrate")
    cli(project, "doctor")


def custom(project: Path, name: str, text: str) -> Path:
    cli(project, "generate", "--custom", "--name", name)
    [folder] = (project / "migrations").glob(f"*_{name}")
    path = folder / "migration.sql"
    path.write_text(text)
    return path


def test_a_migration_that_stops_goes_on(project: Path) -> None:
    cli(project, "init", "--dialect", "mysql")
    cli(project, "generate")
    cli(project, "migrate")
    path = custom(
        project,
        "more",
        "SET sql_mode = 'ANSI_QUOTES,STRICT_TRANS_TABLES';\nCREATE TABLE \"one\" (a int);\n"
        "INSERT INTO one VALUES (1);\nINSERT INTO one VALUES ('x');\n"
        'CREATE TABLE "two" (a int);\n',
    )
    output = cli(project, "migrate", fails=True)
    assert "stopped at statement 4 of 5" in output
    assert "The 3 before it stay" in output
    assert "1 applied, 1 pending" in cli(project, "status")
    # What ran must not change.
    good = path.read_text()
    path.write_text(good.replace("VALUES (1)", "VALUES (2)"))
    assert "stopped after 3 statement(s)" in cli(project, "migrate", fails=True)
    path.write_text(good.replace("'x'", "3"))
    cli(project, "migrate")  # with the sql_mode of the first statement again
    ones, _, mode = asyncio.run(
        in_kit("SELECT a FROM one ORDER BY a", "SELECT a FROM two", "SELECT @@GLOBAL.sql_mode")
    )
    assert ones == [(1,), (3,)]
    assert "ANSI" not in str(mode)
    assert "up to date" in cli(project, "migrate")
    cli(project, "status", "--check")


def test_a_stopped_migration_must_stay_on_disk(project: Path) -> None:
    cli(project, "init", "--dialect", "mysql")
    path = custom(project, "bad", "CREATE TABLE one (a int);\nCREATE TABLE one (a int);\n")
    assert "stopped at statement 2 of 2" in cli(project, "migrate", fails=True)
    kept = path.parent.rename(project / "kept")
    assert "0001_bad/migration.sql is missing" in cli(project, "migrate", fails=True)
    kept.rename(path.parent)
    path.write_text("CREATE TABLE one (a int);\n")
    cli(project, "migrate")
    assert "up to date" in cli(project, "migrate")


def test_triggers_and_procedures(project: Path) -> None:
    cli(project, "init", "--dialect", "mysql")
    cli(project, "generate")
    custom(
        project,
        "trigger",
        "-- the names; in capitals\nCREATE TRIGGER up BEFORE INSERT ON users FOR EACH ROW BEGIN\n"
        "  SET NEW.name = UPPER(NEW.name);\n  SET NEW.email = CONCAT(NEW.email, ';');\nEND;\n",
    )
    cli(project, "migrate")
    asyncio.run(in_kit("INSERT INTO users(email, name) VALUES ('a', 'ann')"))
    assert asyncio.run(in_kit("SELECT email, name FROM users")) == [[("a;", "ANN")]]


def test_transaction_commands_are_refused(project: Path) -> None:
    cli(project, "init", "--dialect", "mysql")
    custom(project, "tx", "START TRANSACTION;\nCREATE TABLE one (a int);\nCOMMIT;\n")
    assert "START TRANSACTION" in cli(project, "migrate", fails=True)
    assert asyncio.run(in_kit("SHOW TABLES LIKE 'one'")) == [[]]


def test_runs_at_the_same_time(project: Path) -> None:
    cli(project, "init", "--dialect", "mysql")
    custom(project, "one", "CREATE TABLE one (a int);\nDO SLEEP(1);\nINSERT INTO one VALUES (1);\n")
    with ThreadPoolExecutor() as pool:
        first, second = pool.map(lambda _: cli(project, "migrate"), range(2))
    assert ("up to date" in first) != ("up to date" in second)
    assert asyncio.run(in_kit("SELECT * FROM one")) == [[(1,)]]


async def change(db: Database, before: str, after: str) -> list[bool]:
    """Whether each step from one table to the other can lose data; and it runs."""
    snaps: list[Snapshot] = []
    async with db.driver.acquire() as conn:
        for text in (after, before):
            await conn.execute("DROP TABLE IF EXISTS t", [])
            await conn.execute(f"CREATE TABLE t ({text})", [])
            snaps.append(await dialect.introspect(conn, ["default"]))
        new, old = snaps
        steps = diff(old, new, normalized=True)
        await apply_statements(conn, dialect.render(steps))
        assert await dialect.introspect(conn, ["default"]) == new
    return [step.data_loss for step in steps]


@pytest.mark.parametrize(
    ("before", "after", "loses"),
    [
        ("a int", "a bigint", False),
        ("a bigint", "a int", True),
        ("a int unsigned", "a bigint", False),
        ("a int", "a bigint unsigned", True),
        ("a varchar(5)", "a varchar(9)", False),
        ("a varchar(9)", "a varchar(5)", True),
        ("a varchar(99)", "a text", False),
        ("a varchar(99)", "a tinytext", True),
        ("a text", "a varchar(9)", True),
        ("a decimal(8,2)", "a decimal(10,3)", False),
        ("a decimal(8,2)", "a decimal(8,3)", True),
        ("a enum('x','y')", "a enum('y','z','x')", False),
        ("a enum('x','y')", "a enum('x')", True),
        ("a datetime(3)", "a datetime(6)", False),
        ("a datetime(6)", "a datetime", True),
        ("a int, b int", "a int", True),
        ("a int, b int AS (a + 1)", "a int", False),
        ("a int, b int", "a int, b int AS (a + 1)", True),
        ("a int, b int AS (a + 1) STORED", "a int, b int", False),
    ],
)
async def test_what_can_lose_data(db: Database, before: str, after: str, *, loses: bool) -> None:
    assert await change(db, before, after) == [loses]


async def test_names_that_mysql_shares(db: Database) -> None:

    class One(Table, name="one"):
        a = my.integer()

        @classmethod
        def config(cls) -> list[Constraint]:
            return [check("small", sql("a < 9"))]

    class Two(Table, name="two"):
        a = my.integer()

        @classmethod
        def config(cls) -> list[Constraint]:
            return [check("SMALL", sql("a < 9"))]

    with pytest.raises(SchemaError, match="both have a check"):
        build_snapshot([One, Two], dialect)
    # From a dropped table, a name can go to a new one.
    old, new = build_snapshot([One], dialect), build_snapshot([Two], dialect)
    async with db.driver.acquire() as conn:
        await apply_statements(conn, dialect.render(diff(empty_snapshot("mysql"), old)))
        await apply_statements(conn, dialect.render(diff(old, new)))
    assert await rows(db, "SHOW TABLES") == [("two",)]


async def test_rename_under_an_index_on_a_generated_column(db: Database) -> None:
    def text(name: str) -> str:
        return f"{name} int, g varchar(20) AS (CONCAT({name}, 'x')), KEY k ((LOWER(g)))"

    def renamed(
        _kind: RenameKind, _scope: str, removed: list[str], added: list[str], /
    ) -> dict[str, str]:
        return dict(zip(removed, added, strict=True))

    async with db.driver.acquire() as conn:
        snaps: list[Snapshot] = []
        for name in ("b", "a"):
            await conn.execute("DROP TABLE IF EXISTS t", [])
            await conn.execute(f"CREATE TABLE t ({text(name)})", [])
            snaps.append(await dialect.introspect(conn, ["default"]))
        new, old = snaps
        await conn.execute("INSERT INTO t(a) VALUES (1)", [])
        await apply_statements(conn, dialect.render(diff(old, new, renamed, normalized=True)))
        assert await dialect.introspect(conn, ["default"]) == new
        assert await conn.fetch("SELECT b, g FROM t", []) == [(1, "1x")]


async def test_another_database(db: Database) -> None:

    class Parent(Table, name="parent", schema=f"{NAME}_2"):
        id = my.serial().primary_key()

    class Child(Table, name="child"):
        id = my.serial().primary_key()
        parent_id = my.integer().references(lambda: Parent.id)

    want = build_snapshot([Parent, Child], dialect)
    async with db.driver.acquire() as conn:
        await apply_statements(conn, dialect.render(diff(empty_snapshot("mysql"), want)))
        live = await dialect.introspect(conn, ["default", f"{NAME}_2"])
        assert diff(live, await dialect.normalize_snapshot(conn, want), normalized=True) == []
    code = render_schema_module(live)
    assert f"schema='{NAME}_2'" in code


def test_sql_text() -> None:
    text = "SELECT 'a;''b\\';'; # c;\nSELECT `x;``y`; -- d;\n/* e; */ SELECT 5--1; ;\n-- end\n"
    found = [s.sql for s in parse_sql(text, "mysql")]
    assert found == [
        "SELECT 'a;''b\\';'",
        "# c;\nSELECT `x;``y`",
        "-- d;\n/* e; */ SELECT 5--1",
    ]
    assert [s.sql for s in parse_sql("/*!80000 SET @a = 1 */;", "mysql")] != []
