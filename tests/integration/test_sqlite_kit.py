"""SQLite migration and schema round trips against real local databases."""

import asyncio
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import new_class

import pytest

import mizzle
from mizzle import Database, Table, sql
from mizzle.core.errors import DatabaseError, MigrationError
from mizzle.core.snapshot import Snapshot, empty_snapshot
from mizzle.core.steps import Statement
from mizzle.kit import migrate
from mizzle.kit.journal import MigrationsDir
from mizzle.kit.migrate import apply_statements, migration_lock
from mizzle.kit.snapshot import build_snapshot
from mizzle.sqlite import SQLiteDialect, create_all, integer, text
from tests.sqlite_version import needs_json_arrow


def cli(root: Path, *args: str, fails: bool = False, db: str = "data.db") -> str:
    result = subprocess.run(
        [sys.executable, "-m", "mizzle", *args],
        cwd=root,
        env={**os.environ, "DATABASE_URL": f"sqlite:///{db}", "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=15,
    )
    output = result.stdout + result.stderr
    assert result.returncode == int(fails), output
    assert "Traceback" not in output, output
    return output


def test_sqlite_project(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    path = tmp_path / "db/schema.py"
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate", "--dry-run")
    cli(tmp_path, "migrate")
    cli(tmp_path, "doctor")
    assert "up to date" in cli(tmp_path, "push", "--force")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        conn.execute("INSERT INTO users(email) VALUES ('user@example.org')")
    path.write_text(
        path.read_text().replace(
            "name = text()", "nickname = text()\n    age = integer().not_null().default(21)"
        )
    )
    cli(tmp_path, "generate", "--rename", "users.name=nickname")
    cli(tmp_path, "migrate")
    cli(tmp_path, "migrate")
    cli(tmp_path, "doctor")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        assert conn.execute("SELECT email, age FROM users").fetchall() == [("user@example.org", 21)]
    cli(tmp_path, "pull", "--out", "pulled.py")
    assert "mizzle.sqlite" in (tmp_path / "pulled.py").read_text()
    cli(tmp_path, "check")
    cli(tmp_path, "reset", "--force", "--database", "data.db")
    cli(tmp_path, "doctor")


def test_no_having_without_group_by() -> None:
    """SQLite before 3.39 refuses it, and CI has only newer versions."""
    for path in Path(mizzle.__file__).parent.rglob("*.py"):
        if "sqlite" in str(path):
            for query in re.findall(r'"""(.*?)"""', path.read_text(), re.S):
                assert "HAVING" not in query or "GROUP BY" in query, path


async def test_migrate_concurrent(tmp_path: Path) -> None:
    from mizzle.core.snapshot import empty_snapshot
    from mizzle.kit.diff import diff

    class Accounts(Table, name="accounts"):
        id = integer().primary_key()
        name = text().not_null().unique()

    d = SQLiteDialect()
    snapshot = build_snapshot([Accounts], d)
    directory = MigrationsDir(tmp_path / "migrations", "sqlite")
    steps = diff(empty_snapshot("sqlite"), snapshot)
    initial = directory.write("create", d.render(steps), snapshot)
    uri = f"sqlite:///{tmp_path / 'accounts.db'}"
    async with await Database.connect(uri) as a, await Database.connect(uri) as b:
        done = await asyncio.gather(migrate(a, directory.root), migrate(b, directory.root))
        assert sorted(done) == [[], [initial.name]]
        await a.insert(Accounts).values(name="Ada")
        assert await b.select(Accounts.name).from_(Accounts) == [("Ada",)]


async def test_introspection() -> None:
    from mizzle import Constraint, check, gt, index

    class Parent(Table, name="p"):
        id = integer().primary_key()
        name = text().unique()

    class Child(Table, name="c"):
        id = integer().primary_key()
        owner = integer().references(lambda: Parent.id, on_delete="cascade")
        count = integer().default(2)
        plus = integer().generated_always_as(sql("count + 1"))

        @classmethod
        def config(cls) -> list[Constraint]:
            return [check("positive", gt(cls.count, 0)), index("by_owner").on(cls.owner)]

    tables = [Parent, Child]
    d = SQLiteDialect()
    async with await Database.connect("sqlite:///:memory:", schema=tables) as db:
        await create_all(db)
        async with db.driver.acquire() as conn:
            actual = await d.introspect(conn, ["main"])
        assert actual["tables"] == build_snapshot(tables, d)["tables"]


def test_sqlite_language(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    source = tmp_path / "app.mizzle"
    source.write_text("""table authors {
  id int @id
  active bool @default(true)
  born date?
  data json?
  body blob?
  since timestamptz?
}
table posts {
  id int @id
  user_id int -> authors.id
  title text
}
""")
    cli(tmp_path, "schema", "app.mizzle", "--out", "db/schema.py")
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    cli(tmp_path, "doctor")
    cli(tmp_path, "pull", "--out", "again.mizzle")
    cli(tmp_path, "schema", "again.mizzle", "--out", "db/schema.py")
    assert "No schema changes" in cli(tmp_path, "generate", "--sql")
    cli(tmp_path, "push", "--force", db="other.db")
    assert "up to date" in cli(tmp_path, "push", "--force", db="other.db")


def test_push_preserves_data_and_rolls_back(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    path = tmp_path / "db/schema.py"
    path.write_text("""from mizzle import Table
from mizzle.sqlite import integer,text
class Parent(Table,name="parent"):
    id=integer().primary_key()
    label=text().not_null()
class Child(Table,name="child"):
    id=integer().primary_key()
    owner=integer().references(lambda:Parent.id, on_delete="cascade")
""")
    cli(tmp_path, "push", "--force")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        conn.executescript("INSERT INTO parent VALUES (5,'Hi');INSERT INTO child VALUES(1,5);")
    path.write_text(
        path.read_text().replace("label=text()", "code=integer().default(3)\n    title=text()")
    )
    cli(tmp_path, "push", "--force", "--rename", "parent.label=title")
    path.write_text(
        path.read_text().replace(".default(3)", ".not_null()\n    bad=text().not_null()")
    )
    cli(tmp_path, "push", "--force", fails=True)
    with sqlite3.connect(tmp_path / "data.db") as conn:
        assert conn.execute("SELECT * FROM child").fetchall() == [(1, 5)]
        assert conn.execute("SELECT * FROM parent").fetchall() == [(5, 3, "Hi")]


@pytest.mark.parametrize(
    "definition",
    [
        "id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL",
        "id INTEGER, title TEXT NOT NULL, PRIMARY KEY(id AUTOINCREMENT)",
    ],
)
def test_pull_baseline_auto_increment(tmp_path: Path, definition: str) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        conn.executescript(f"""
          CREATE TABLE items({definition});
          CREATE UNIQUE INDEX title_u ON items(title) WHERE title IS NOT NULL;
          INSERT INTO items VALUES(1,'original'),(33,'removed');
          DELETE FROM items WHERE id=33;
        """)
    path = tmp_path / "db/schema.py"
    cli(tmp_path, "pull", "--update")
    cli(tmp_path, "migrate")
    cli(tmp_path, "doctor")
    assert "No schema changes" in cli(tmp_path, "generate", "--sql")
    path.write_text(
        path.read_text().replace(
            "title = text().not_null()", "title = text().not_null().default('untitled')"
        )
    )
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    cli(tmp_path, "migrate", db="fresh.db")
    cli(tmp_path, "doctor", db="fresh.db")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        assert conn.execute("INSERT INTO items DEFAULT VALUES RETURNING id").fetchone() == (34,)
        assert conn.execute("SELECT title FROM items WHERE id=1").fetchone() == ("original",)


def test_bad_migration_leaves_no_history(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    cli(tmp_path, "generate", "--custom", "--name", "broken")
    script = next((tmp_path / "migrations").glob("*broken/migration.sql"))
    script.write_text(
        "INSERT INTO users(email) VALUES('a'); INSERT INTO users(email) VALUES ('a');"
    )
    cli(tmp_path, "migrate", fails=True)
    with sqlite3.connect(tmp_path / "data.db") as conn:
        assert conn.execute("SELECT count(*) FROM users").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM __mizzle_migrations").fetchone() == (1,)


async def test_sqlite_table_options() -> None:
    import pytest

    from mizzle.core.errors import QueryError

    class Codes(Table, name="codes", storage={"without_rowid": True, "strict": True}):
        id = integer().primary_key()
        value = text()

    async with await Database.connect("sqlite:///:memory:", schema=[Codes]) as db:
        await create_all(db)
        with pytest.raises(QueryError):
            await db.insert(Codes).values(value="bad")
        await db.insert(Codes).values(id=1, value="ok")
        async with db.driver.acquire() as conn:
            live = await db.dialect.introspect(conn, ["main"])
        assert live["tables"] == build_snapshot([Codes], db.dialect)["tables"]


def test_sqlite_seed_squash(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    cli(tmp_path, "generate")
    path = tmp_path / "db/schema.py"
    path.write_text(
        path.read_text().replace(
            "name = text()", "name = text()\n    active = integer().default(0)"
        )
    )
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    cli(tmp_path, "status")
    cli(tmp_path, "squash")
    cli(tmp_path, "migrate")
    cli(tmp_path, "doctor")
    seeds = tmp_path / "seeds"
    seeds.mkdir()
    (seeds / "users.sql").write_text(
        "INSERT INTO users(email) VALUES('a;b'); INSERT INTO users(email) VALUES('c');"
    )
    cli(tmp_path, "seed")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        assert conn.execute("SELECT count(*) FROM users").fetchone() == (2,)


def test_sqlite_trigger_and_add_column(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    cli(tmp_path, "generate")
    cli(tmp_path, "generate", "--custom", "--name", "trigger")
    script = next((tmp_path / "migrations").glob("*trigger/migration.sql"))
    script.write_text("""CREATE TRIGGER set_name AFTER INSERT ON users BEGIN
        UPDATE users SET name = 'new;' WHERE id=NEW.id;
    END;""")
    cli(tmp_path, "migrate")
    path = tmp_path / "db/schema.py"
    path.write_text(path.read_text() + "    note = text()\n")
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        conn.execute("INSERT INTO users(email) VALUES('someone@example.org')")
        assert conn.execute("SELECT name FROM users").fetchone() == ("new;",)
    path.write_text(path.read_text().replace("note = text()", "note = text().default('changed')"))
    cli(tmp_path, "generate")
    assert "trigger" in cli(tmp_path, "migrate", fails=True)


def test_sqlite_foreign_key_check_rolls_back(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    cli(tmp_path, "generate", "--custom", "--name", "bad_fk")
    script = next((tmp_path / "migrations").glob("*bad_fk/migration.sql"))
    script.write_text(
        "CREATE TABLE child (user_id INTEGER REFERENCES users(id)); INSERT INTO child VALUES(5);"
    )
    assert "foreign key" in cli(tmp_path, "migrate", fails=True)
    with sqlite3.connect(tmp_path / "data.db") as conn:
        assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE name='child'").fetchone() == (
            0,
        )
        assert conn.execute("SELECT count(*) FROM __mizzle_migrations").fetchone() == (1,)


async def test_sqlite_lock_timeout_recovers(tmp_path: Path) -> None:
    import pytest

    from mizzle import MigrationLockTimeout

    url = f"sqlite:///{tmp_path / 'locking.db'}"
    async with await Database.connect(url) as first, await Database.connect(url) as second:
        async with first.transaction() as tx:
            await tx.execute(sql("CREATE TABLE pending(id INTEGER)"))
            with pytest.raises(MigrationLockTimeout):
                await migrate(second, tmp_path / "migrations", lock_timeout=0.04)
        assert await second.execute(sql("PRAGMA foreign_keys")) == [{"foreign_keys": 1}]
        assert await migrate(second, tmp_path / "migrations") == []


def test_sqlite_implicit_rowids_survive_rebuild(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    path = tmp_path / "db/schema.py"
    path.write_text("""from mizzle import Table
from mizzle.sqlite import text

class Log(Table,name="log"):
    message=text()
""")
    cli(tmp_path, "push", "--force")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("INSERT INTO log(rowid,message) VALUES(42,'event')")
    path.write_text(path.read_text().replace("message=text()", "message=text().not_null()"))
    cli(tmp_path, "push", "--force")
    with sqlite3.connect(tmp_path / "data.db") as db:
        assert db.execute("SELECT rowid FROM log").fetchone() == (42,)


def test_external_sqlite_types(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        conn.execute("""CREATE TABLE legacy(id INTEGER PRIMARY KEY, name VARCHAR(80),
                     amount DECIMAL(12,2), started DATETIME, payload JSON)""")
    cli(tmp_path, "pull", "--update")
    cli(tmp_path, "migrate")
    assert "No schema changes" in cli(tmp_path, "generate", "--sql")
    cli(tmp_path, "pull", "--out", "legacy.mizzle")
    cli(tmp_path, "format", "legacy.mizzle")
    cli(tmp_path, "schema", "legacy.mizzle", "--out", "db/schema.py")
    assert "No schema changes" in cli(tmp_path, "generate", "--sql")
    cli(tmp_path, "migrate", db="fresh.db")
    cli(tmp_path, "doctor", db="fresh.db")


def test_sqlite_migrate_refuses_to_discard_untracked_data(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    path = tmp_path / "db/schema.py"
    path.write_text(path.read_text().replace("name = text()", "name = text().default('user')"))
    cli(tmp_path, "generate")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        conn.execute("ALTER TABLE users ADD COLUMN notes TEXT")
        conn.execute("INSERT INTO users(email,notes) VALUES('me', 'keep')")
    assert "users" in cli(tmp_path, "migrate", fails=True)
    with sqlite3.connect(tmp_path / "data.db") as conn:
        assert conn.execute("SELECT notes FROM users").fetchall() == [("keep",)]
        assert conn.execute("SELECT count(*) FROM __mizzle_migrations").fetchone() == (1,)
        conn.execute("ALTER TABLE users DROP COLUMN notes")
        conn.execute("CREATE INDEX local_name ON users(name)")
    assert "users" in cli(tmp_path, "migrate", fails=True)
    with sqlite3.connect(tmp_path / "data.db") as conn:
        conn.execute("DROP INDEX local_name")
    cli(tmp_path, "migrate")


def test_sqlite_baseline_rejects_same_name_different_schema(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        conn.execute("CREATE TABLE people(id INTEGER PRIMARY KEY, email TEXT UNIQUE)")
    cli(tmp_path, "pull", "--update")
    with sqlite3.connect(tmp_path / "other.db") as conn:
        conn.execute("CREATE TABLE people(id INTEGER PRIMARY KEY, email TEXT)")
    assert "people" in cli(tmp_path, "migrate", db="other.db", fails=True)
    with sqlite3.connect(tmp_path / "other.db") as conn:
        assert not conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='__mizzle_migrations'"
        ).fetchall()


async def test_sqlite_index_name_containing_key_expression() -> None:
    async with await Database.connect("sqlite:///:memory:") as db:
        await db.execute(sql("CREATE TABLE things(x INTEGER)"))
        await db.execute(sql('CREATE INDEX "ix(x)" ON things(x) WHERE x>0'))
        async with db.driver.acquire() as conn:
            live = await db.dialect.introspect(conn, ["main"])
        assert live["tables"]["main.things"]["indexes"]["ix(x)"]["where"] == "x>0"


def test_sqlite_custom_migration_runs_cascades(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    cli(tmp_path, "generate")
    cli(tmp_path, "generate", "--custom", "--name", "transfer")
    script = next((tmp_path / "migrations").glob("*transfer/migration.sql"))
    script.write_text("""
        CREATE TABLE tokens(user_id INTEGER REFERENCES users(id) ON DELETE CASCADE);
        INSERT INTO users(id,email) VALUES(1, 'old');
        INSERT INTO tokens VALUES(1);
        DELETE FROM users WHERE id=1;
        INSERT INTO users(id,email) VALUES(1, 'new');
    """)
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        assert conn.execute("SELECT * FROM tokens").fetchall() == []


async def test_sqlite_migrate_preserves_connection_settings(tmp_path: Path) -> None:
    async with await Database.connect("sqlite:///:memory:") as db:
        await db.execute(sql("PRAGMA foreign_keys=OFF"))
        await migrate(db, tmp_path / "migrations")
        assert await db.execute(sql("PRAGMA foreign_keys")) == [{"foreign_keys": 0}]


def test_sqlite_pull_nullable_primary_keys(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        conn.executescript("""
        CREATE TABLE legacy(code TEXT PRIMARY KEY, title TEXT);
        CREATE TABLE labels(a TEXT, b INTEGER, PRIMARY KEY(a,b));
        INSERT INTO legacy VALUES (NULL,'hello');
        INSERT INTO labels VALUES (NULL,2);
        """)
    cli(tmp_path, "pull", "--update")
    assert "No schema changes" in cli(tmp_path, "generate", "--sql")
    cli(tmp_path, "pull", "--out", "nullable.mizzle")
    cli(tmp_path, "schema", "nullable.mizzle", "--out", "db/schema.py")
    assert "No schema changes" in cli(tmp_path, "generate", "--sql")


def test_sqlite_pull_resolves_identifier_case(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        conn.executescript("""
        CREATE TABLE People(ID INTEGER PRIMARY KEY, Name TEXT, UNIQUE(name));
        CREATE TABLE Notes(id INTEGER PRIMARY KEY, person INTEGER REFERENCES people(id));
        """)
    cli(tmp_path, "pull", "--update")
    assert "No schema changes" in cli(tmp_path, "generate", "--sql")
    cli(tmp_path, "migrate", db="fresh.db")
    cli(tmp_path, "doctor", db="fresh.db")


def test_sqlite_pull_refuses_lossy_constraints(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    model = tmp_path / "db/schema.py"
    before = model.read_text()
    for ddl in (
        "id INTEGER PRIMARY KEY DESC",
        "id INTEGER, UNIQUE(id COLLATE NOCASE)",
        "id INTEGER UNIQUE ON CONFLICT REPLACE",
        "id INTEGER CONSTRAINT chk CHECK(id<10) CONSTRAINT chk CHECK(id>0)",
    ):
        with sqlite3.connect(tmp_path / "data.db") as conn:
            conn.execute("DROP TABLE IF EXISTS external")
            conn.execute(f"CREATE TABLE external({ddl})")
        assert "external" in cli(tmp_path, "pull", "--update", fails=True)
        assert model.read_text() == before
        assert not (tmp_path / "migrations/meta/journal.json").exists()


def test_sqlite_case_only_table_rename(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    path = tmp_path / "db/schema.py"
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("INSERT INTO users(email) VALUES('Ada')")
    path.write_text(path.read_text().replace('name="users"', 'name="Users"'))
    cli(tmp_path, "generate", "--rename", "users=Users")
    cli(tmp_path, "migrate")
    cli(tmp_path, "doctor")
    with sqlite3.connect(tmp_path / "data.db") as db:
        assert db.execute("SELECT email FROM Users").fetchall() == [("Ada",)]


def test_sqlite_rebuild_can_change_hidden_rowid_alias(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    path = tmp_path / "db/schema.py"
    path.write_text("""from mizzle import Table
from mizzle.sqlite import text

class Logs(Table,name="logs"):
    rowid=text()
    oid=text()
""")
    cli(tmp_path, "push", "--force")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("INSERT INTO logs(_rowid_,rowid,oid) VALUES(42,'first','second')")
    path.write_text(path.read_text().replace("rowid=text()", "hidden=text('_rowid_')"))
    cli(tmp_path, "push", "--force", "--rename", "logs.rowid=_rowid_")
    with sqlite3.connect(tmp_path / "data.db") as db:
        assert db.execute("SELECT rowid,_rowid_,oid FROM logs").fetchone() == (
            42,
            "first",
            "second",
        )


def test_sqlite_pull_legacy_default_literals(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        conn.execute('''CREATE TABLE labels(
            name TEXT DEFAULT "O'Reilly ""Team""", state TEXT DEFAULT pending,
            label TEXT DEFAULT [display name], flag INTEGER DEFAULT true)''')
    cli(tmp_path, "pull", "--update")
    cli(tmp_path, "migrate", db="fresh.db")
    cli(tmp_path, "doctor", db="fresh.db")
    with sqlite3.connect(tmp_path / "fresh.db") as conn:
        assert conn.execute("INSERT INTO labels DEFAULT VALUES RETURNING *").fetchone() == (
            'O\'Reilly "Team"',
            "pending",
            "display name",
            1,
        )


def test_sqlite_custom_migration_with_bom_cannot_commit_early(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    cli(tmp_path, "generate")
    cli(tmp_path, "generate", "--custom", "--name", "early")
    script = next((tmp_path / "migrations").glob("*early/migration.sql"))
    script.write_text("\ufeffCOMMIT;\nINSERT INTO missing_table VALUES(1);")
    assert "COMMIT" in cli(tmp_path, "migrate", fails=True)
    with sqlite3.connect(tmp_path / "data.db") as db:
        assert db.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall() == []


async def test_sqlite_constraint_is_distinct_from_quoted_column_name() -> None:
    async with await Database.connect("sqlite:///:memory:") as db:
        await db.execute(sql('CREATE TABLE t("UNIQUE" TEXT, a TEXT, b TEXT, UNIQUE(a, b))'))
        async with db.driver.acquire() as conn:
            live = await db.dialect.introspect(conn, ["main"])
        [unique] = live["tables"]["main.t"]["uniques"].values()
        assert unique["columns"] == ["a", "b"]


async def test_sqlite_constraint_name_applies_only_to_next_constraint() -> None:
    async with await Database.connect("sqlite:///:memory:") as db:
        await db.execute(sql("CREATE TABLE t(a TEXT CONSTRAINT required NOT NULL UNIQUE)"))
        async with db.driver.acquire() as conn:
            live = await db.dialect.introspect(conn, ["main"])
        assert list(live["tables"]["main.t"]["uniques"]) == ["t_a_key"]


async def test_sqlite_deferral_is_per_foreign_key() -> None:
    async with await Database.connect("sqlite:///:memory:") as db:
        await db.execute(sql("CREATE TABLE parent(id INTEGER PRIMARY KEY)"))
        await db.execute(
            sql(
                "CREATE TABLE child(pid INTEGER CONSTRAINT fk1 REFERENCES parent(id) "
                "DEFERRABLE INITIALLY DEFERRED CONSTRAINT fk2 REFERENCES parent(id))"
            )
        )
        async with db.driver.acquire() as conn:
            live = await db.dialect.introspect(conn, ["main"])
        keys = live["tables"]["main.child"]["foreign_keys"]
        assert keys["fk1"].get("initially_deferred")
        assert not keys["fk2"].get("deferrable")


def test_sqlite_rowids_survive_adding_and_removing_integer_key(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    path = tmp_path / "db/schema.py"
    original = """from mizzle import Table
from mizzle.sqlite import integer, text
class Logs(Table,name="logs"):
    message=text()
"""
    path.write_text(original)
    cli(tmp_path, "push", "--force")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        conn.execute("INSERT INTO logs(rowid,message) VALUES(42,'event')")
    path.write_text(original + "    id=integer().primary_key()\n")
    cli(tmp_path, "push", "--force")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        assert conn.execute("SELECT id FROM logs").fetchone() == (42,)
    path.write_text(original)
    cli(tmp_path, "push", "--force", "--allow-data-loss")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        assert conn.execute("SELECT rowid FROM logs").fetchone() == (42,)


def test_sqlite_rebuild_cannot_assign_an_id_to_existing_null(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    path = tmp_path / "db/schema.py"
    path.write_text("""from mizzle import Table
from mizzle.sqlite import integer, text
class Items(Table,name="items"):
    label=text()
    id=integer()
""")
    cli(tmp_path, "push", "--force")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        conn.execute("INSERT INTO items(label) VALUES('old')")
    path.write_text(path.read_text().replace("id=integer()", "id=integer().primary_key()"))
    cli(tmp_path, "push", "--force", fails=True)
    with sqlite3.connect(tmp_path / "data.db") as conn:
        assert conn.execute("SELECT id FROM items").fetchone() == (None,)


@needs_json_arrow
async def test_sqlite_json_array_paths_in_check_constraints() -> None:
    from mizzle import CheckViolation, Constraint, check, eq, get_path_text
    from mizzle.sqlite import json

    class Tagged(Table, name="tagged"):
        data = json[object]()

        @classmethod
        def config(cls) -> list[Constraint]:
            return [check("first", eq(get_path_text(cls.data, ["tags", "0"]), "a"))]

    async with await Database.connect("sqlite:///:memory:", schema=[Tagged]) as db:
        await create_all(db)
        for tags in (["a"], {"0": "a"}):
            await db.insert(Tagged).values(data={"tags": tags})
        for tags in (["b"], {"0": "b"}):
            with pytest.raises(CheckViolation):
                await db.insert(Tagged).values(data={"tags": tags})


async def test_sqlite_extrema_in_generated_columns() -> None:
    from mizzle import greatest, least

    class Scores(Table, name="scores"):
        a = integer()
        b = integer()
        c = integer()
        high = integer().generated_always_as(greatest(a, b, c))
        low = integer().generated_always_as(least(a, b, c))

    async with await Database.connect("sqlite:///:memory:", schema=[Scores]) as db:
        await create_all(db)
        for values, expected in [
            ((None, 4, 9), (9, 4)),
            ((7, None, 1), (7, 1)),
            ((None, None, None), (None, None)),
        ]:
            a, b, c = values
            assert await db.insert(Scores).values(a=a, b=b, c=c).returning(
                Scores.high, Scores.low
            ) == [expected]


def test_squash_destination_conflict_keeps_original_history(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    cli(tmp_path, "generate")
    root = tmp_path / "migrations"
    conflict = root / "0001_squash"
    conflict.write_text("unrelated file")
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    cli(tmp_path, "squash", fails=True)
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
    cli(tmp_path, "migrate")
    cli(tmp_path, "doctor")


def test_check_rejects_duplicate_snapshot_ids(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    cli(tmp_path, "generate")
    cli(tmp_path, "generate", "--custom")
    first, second = sorted((tmp_path / "migrations").glob("*/snapshot.json"))
    second.write_bytes(first.read_bytes())
    assert "duplicate" in cli(tmp_path, "check", "--fix", fails=True)
    assert second.read_bytes() == first.read_bytes()
    data = json.loads(second.read_text())
    data["prev_id"] = data["id"]
    second.write_text(json.dumps(data))
    assert "duplicate" in cli(tmp_path, "check", fails=True)


@pytest.mark.parametrize("invalid", [{}, [], {"tables": None}, {"dialect": "postgresql"}])
def test_check_rejects_invalid_snapshot(tmp_path: Path, invalid: object) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    cli(tmp_path, "generate")
    path = next((tmp_path / "migrations").glob("*/snapshot.json"))
    if invalid:
        invalid = json.loads(path.read_text()) | invalid
    path.write_text(json.dumps(invalid))
    for args in [("check",), ("check", "--fix"), ("generate",)]:
        assert "snapshot.json" in cli(tmp_path, *args, fails=True)
    assert path.read_text() == json.dumps(invalid)


@pytest.mark.parametrize("template", [True, False])
def test_repair_preserves_custom_record_schema(tmp_path: Path, template: bool) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    cli(tmp_path, "generate")
    schema = tmp_path / "db/schema.py"
    schema.write_text(
        schema.read_text().replace("name = text()", "name = text()\n    age = integer()")
    )
    sql_text = "ALTER TABLE users ADD COLUMN age INTEGER;\nUPDATE users SET age=5;\n"
    (tmp_path / "seed.sql").write_text(sql_text)
    args = ["--template", "seed.sql"] if template else []
    cli(tmp_path, "generate", "--custom", "--record-schema", "--name", "backfill", *args)
    folder = tmp_path / "migrations"
    script = folder / "0002_backfill/migration.sql"
    if not template:
        script.write_text(script.read_text() + sql_text)
    (folder / "meta/journal.json").unlink()
    cli(tmp_path, "check", "--fix")
    assert "hand-written SQL" in cli(tmp_path, "squash", fails=True)
    assert sql_text in script.read_text()


@pytest.mark.parametrize("rename", [False, True])
def test_sqlite_migration_avoids_occupied_names(tmp_path: Path, rename: bool) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    path = tmp_path / "db/schema.py"
    prefix = "__mizzle_rename" if rename else "__mizzle_new"
    path.write_text(
        path.read_text()
        + f'''

class Other(Table, name="{prefix}_USERS"):
    id = integer().primary_key()
'''
    )
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("INSERT INTO users(email) VALUES ('ada')")
        db.execute(f"INSERT INTO {prefix}_users VALUES (5)")
    if rename:
        path.write_text(path.read_text().replace('name="users"', 'name="Users"'))
        cli(tmp_path, "generate", "--rename", "users=Users")
    else:
        path.write_text(path.read_text().replace("name = text()", "name = text().unique()"))
        cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    cli(tmp_path, "doctor")
    with sqlite3.connect(tmp_path / "data.db") as db:
        assert db.execute("SELECT email FROM users").fetchall() == [("ada",)]
        assert db.execute(f"SELECT id FROM {prefix}_users").fetchall() == [(5,)]


@pytest.mark.parametrize("command", ["seed", "migrate"])
def test_sqlite_directives_inside_quoted_names(tmp_path: Path, command: str) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    if command == "seed":
        script = tmp_path / "seeds" / "names.sql"
        script.parent.mkdir()
    else:
        cli(tmp_path, "generate", "--custom", "--name", "names")
        script = next((tmp_path / "migrations").glob("*names/migration.sql"))
    script.write_text(
        "CREATE TABLE names(`name\n-- mizzle:breakpoint\nend` TEXT, "
        "[other\n-- mizzle:no-transaction\nend] TEXT);\n"
        "-- mizzle:breakpoint\nINSERT INTO names VALUES ('ok', 'too');"
    )
    cli(tmp_path, command)
    with sqlite3.connect(tmp_path / "data.db") as conn:
        assert conn.execute("SELECT * FROM names").fetchall() == [("ok", "too")]


def test_sqlite_dry_run_rejects_nontransactional_migration(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    cli(tmp_path, "generate", "--custom", "--name", "bad")
    script = next((tmp_path / "migrations").glob("*bad/migration.sql"))
    script.write_text("-- mizzle:no-transaction\nCREATE TABLE bad(n);")
    assert "transactional" in cli(tmp_path, "migrate", "--dry-run", fails=True)


def test_pull_preserves_sqlite_columns_without_a_declared_type(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute(
            "CREATE TABLE items(id INTEGER PRIMARY KEY, untyped, value, "
            "required NOT NULL, data BLOB)"
        )
        db.execute("INSERT INTO items VALUES(1,NULL,'hello',42,x'ff')")
    cli(tmp_path, "pull", "--update")
    schema = tmp_path / "db/schema.py"
    assert "value = untyped()" in schema.read_text()
    assert "required = untyped().not_null()" in schema.read_text()
    assert "data = blob()" in schema.read_text()
    assert "up to date" in cli(tmp_path, "push", "--force")
    cli(tmp_path, "pull", "--out", "items.mizzle")
    cli(tmp_path, "schema", "items.mizzle", "--out", "db/schema.py")
    assert "No schema changes" in cli(tmp_path, "generate", "--sql")
    cli(tmp_path, "migrate", db="fresh.db")
    with sqlite3.connect(tmp_path / "fresh.db") as db:
        assert [(r[1], r[2], r[3]) for r in db.execute("PRAGMA table_info(items)")][1:] == [
            ("untyped", "", 0),
            ("value", "", 0),
            ("required", "", 1),
            ("data", "BLOB", 0),
        ]


def test_sqlite_expressions_with_surrounding_whitespace(tmp_path: Path) -> None:
    # SQLite and introspection trim these; the model's raw text must not look like drift.
    cli(tmp_path, "init", "--dialect", "sqlite")
    path = tmp_path / "db/schema.py"
    path.write_text('''from typing import override
from mizzle import Constraint, Table, check, index, sql
from mizzle.sqlite import integer, text
class T(Table, name="t"):
    id = integer().primary_key()
    price = integer()
    s = text().default(sql("""
        'draft'
    """))
    twice = integer().generated_always_as(sql("  price * 2  "))
    n = text()
    @classmethod
    @override
    def config(cls) -> list[Constraint]:
        return [
            check("t_price", sql("""
                price > 0
            """)),
            index("t_cheap").on(cls.price).where(sql("  price < 10  ")),
        ]
''')
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    assert "up to date" in cli(tmp_path, "push", "--dry-run")
    assert "No schema changes" in cli(tmp_path, "generate", "--sql")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("INSERT INTO t(price) VALUES (5)")
    path.write_text(path.read_text().replace("n = text()", 'n = text().default("x")'))
    assert "rebuild_table_t" in cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    assert "up to date" in cli(tmp_path, "push", "--dry-run")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("INSERT INTO t(price) VALUES (6)")
        assert db.execute("SELECT price, s, twice, n FROM t").fetchall() == [
            (5, "draft", 10, None),
            (6, "draft", 12, "x"),
        ]


@pytest.mark.parametrize(
    "dependent",
    [
        "CREATE VIEW v AS SELECT name FROM parent",
        "CREATE TRIGGER tg AFTER INSERT ON log BEGIN UPDATE parent SET name = new.msg; END",
    ],
)
def test_sqlite_rebuild_keeps_dependent_views_and_triggers(tmp_path: Path, dependent: str) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    path = tmp_path / "db/schema.py"
    path.write_text("""from mizzle import Table
from mizzle.sqlite import integer, text
class Parent(Table, name="parent"):
    id = integer().primary_key()
    name = text()
class Log(Table, name="log"):
    id = integer().primary_key()
    msg = text()
""")
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("INSERT INTO parent VALUES (1, 'a')")
        db.execute(dependent)
    path.write_text(
        path.read_text().replace("    name = text()", '    name = text().default("x")', 1)
    )
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as db:
        assert db.execute("PRAGMA legacy_alter_table").fetchone() == (0,)
        if "VIEW" in dependent:
            assert db.execute("SELECT * FROM v").fetchall() == [("a",)]
        else:
            db.execute("INSERT INTO log(msg) VALUES ('b')")
            assert db.execute("SELECT name FROM parent").fetchall() == [("b",)]
        assert db.execute("SELECT dflt_value FROM pragma_table_info('parent')").fetchall() == [
            (None,),
            ("'x'",),
        ]


def test_sqlite_generate_gives_no_postgres_lock_advice(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    cli(tmp_path, "generate")
    path = tmp_path / "db/schema.py"
    path.write_text(
        path.read_text().replace(
            "from mizzle import Table, sql", "from mizzle import Table, index, sql"
        )
        + "    @classmethod\n    def config(cls):\n"
        + "        return [index('users_name').on(cls.name)]\n"
    )
    output = cli(tmp_path, "generate")
    assert "create_index_users_name" in output
    assert "CONCURRENTLY" not in output


def test_sqlite_language_now_default(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    (tmp_path / "app.mizzle").write_text("""table events {
  id         int        @id
  created_at timestamp  @default(now())
}
""")
    cli(tmp_path, "schema", "app.mizzle", "--out", "db/schema.py")
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("INSERT INTO events(id) VALUES (1)")
        assert db.execute("SELECT created_at IS NOT NULL FROM events").fetchone() == (1,)


def test_sqlite_virtual_tables_are_skipped(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("CREATE VIRTUAL TABLE docs USING fts5(body)")
        db.execute("CREATE VIRTUAL TABLE boxes USING rtree(id, minx, maxx)")
        # A user table whose name starts like a shadow table is still a user table.
        db.execute("CREATE TABLE docs_notes (id INTEGER PRIMARY KEY)")
    cli(tmp_path, "pull", "--out", "check.py")
    assert "docs_notes" in (tmp_path / "check.py").read_text()
    (tmp_path / "check.py").unlink()
    db_drop = sqlite3.connect(tmp_path / "data.db")
    db_drop.execute("DROP TABLE docs_notes")
    db_drop.commit()
    db_drop.close()
    assert "up to date" in cli(tmp_path, "push", "--force")
    cli(tmp_path, "doctor")
    output = cli(tmp_path, "pull", "--out", "pulled.py")
    assert "virtual table docs" in output
    pulled = (tmp_path / "pulled.py").read_text()
    assert "users" in pulled
    assert "docs" not in pulled
    assert "boxes" not in pulled


def test_sqlite_trailing_comment_in_expressions(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    path = tmp_path / "db/schema.py"
    path.write_text("""from typing import override
from mizzle import Constraint, Table, check, index, sql
from mizzle.sqlite import integer, text
class T(Table, name="t"):
    id = integer().primary_key()
    a = integer().default(sql("1 -- one"))
    twice = integer().generated_always_as(sql("a * 2 -- twice"))
    n = text()
    @classmethod
    @override
    def config(cls) -> list[Constraint]:
        return [
            check("t_a", sql("a > 0 -- positive")),
            index("t_big").on(cls.a).where(sql("a > 5 -- big")),
        ]
""")
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    assert "up to date" in cli(tmp_path, "push", "--dry-run")
    assert "No schema changes" in cli(tmp_path, "generate", "--sql")
    path.write_text(path.read_text().replace("n = text()", 'n = text().default("x")'))
    assert "rebuild_table_t" in cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    assert "No schema changes" in cli(tmp_path, "generate", "--sql")
    cli(tmp_path, "migrate", db="fresh.db")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("INSERT INTO t(id) VALUES (1)")
        assert db.execute("SELECT a, twice, n FROM t").fetchall() == [(1, 2, "x")]
    # A pulled baseline keeps the comment, and runs on an empty database.
    with sqlite3.connect(tmp_path / "pulled.db") as db:
        db.execute(
            "CREATE TABLE p(id INTEGER PRIMARY KEY, q INTEGER DEFAULT (1 -- one\n),"
            " CHECK (q > 0 -- positive\n))"
        )
    pulled = tmp_path / "pulled"
    pulled.mkdir()
    cli(pulled, "init", "--dialect", "sqlite")
    (tmp_path / "pulled.db").rename(pulled / "data.db")
    cli(pulled, "pull", "--update")
    assert "No schema changes" in cli(pulled, "generate", "--sql")
    cli(pulled, "migrate", db="fresh.db")
    with sqlite3.connect(pulled / "fresh.db") as db:
        db.execute("INSERT INTO p(id) VALUES (1)")
        assert db.execute("SELECT q FROM p").fetchall() == [(1,)]


@pytest.mark.parametrize(
    "dependent",
    [
        "CREATE VIEW v AS SELECT name FROM parent",
        "CREATE TRIGGER tg AFTER INSERT ON log BEGIN UPDATE parent SET name = new.msg; END",
    ],
)
def test_sqlite_rebuild_refuses_to_break_views_and_triggers(tmp_path: Path, dependent: str) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    path = tmp_path / "db/schema.py"
    path.write_text("""from mizzle import Table
from mizzle.sqlite import integer, text
class Parent(Table, name="parent"):
    id = integer().primary_key()
    name = text()
class Log(Table, name="log"):
    id = integer().primary_key()
    msg = text()
""")
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("INSERT INTO parent VALUES (1, 'a')")
        db.execute(dependent)
    path.write_text(path.read_text().replace("    name = text()\n", "", 1))
    cli(tmp_path, "generate", "--allow-data-loss")
    output = cli(tmp_path, "migrate", fails=True)
    kind, name = ("view", "v") if "VIEW" in dependent else ("trigger", "tg")
    assert f"{kind} {name}" in output, output
    assert "custom migration" in output, output
    with sqlite3.connect(tmp_path / "data.db") as db:
        assert db.execute("PRAGMA legacy_alter_table").fetchone() == (0,)
        assert db.execute("SELECT id, name FROM parent").fetchall() == [(1, "a")]
        db.execute("ALTER TABLE log RENAME TO log2")


def test_sqlite_language_now_default_on_date(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    (tmp_path / "app.mizzle").write_text("""table events {
  id   int   @id
  day  date  @default(now())
}
""")
    cli(tmp_path, "schema", "app.mizzle", "--out", "db/schema.py")
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("INSERT INTO events(id) VALUES (1)")
        [(day,)] = db.execute("SELECT day FROM events").fetchall()
    assert len(day) == 10, day  # YYYY-MM-DD, as date() stores and reads it


INDEXED = """from typing import override
from mizzle import Constraint, Table, and_, check, desc, index, sql, unique_index
from mizzle.sqlite import integer, text
class T(Table, name="t"):
    id = integer().primary_key()
    s = text()
    n = text()
    @classmethod
    @override
    def config(cls) -> list[Constraint]:
        return [KEYS]
"""


@pytest.mark.parametrize(
    "keys",
    [
        """index("ix").on(sql("replace(s, '--', '')"))""",
        """index("ix").on(sql(" lower(s) -- fold"))""",
        """index("ix").on(sql("s -- plain"), cls.n)""",
        """index("ix").on(sql("S"))""",
    ],
)
def test_sqlite_index_expression_settles(tmp_path: Path, keys: str) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    (tmp_path / "db/schema.py").write_text(INDEXED.replace("KEYS", keys))
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    assert "up to date" in cli(tmp_path, "push", "--dry-run")
    cli(tmp_path, "doctor")
    assert "No schema changes" in cli(tmp_path, "generate", "--sql")


def test_sqlite_comment_does_not_swallow_what_follows(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    keys = """
            unique_index("ix").on(sql("lower(s) -- fold"), cls.n),
            index("down").on(desc(sql("lower(s) -- fold"))),
            check("c", and_(sql("s <> '' -- some"), sql("n <> ''"))),
        """
    (tmp_path / "db/schema.py").write_text(INDEXED.replace("KEYS", keys))
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    assert "up to date" in cli(tmp_path, "push", "--dry-run")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("INSERT INTO t(s, n) VALUES ('a', '1')")
        db.execute("INSERT INTO t(s, n) VALUES ('A', '2')")
        with pytest.raises(sqlite3.IntegrityError, match="'ix'"):
            db.execute("INSERT INTO t(s, n) VALUES ('A', '1')")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            db.execute("INSERT INTO t(s, n) VALUES ('b', '')")
        assert db.execute("""SELECT "desc" FROM pragma_index_xinfo('down')""").fetchone() == (1,)


PARENT_LOG = """from mizzle import Table
from mizzle.sqlite import integer, text
class Parent(Table, name="parent"):
    id = integer().primary_key()
    name = text()
class Log(Table, name="log"):
    id = integer().primary_key()
    msg = text()
"""


def parent_log(root: Path, *ddl: str) -> Path:
    cli(root, "init", "--dialect", "sqlite")
    path = root / "db/schema.py"
    path.write_text(PARENT_LOG)
    cli(root, "generate")
    cli(root, "migrate")
    with sqlite3.connect(root / "data.db") as db:
        db.create_function("slugify", 1, str)
        db.create_collation("nat", lambda a, b: (a > b) - (a < b))
        db.execute("INSERT INTO parent VALUES (1, 'Ada')")
        for statement in ddl:
            db.execute(statement)
    return path


@pytest.mark.parametrize("rename", [False, True])
@pytest.mark.parametrize(
    "dependents",
    [
        ['CREATE VIEW dep AS SELECT "id", "name" FROM parent'],
        [
            # Fires with dep, and fails here: it must not hide dep.
            "CREATE TRIGGER other AFTER INSERT ON log BEGIN SELECT slugify(new.msg); END",
            "CREATE TRIGGER dep AFTER INSERT ON log BEGIN "
            'UPDATE log SET msg = (SELECT "name" FROM parent); END',
        ],
    ],
)
async def test_sqlite_rebuild_checks_double_quoted_names(
    tmp_path: Path, dependents: list[str], rename: bool
) -> None:
    path = parent_log(tmp_path, *dependents)
    if rename:
        path.write_text(PARENT_LOG.replace("name = text()", "nickname = text()"))
        cli(tmp_path, "generate", "--rename", "parent.name=nickname")
    else:
        path.write_text(PARENT_LOG.replace("    name = text()\n", ""))
        cli(tmp_path, "generate", "--allow-data-loss")
    async with await Database.connect(f"sqlite:///{tmp_path / 'data.db'}") as db:
        with pytest.raises(MigrationError, match=r'dep no longer works.*"?name\b'):
            await migrate(db, tmp_path / "migrations")
        # The connection reads double-quoted strings as it did before.
        assert len(await db.execute(sql("""SELECT "zz" FROM parent"""))) == 1
        kept = await db.execute(
            sql("SELECT sql FROM sqlite_schema WHERE type IN ('view', 'trigger') ORDER BY rowid")
        )
        assert [row["sql"] for row in kept] == dependents


def test_sqlite_rebuild_ignores_dependents_that_already_failed(tmp_path: Path) -> None:
    path = parent_log(
        tmp_path,
        "CREATE VIEW func AS SELECT slugify(msg) FROM log",
        "CREATE VIEW coll AS SELECT msg FROM log ORDER BY msg COLLATE nat",
        "CREATE VIEW broken AS SELECT * FROM gone",
        "CREATE TRIGGER func_trigger AFTER INSERT ON log BEGIN SELECT slugify(new.msg); END",
        "CREATE TRIGGER on_broken INSTEAD OF UPDATE ON broken BEGIN SELECT 1; END",
        """CREATE VIEW literal AS SELECT id, "text" FROM parent""",
    )
    path.write_text(PARENT_LOG.replace("name = text()", "name = text().default('x')"))
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    # reset replays the rebuild before the migration that adds what the view reads.
    path.write_text(path.read_text() + "    extra = text()\n")
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("CREATE VIEW later AS SELECT extra FROM log")
    cli(tmp_path, "reset", "--force", "--database", "data.db")


def test_sqlite_shadow_tables_of_an_unloaded_module(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("CREATE VIRTUAL TABLE docs USING fts5(body)")
        db.execute("CREATE VIRTUAL TABLE notes USING fts5(body)")
        db.execute("CREATE TABLE notes_mine (id INTEGER PRIMARY KEY)")
        db.execute("PRAGMA writable_schema = ON")
        db.execute("UPDATE sqlite_schema SET sql = replace(sql, 'fts5', 'vec0') WHERE name='docs'")
    output = cli(tmp_path, "push", "--dry-run")
    assert "docs" not in output
    assert "notes_mine" in output


def test_sqlite_external_content_table_named_like_a_shadow_table(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    (tmp_path / "db/schema.py").write_text("""from mizzle import Table
from mizzle.sqlite import integer, text
class Content(Table, name="page_content"):
    id = integer().primary_key()
    body = text()
""")
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute(
            "CREATE VIRTUAL TABLE page USING fts5(body, content='page_content', content_rowid='id')"
        )
        db.execute("CREATE VIRTUAL TABLE own USING fts5(body)")
        db.execute("CREATE VIRTUAL TABLE two USING fts5(body, content='own_content')")
    cli(tmp_path, "doctor")
    assert "up to date" in cli(tmp_path, "push", "--force")


def test_sqlite_unique_that_repeats_the_primary_key(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    (tmp_path / "db/schema.py").unlink()
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute(
            "CREATE TABLE users (id INTEGER NOT NULL UNIQUE, name TEXT,"
            " PRIMARY KEY(id AUTOINCREMENT))"
        )
        db.execute("CREATE INDEX folded ON users ( lower(name) )")
        db.execute("CREATE TRIGGER g AFTER INSERT ON users BEGIN SELECT 1; END")
    cli(tmp_path, "pull")
    # A baseline that an older version pulled has the constraint and the spaces.
    [path] = (tmp_path / "migrations").glob("0001*/snapshot.json")
    snapshot = json.loads(path.read_text())
    table = snapshot["tables"]["main.users"]
    table["uniques"] = {"users_id_key": {"name": "users_id_key", "columns": ["id"]}}
    table["indexes"]["folded"]["expression"] = " lower(name) "
    path.write_text(json.dumps(snapshot))
    cli(tmp_path, "migrate")
    assert "No schema changes" in cli(tmp_path, "generate", "--sql")
    assert "up to date" in cli(tmp_path, "push", "--force")


def test_sqlite_migrate_with_older_orphan_rows(tmp_path: Path) -> None:
    cli(tmp_path, "init", "--dialect", "sqlite")
    path = tmp_path / "db/schema.py"
    path.write_text("""from mizzle import Table
from mizzle.sqlite import integer, text
class Parent(Table, name="parent"):
    id = integer().primary_key()
class Child(Table, name="child"):
    id = integer().primary_key()
    parent = integer().references(lambda: Parent.id)
    other = integer()
""")
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("INSERT INTO child VALUES (1, 99, 98)")
        # A foreign key without a unique parent key: foreign_key_check itself fails.
        db.execute("CREATE TABLE plain (x)")
        db.execute("CREATE TABLE mismatch (x REFERENCES plain(x))")
        db.execute("INSERT INTO mismatch VALUES (1)")
    assert "up to date" in cli(tmp_path, "migrate")
    path.write_text(path.read_text().replace('"child"', '"kid"') + "    note = text()\n")
    cli(tmp_path, "generate", "--rename", "child=kid")
    cli(tmp_path, "migrate")
    # The same row, broken by another column.
    path.write_text(
        path.read_text()
        .replace(".references(lambda: Parent.id)", "")
        .replace("other = integer()", "other = integer().references(lambda: Parent.id)")
    )
    cli(tmp_path, "generate")
    output = cli(tmp_path, "migrate", fails=True)
    assert "kid has rows that refer to no row of parent" in output


def test_schema_uses_the_config_casing(tmp_path: Path) -> None:
    # L1: under casing = "snake_case" the column createdAt was made as created_at.
    (tmp_path / "app.mizzle").write_text("table t {\n  id serial @id\n  createdAt text\n}\n")
    settings = 'schema = "app"\ndialect = "sqlite"\ncasing = "snake_case"\n'
    (tmp_path / "mizzle.toml").write_text(settings)
    for extra in ([], ["--dialect", "sqlite"]):
        cli(tmp_path, "schema", *extra, "app.mizzle")
        assert "createdAt = text(name='createdAt')" in (tmp_path / "app.py").read_text()
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(t)")]
    assert columns == ["id", "createdAt"]
    # The same names as pull straight to Python, also from [tool.mizzle] or --config.
    cli(tmp_path, "pull", "--out", "direct.py")
    assert "createdAt = text(name='createdAt')" in (tmp_path / "direct.py").read_text()
    (tmp_path / "mizzle.toml").rename(tmp_path / "other.toml")
    cli(tmp_path, "--config", "other.toml", "schema", "app.mizzle")
    assert "name='createdAt'" in (tmp_path / "app.py").read_text()
    cli(tmp_path, "schema", "app.mizzle")  # no config: no casing
    assert "createdAt = text()" in (tmp_path / "app.py").read_text()


@pytest.mark.parametrize("sep", ["\r\n", "\r"])
def test_format_writes_one_line_ending(tmp_path: Path, sep: str) -> None:
    # L10: a CRLF file was "unchanged", and --check passed.
    path = tmp_path / "app.mizzle"
    text = "table t {\n  id integer @id // note\n}\n"
    path.write_bytes(text.replace("\n", sep).encode())
    assert "Would format" in cli(tmp_path, "format", "--check", "app.mizzle", fails=True)
    assert "Formatted" in cli(tmp_path, "format", "app.mizzle")
    assert path.read_bytes() == text.encode()
    assert not cli(tmp_path, "format", "--check", "app.mizzle")
    path.write_bytes(b"\xef\xbb\xbf" + text.encode())
    cli(tmp_path, "format", "app.mizzle")
    assert path.read_bytes() == text.encode()


HEADER = "from mizzle import *\nfrom mizzle.sqlite import *\n"


def rows(root: Path, *statements: str) -> list[tuple[object, ...]]:
    """Run statements on the project's database, and return the rows of the last one."""
    conn = sqlite3.connect(root / "data.db", isolation_level=None)
    try:
        return [conn.execute(statement).fetchall() for statement in statements][-1]
    finally:
        conn.close()


def start(root: Path, schema: str) -> None:
    cli(root, "init", "--dialect", "sqlite")
    (root / "db/schema.py").write_text(HEADER + schema)
    cli(root, "generate")
    cli(root, "migrate")


def change(root: Path, schema: str, *flags: str, fails: bool = False) -> str:
    (root / "db/schema.py").write_text(HEADER + schema)
    cli(root, "generate", "--allow-data-loss", *flags)
    return cli(root, "migrate", fails=fails)


def custom_migration(root: Path, text: str, *, fails: bool = False) -> str:
    cli(root, "generate", "--custom", "--name", "custom")
    script = max((root / "migrations").glob("*_custom*/migration.sql"))
    script.write_text(text)
    return cli(root, "migrate", fails=fails)


REBUILD = """
CREATE TABLE p2(id INTEGER PRIMARY KEY, n TEXT);
INSERT INTO p2 SELECT * FROM p;
DROP TABLE p;
ALTER TABLE p2 RENAME TO p;
"""
FAMILY = """
CREATE TABLE p(id INTEGER PRIMARY KEY, n TEXT);
CREATE TABLE c(id INTEGER PRIMARY KEY, pid INTEGER REFERENCES p(id) ON DELETE CASCADE);
INSERT INTO p VALUES(1, 'a'), (2, 'b');
INSERT INTO c VALUES(1, 1), (2, 2);
"""


async def run_sql(db: Database, text: str, *, custom: bool = True) -> None:
    async with db.driver.acquire() as conn, migration_lock(conn, db.dialect, 5):
        await apply_statements(conn, [Statement(text)], custom=custom)


@pytest.mark.parametrize(
    ("off", "honoured"),
    [
        ("PRAGMA foreign_keys=OFF", True),
        ("pragma Main . Foreign_Keys ( 0 )", True),
        ("/* a */ PRAGMA -- b\n \"foreign_keys\" = 'off'", True),
        ("PRAGMA [main].[foreign_keys] = no", True),
        ("PRAGMA foreign_keys = False", True),
        ("PRAGMA foreign_keys", False),
        ("PRAGMA foreign_keys = 2", False),
        ("PRAGMA foreign_keys=OFF; PRAGMA foreign_keys=yes", False),
    ],
)
async def test_sqlite_custom_rebuild_turns_foreign_keys_off(off: str, honoured: bool) -> None:
    async with await Database.connect("sqlite:///:memory:") as db:
        await run_sql(db, FAMILY)
        await run_sql(db, f"{off};{REBUILD}PRAGMA foreign_keys=ON; DELETE FROM p WHERE id=2;")
        left = await db.execute(sql("SELECT id FROM c"))
        assert left == ([{"id": 1}] if honoured else [])  # the cascade works after ON
        # The setting ends with the file: the next one cascades again.
        await run_sql(db, "PRAGMA foreign_keys=OFF")
        await run_sql(db, "DELETE FROM p")
        assert await db.execute(sql("SELECT id FROM c")) == []
        assert await db.execute(sql("PRAGMA foreign_keys")) == [{"foreign_keys": 1}]


async def test_sqlite_custom_rebuild_checks_new_foreign_key_problems() -> None:
    async with await Database.connect("sqlite:///:memory:") as db:
        await run_sql(db, FAMILY)
        await db.execute(sql("PRAGMA foreign_keys=OFF"))
        await db.execute(sql("INSERT INTO c VALUES(9, 99)"))
        await db.execute(sql("PRAGMA foreign_keys=ON"))
        await run_sql(db, f"PRAGMA foreign_keys=OFF;{REBUILD}")  # row 9 is not its problem
        count = sql("SELECT count(*) AS n FROM c JOIN p ON p.id = c.pid")
        assert await db.execute(count) == [{"n": 2}]
        with pytest.raises(MigrationError, match="c has rows that refer to no row of p"):
            await run_sql(db, f"PRAGMA foreign_keys=OFF; DELETE FROM p WHERE id=1;{REBUILD}")
        assert await db.execute(count) == [{"n": 2}]
        # Seeds run without the lock and its check.
        async with db.driver.acquire() as conn:
            seed = Statement("PRAGMA foreign_keys=OFF; INSERT INTO c VALUES(3, 77)")
            with pytest.raises(MigrationError, match="c has rows"):
                await apply_statements(conn, [seed])
        # A generated migration never cascades, even with a PRAGMA added by hand.
        await run_sql(db, f"PRAGMA foreign_keys=ON;{REBUILD}", custom=False)
        assert await db.execute(count) == [{"n": 2}]


async def test_sqlite_migration_warns_about_ignored_pragmas(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with await Database.connect("sqlite:///:memory:") as db:
        with caplog.at_level(logging.WARNING, "mizzle"):
            await run_sql(db, "PRAGMA user_version=3; PRAGMA journal_mode; PRAGMA cache_size=9")
            assert not caplog.records
            await run_sql(db, "PRAGMA main.Page_Size(8192); PRAGMA journal_mode = DELETE")
    assert [r.getMessage().split()[2] for r in caplog.records] == ["page_size", "journal_mode"]


def test_sqlite_errors_name_the_cause(tmp_path: Path) -> None:
    schema = """class A(Table, name="{0}"):
    id = integer().primary_key()
    x = text()
"""
    start(tmp_path, schema.format("a"))
    rows(tmp_path, "CREATE VIEW good AS SELECT x FROM a", 'CREATE VIEW "b d" AS SELECT * FROM z')
    output = change(tmp_path, schema.format("a2"), "--rename", "a=a2", fails=True)
    assert "because of the view b d (error in view b d: no such table: main.z)" in output
    assert output.count("no such table") == 1
    rows(tmp_path, 'DROP VIEW "b d"', "INSERT INTO a VALUES(1, 'v')")
    cli(tmp_path, "migrate")
    assert rows(tmp_path, "SELECT x FROM good") == [("v",)]

    output = custom_migration(tmp_path, "INSERT INTO nope VALUES(1);", fails=True)
    assert "SQLite: no such table: nope" in output
    rows(tmp_path, "DROP VIEW good")
    for script, reason in (
        (
            "CREATE TABLE t(c NOT NULL); INSERT INTO t VALUES(NULL);",
            "NOT NULL constraint failed: t.c",
        ),
        ("PRAGMA synchronous=OFF;", "Safety level may not be changed inside a transaction"),
    ):
        next((tmp_path / "migrations").glob("*_custom/migration.sql")).write_text(script)
        assert reason in cli(tmp_path, "migrate", fails=True)
        assert reason in cli(tmp_path, "reset", "--force", "--database", "data.db", fails=True)


# from, to, stored value, the value after the change (None: refused)
TYPE_CHANGES: list[tuple[str, str, object, object]] = [
    ("text()", "integer()", "5", 5),
    ("text()", "integer()", "abc", None),
    ("text()", "integer()", "9223372036854775808", None),
    ("real()", "integer()", 2.0, 2),
    ("real()", "integer()", 1.5, None),
    ("text()", "real()", "1.5", 1.5),
    ("text()", "real()", "1e999", None),
    ("text()", "boolean()", " True", 1),
    ("text()", "boolean()", "off", 0),
    ("text()", "boolean()", "maybe", None),
    ("integer()", "boolean()", 1, 1),
    ("integer()", "boolean()", 3, None),
    ("boolean()", "text()", 1, "true"),
    ("boolean()", "json[object]()", 0, "false"),
    ("text()", "json[object]()", '{"a": 1}', '{"a": 1}'),
    ("text()", "json[object]()", "plain", None),
    ("text()", "blob()", "abc", b"abc"),
    ("integer()", "blob()", 7, None),
    ("blob()", "text()", b"abc", None),
    ("integer()", "text()", 7, "7"),
    ("timestamp()", "date()", "2024-01-02 10:00:00.000001", "2024-01-02"),
    ("text()", "date()", "2024-01-02T10:00:00Z", "2024-01-02"),
    ("text()", "date()", "2024-02-30", None),
    ("text()", "date()", "2024-01-02 later", None),
    ("text()", "date()", "now", None),
    ("integer()", "date()", 20240102, None),
    ("date()", "timestamp()", "2024-01-02", "2024-01-02 00:00:00"),
    ("text()", "timestamp()", "2024-01-02T10:00:00.000Z", "2024-01-02 10:00:00"),
    ("text()", "timestamp()", "2024-01-02 10:00:59.9996", "2024-01-02 10:00:59.999600"),
    ("text()", "timestamp()", "2024-01-02 10:00", "2024-01-02 10:00:00"),
    ("text()", "timestamp(tz=True)", "2024-01-02 10:00:00+05:00", None),
    ("integer()", "timestamp()", 1712101512, None),
    ("timestamp()", "timestamp(tz=True)", "2024-01-02 10:00:00", "2024-01-02 10:00:00"),
    ("text()", "custom('MONEY')", "abc", "abc"),
    ("text()", "date()", "2024-12-31 24:00:00+00:00", "2025-01-01"),  # SQLite 3.37: the day before
    ("text()", "date()", "2024-12-31\0x", None),  # SQLite's functions stop at a NUL
    ("text()", "timestamp()", "2024-12-31 10:00:00\0x", None),
    ("text()", "timestamp()", "2024-12-31 10:00:00.5\0x", None),
    ("text()", "json[object]()", "[1]\0x", None),
]


@pytest.mark.parametrize(("before", "after", "stored", "expected"), TYPE_CHANGES)
def test_sqlite_type_change_converts_or_refuses(
    before: str, after: str, stored: object, expected: object
) -> None:
    """The generated SQL runs here without mizzle's functions, as in the sqlite3 shell."""
    import mizzle.sqlite as lib
    from mizzle.kit.diff import diff

    dialect = SQLiteDialect()

    def snapshot(kind: str) -> Snapshot:
        body: dict[str, object] = {
            "id": integer().primary_key(),
            "it's": eval(kind, dict(vars(lib))),
        }
        return build_snapshot(
            [new_class("T", (Table,), {"name": "t"}, lambda ns: ns.update(body))], dialect
        )

    old, new = snapshot(before), snapshot(after)
    conn = sqlite3.connect(":memory:", isolation_level=None)
    for table in dialect.render(diff(empty_snapshot("sqlite"), old)):
        conn.execute(table.sql)
    conn.execute("INSERT INTO t VALUES(1, ?), (2, NULL)", [stored])
    script = ";\n".join(s.sql for s in dialect.render(diff(old, new))) + ";"
    if expected is None:
        with pytest.raises(sqlite3.IntegrityError, match=r"^t\.it's: a value does not fit "):
            conn.executescript(script)
    else:
        conn.executescript(script)
        assert conn.execute("SELECT * FROM t").fetchall() == [(1, expected), (2, None)]
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger'").fetchall()
    conn.close()


def test_sqlite_type_change_error_names_the_column(tmp_path: Path) -> None:
    schema = """class A(Table, name="a"):
    id = {}
    x = {}
"""
    start(tmp_path, schema.format("text().primary_key()", "text()"))
    rows(tmp_path, "INSERT INTO a VALUES('1', 'secret')")
    output = change(tmp_path, schema.format("text().primary_key()", "integer()"), fails=True)
    assert "error: a.x: a value does not fit INTEGER. Change the values" in output
    assert "secret" not in output
    assert rows(tmp_path, "SELECT * FROM a") == [("1", "secret")]
    rows(tmp_path, "UPDATE a SET x='5'")
    cli(tmp_path, "migrate")
    assert rows(tmp_path, "SELECT * FROM a") == [("1", 5)]
    rows(tmp_path, "INSERT INTO a VALUES('k', 6)")
    output = change(tmp_path, schema.format("integer().primary_key()", "integer()"), fails=True)
    assert "datatype mismatch. Change the values" in output


P = """class P(Table, name="p"):
    id = serial().primary_key()
    n = text(){}
    up = integer().references(lambda: P.id, on_delete="cascade")
"""
C = """class C(Table, name="c"):
    id = integer().primary_key()
    n = text(){}
    pid = integer().references(lambda: P.id, on_delete="cascade")
"""


@pytest.mark.parametrize("child", ["", ".not_null()"])
def test_sqlite_rebuild_keeps_children_and_counter(tmp_path: Path, child: str) -> None:
    start(
        tmp_path,
        P.format("")
        + C.format("")
        + "class E(Table, name='e'):\n    id = serial().primary_key()\n    n = text()\n",
    )
    rows(
        tmp_path,
        "INSERT INTO p VALUES(1, 'a', NULL), (2, 'b', 1), (3, 'c', 3)",
        "INSERT INTO c VALUES(1, 'x', 1), (2, 'y', 2)",
        "INSERT INTO e(id) VALUES(7)",
        "DELETE FROM e",
    )
    empty = (
        "class E(Table, name='e'):\n    id = serial().primary_key()\n    n = text().not_null()\n"
    )
    change(tmp_path, P.format(".not_null()") + C.format(child) + empty)
    assert rows(tmp_path, "SELECT * FROM p") == [(1, "a", None), (2, "b", 1), (3, "c", 3)]
    assert rows(tmp_path, "SELECT * FROM c") == [(1, "x", 1), (2, "y", 2)]
    assert rows(tmp_path, "INSERT INTO e(n) VALUES('z') RETURNING id") == [(8,)]
    cli(tmp_path, "doctor")


SWAPPED = """class {0}(Table, name="{1}"):
    id = integer().primary_key()
    x = text(){3}

    @classmethod
    def config(cls):
        return [{2}.on(cls.x)]
"""


def test_sqlite_indexes_change_owner_and_kind(tmp_path: Path) -> None:
    def tables(a: str, b: str, default: str = "") -> str:
        return SWAPPED.format("A", "a", a, default) + SWAPPED.format("B", "b", b, default)

    start(tmp_path, tables("index('one')", "unique_index('two')"))
    change(tmp_path, tables("index('two')", "unique_index('one')"))
    listed = (
        "SELECT name, tbl_name, sql LIKE '%UNIQUE%' FROM sqlite_schema "
        "WHERE sql LIKE '%INDEX%' ORDER BY 1"
    )
    assert rows(tmp_path, listed) == [("one", "b", 1), ("two", "a", 0)]
    default = """a;b -- c 'd' "e" /* f"""
    change(tmp_path, tables("index('two')", "index('one')", f".default({default!r})"))
    assert rows(tmp_path, listed) == [("one", "b", 0), ("two", "a", 0)]
    assert rows(tmp_path, "INSERT INTO a DEFAULT VALUES RETURNING x") == [(default,)]
    cli(tmp_path, "doctor")


def test_sqlite_pull_multiline_definitions_settles(tmp_path: Path) -> None:
    rows(
        tmp_path,
        """CREATE TABLE t ( -- the "main" table; really
  id INTEGER PRIMARY KEY, /* a
  key, */
  n INTEGER CHECK (
    n > 0 -- positive, not 'zero'
    AND n < 9
  ),
  s TEXT DEFAULT 'a;--b', -- last )
  CONSTRAINT "s ok" CHECK (s <> ''
    /* , */ OR n IS NULL)
)""",
    )
    cli(tmp_path, "init", "--dialect", "sqlite")
    cli(tmp_path, "pull", "--out", "db/schema.py", "--force")
    assert "up to date" in cli(tmp_path, "push", "--force")


async def test_sqlite_six_connections_migrate_a_new_file(tmp_path: Path) -> None:
    class Accounts(Table, name="accounts"):
        id = integer().primary_key()

    from mizzle.kit.diff import diff

    dialect = SQLiteDialect()
    snapshot = build_snapshot([Accounts], dialect)
    directory = MigrationsDir(tmp_path / "migrations", "sqlite")
    directory.write("create", dialect.render(diff(empty_snapshot("sqlite"), snapshot)), snapshot)
    dbs = [await Database.connect(f"sqlite:///{tmp_path / 'new.db'}") for _ in range(6)]
    try:
        done = await asyncio.gather(*(migrate(db, directory.root) for db in dbs))
        assert sorted(map(len, done)) == [0, 0, 0, 0, 0, 1]
    finally:
        for db in dbs:
            await db.close()


def evolve(root: Path, before: str, sql_text: str, after: str, *args: str) -> None:
    """A database made by one .mizzle schema, with rows, and a migration to another."""
    if not (root / "mizzle.toml").exists():
        cli(root, "init", "--dialect", "sqlite")
    schema(root, before)
    cli(root, "generate", "--allow-data-loss")
    cli(root, "migrate")
    rows(root, *sql_text.split(";;"))
    schema(root, after)
    cli(root, "generate", "--allow-data-loss", *args)


def schema(root: Path, source: str) -> None:
    (root / "s.mizzle").write_text(source)
    cli(root, "schema", "s.mizzle", "--out", "db/schema.py")


def fetch(root: Path, query: str) -> list[tuple[object, ...]]:
    with sqlite3.connect(root / "data.db") as conn:
        return conn.execute(query).fetchall()


def test_sqlite_timestamp_change_never_loses_a_value(tmp_path: Path) -> None:
    """datetime() reads two spaces, but the cut text was NULL, and NULL was stored."""
    evolve(
        tmp_path,
        "table z {\n id int @id\n at text?\n}\n",
        "INSERT INTO z VALUES (1, '2020-01-02 03:04:05'), (2, '2020-01-02  03:04:05')",
        "table z {\n id int @id\n at timestamp?\n}\n",
    )
    assert "a value does not fit" in cli(tmp_path, "migrate", fails=True)
    assert fetch(tmp_path, "SELECT at FROM z WHERE id = 2") == [("2020-01-02  03:04:05",)]
    rows(tmp_path, "DELETE FROM z WHERE id = 2")
    cli(tmp_path, "migrate")
    assert fetch(tmp_path, "SELECT at FROM z") == [("2020-01-02 03:04:05",)]


def test_sqlite_date_change_reads_an_offset_as_utc(tmp_path: Path) -> None:
    evolve(
        tmp_path,
        "table z {\n id int @id\n at text?\n}\n",
        "INSERT INTO z VALUES (1, '2020-01-02 01:00:00+02:00'), (2, '2020-01-02 01:00:00')",
        "table z {\n id int @id\n at date?\n}\n",
    )
    cli(tmp_path, "migrate")
    assert fetch(tmp_path, "SELECT at FROM z ORDER BY id") == [("2020-01-01",), ("2020-01-02",)]


@pytest.mark.parametrize(
    ("objects", "after"),
    [
        ("CREATE VIEW v AS SELECT x FROM z", "table a {\n id int @id\n}\n"),
        (
            "CREATE TRIGGER log AFTER INSERT ON a BEGIN INSERT INTO z(x) VALUES (NEW.id); END",
            "table a {\n id int @id\n}\n",
        ),
        (
            "CREATE TRIGGER log AFTER INSERT ON a BEGIN INSERT INTO z SELECT * FROM a; END",
            "table a {\n id int @id\n b int?\n}\ntable z {\n x int?\n}\n",
        ),
    ],
)
def test_sqlite_drop_or_add_that_breaks_a_view_or_trigger(
    tmp_path: Path, objects: str, after: str
) -> None:
    evolve(tmp_path, "table a {\n id int @id\n}\ntable z {\n x int?\n}\n", objects, after)
    assert "no longer works" in cli(tmp_path, "migrate", fails=True)
    rows(tmp_path, "INSERT INTO a VALUES (1)")  # and the database still does


def test_sqlite_rename_to_a_name_that_becomes_free(tmp_path: Path) -> None:
    evolve(
        tmp_path,
        "table a {\n id int @id\n b int?\n @@index(b) @name(foo)\n}\n"
        "table c {\n id int @id\n}\ntable `Q x` {\n id int @id\n}\n",
        "INSERT INTO a VALUES (1, 2);; INSERT INTO c VALUES (3)",
        "table foo {\n id int @id\n b int?\n}\ntable `q X` {\n id int @id\n}\n",
        *("--rename", "a=foo", "--rename", "c=q X"),
    )
    cli(tmp_path, "migrate")
    assert fetch(tmp_path, "SELECT * FROM foo") == [(1, 2)]
    assert fetch(tmp_path, 'SELECT * FROM "q X"') == [(3,)]


async def test_sqlite_old_foreign_key_mismatch_allows_a_rename(tmp_path: Path) -> None:
    async with await Database.connect(f"sqlite:///{tmp_path / 'a.db'}") as db:
        await db.execute(sql("CREATE TABLE p (id INT)"))
        await db.execute(sql("CREATE TABLE c (p INT REFERENCES p(id))"))
        async with db.driver.acquire() as conn:
            async with migration_lock(conn, SQLiteDialect(), 5):
                await apply_statements(conn, [Statement("ALTER TABLE c RENAME TO c2")])
            with pytest.raises(MigrationError, match="without a unique index"):
                async with migration_lock(conn, SQLiteDialect(), 5):
                    new = Statement("CREATE TABLE d (p INT REFERENCES p(id))")
                    await apply_statements(conn, [new])


def test_split_sql_reads_a_long_string_once() -> None:
    from time import perf_counter

    from mizzle.dialects.sqlite.migrations import split_sql

    trigger = "CREATE TRIGGER t AFTER INSERT ON a BEGIN SELECT ';'; SELECT 2; END;"
    long = "INSERT INTO a VALUES ('" + "&nbsp;" * 100_000 + "');"
    start = perf_counter()
    assert split_sql(f"{trigger} -- a; b\n{long} SELECT [;]") == [
        trigger,
        f" -- a; b\n{long}",
        "SELECT [;]",
    ]
    assert perf_counter() - start < 2


def test_sqlite_line_ends_in_a_schema(tmp_path: Path) -> None:
    """A CRLF script made the table: no rebuild. A CRLF in a string is spelled in a file."""
    rows(tmp_path, "CREATE TABLE t (a INTEGER, b INTEGER, CHECK (a > 0\r\n  AND b > 0))")
    cli(tmp_path, "init", "--dialect", "sqlite")
    (tmp_path / "db/schema.py").unlink()
    cli(tmp_path, "pull", "--out", "db/schema.py")
    text_ = (tmp_path / "db/schema.py").read_text()
    (tmp_path / "db/schema.py").write_text(text_.replace("\\r\\n", "\\n"))
    assert "up to date" in cli(tmp_path, "push", "--dry-run")
    schema(tmp_path, 'table u {\n id int @id\n a text @default("x\\r\\ny")\n}\n')
    cli(tmp_path, "generate", "--allow-data-loss", "--no-renames")
    script = max(tmp_path.glob("**/migration.sql"))
    assert "('x' || char(13, 10) || 'y')" in script.read_text()


ENTRY = """
from mizzle import Constraint, Table, index, sql
from mizzle.sqlite import *
class Entry(Table,name="entry"{options}):
    id=integer().primary_key()
    {column}
"""


def evolve_entry(root: Path, before: str, rows: str, after: str, *, strict: bool = False) -> None:
    """``entry`` with ``rows`` and the column ``before``, migrated to the column ``after``."""
    (root / "mizzle.toml").write_text('dialect="sqlite"\nschema=["schema"]\n')
    options = ',storage={"strict":True}' if strict else ""
    (root / "schema.py").write_text(ENTRY.format(column=before, options=options))
    cli(root, "generate")
    cli(root, "migrate")
    with sqlite3.connect(root / "data.db") as db:
        db.execute(f"INSERT INTO entry (v) VALUES {rows}")
    (root / "schema.py").write_text(ENTRY.format(column=after, options=""))
    if strict:
        assert "data" in cli(root, "generate", fails=True)
    cli(root, "generate", "--allow-data-loss")


def test_a_timestamp_becomes_its_own_day_on_any_sqlite(tmp_path: Path) -> None:
    rows = (
        "('2024-12-31 23:59:59.999999'), ('2024-12-31T23:59:59.9999+00:00'),"
        "('2024-12-31T23:59:59-02:00'), ('2024-12-31T23:59-02:00'), ('2024-12-31 10:00:00'),"
        "('2024-12-31T24:00:00Z'), ('2024-12-31  23:59:59.9999999')"
    )
    evolve_entry(tmp_path, "v=text()", rows, "v=date()")
    # SQLite 3.46 rounded date('... 23:59:59.9995') to the next day: such a call must not
    # get the fraction. This SQLite may be a newer one.
    script = sorted(tmp_path.glob("migrations/*/migration.sql"))[-1].read_text()
    assert "THEN date(src" not in script
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as db:
        found = [v for (v,) in db.execute("SELECT v FROM entry ORDER BY id")]
    assert found[:3] == ["2024-12-31", "2024-12-31", "2025-01-01"]
    assert found[3:] == ["2025-01-01", "2024-12-31", "2025-01-01", "2024-12-31"]


def test_any_outside_strict_asks_before_it_changes_text(tmp_path: Path) -> None:
    evolve_entry(tmp_path, 'v=custom("ANY")', "('007')", 'v=custom("ANY")', strict=True)


def test_pull_of_a_carriage_return_in_a_string(tmp_path: Path) -> None:
    (tmp_path / "mizzle.toml").write_text('dialect="sqlite"\nschema=["schema"]\n')
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("CREATE TABLE t (id integer PRIMARY KEY, a text DEFAULT 'it''s\r\ny')")
    assert "Created baseline" in cli(tmp_path, "pull")
    cli(tmp_path, "migrate")
    cli(tmp_path, "migrate", db="new.db")
    with sqlite3.connect(tmp_path / "new.db") as db:
        db.execute("INSERT INTO t (id) VALUES (1)")
        assert db.execute("SELECT a FROM t").fetchall() == [("it's\r\ny",)]
    for name in ("data.db", "new.db"):  # both match the snapshot, so both can be rebuilt
        assert "drift:       none" in cli(tmp_path, "doctor", db=name)
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("ALTER TABLE t ADD COLUMN b text DEFAULT 'x\r\ny'")
    cli(tmp_path, "pull", "--update")
    # SQLite refuses that default in ADD COLUMN when the table has rows.
    assert "ADD COLUMN" not in max(tmp_path.glob("**/migration.sql")).read_text()
    cli(tmp_path, "migrate", db="third.db")
    cli(tmp_path, "migrate")
    cli(tmp_path, "squash")


def test_a_byte_order_mark_inside_a_script_hides_nothing(tmp_path: Path) -> None:
    evolve_entry(tmp_path, "v=text()", "('a')", "v=text()")
    cli(tmp_path, "generate", "--custom", "--name", "c")
    [script] = tmp_path.glob("migrations/0002_c/migration.sql")
    script.write_text("UPDATE entry SET v = 'b';\n\ufeffCOMMIT;\n", encoding="utf-8")
    assert "contains COMMIT" in cli(tmp_path, "migrate", fails=True)
    with sqlite3.connect(tmp_path / "data.db") as db:
        assert db.execute("SELECT v FROM entry").fetchall() == [("a",)]


def test_an_old_orphan_row_stays_when_the_rows_get_new_numbers(tmp_path: Path) -> None:
    source = """
from mizzle import Table
from mizzle.sqlite import *
class U(Table,name="u"):
    id=integer().primary_key()
class E(Table,name="e"):
    a=integer().{}()
    b=integer().{}()
    u=integer().references(lambda: U.id)
"""
    (tmp_path / "mizzle.toml").write_text('dialect="sqlite"\nschema=["schema"]\n')
    (tmp_path / "schema.py").write_text(source.format("primary_key", "not_null"))
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("INSERT INTO e VALUES (1, 10, 99)")
    (tmp_path / "schema.py").write_text(source.format("not_null", "primary_key"))
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")


def test_an_index_condition_that_ends_in_a_comment_settles(tmp_path: Path) -> None:
    config = """v=text()
    @classmethod
    def config(cls) -> list[Constraint]:
        return [index("i").on(cls.v).where(sql("v <> '' -- not empty;"))]"""
    evolve_entry(tmp_path, config, "('a')", config.replace("text()", "text().not_null()"))
    cli(tmp_path, "migrate")
    assert "up to date" in cli(tmp_path, "push", "--dry-run").lower()


def test_reset_prints_only_what_was_committed(tmp_path: Path) -> None:
    evolve_entry(tmp_path, "v=text()", "('a')", "v=text()")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("CREATE TABLE other (u integer REFERENCES entry(id))")
        db.execute("INSERT INTO other VALUES (1)")
    out = cli(tmp_path, "reset", "--force", "--database", "data.db", fails=True)
    assert "rolling back" in out
    assert "Applied" not in out


def test_names_with_an_emoji(tmp_path: Path) -> None:
    evolve_entry(tmp_path, "v=text()", "('a')", "v=text().unique()")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("CREATE TABLE x (id integer PRIMARY KEY, \U0001f600x text UNIQUE)")
    cli(tmp_path, "migrate")
    assert "drop table x" in cli(tmp_path, "doctor", fails=True)


def test_without_rowid_keeps_a_row_that_was_broken_before(tmp_path: Path) -> None:
    (tmp_path / "mizzle.toml").write_text('dialect="sqlite"\nschema=["schema"]\n')
    source = """
from mizzle import Table
from mizzle.sqlite import *
class P(Table,name="p"):
    id=integer().primary_key()
class C(Table,name="c"%s):
    id=integer().primary_key()
    p=integer().references(lambda: P.id)
"""
    (tmp_path / "schema.py").write_text(source % "")
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("INSERT INTO c VALUES (1, 9)")
    (tmp_path / "schema.py").write_text(source % ',storage={"without_rowid":True}')
    cli(tmp_path, "generate")
    cli(tmp_path, "migrate")
    with sqlite3.connect(tmp_path / "data.db") as db:
        assert db.execute("SELECT * FROM c").fetchall() == [(1, 9)]


def test_columns_that_differ_only_in_case(tmp_path: Path) -> None:
    (tmp_path / "mizzle.toml").write_text('dialect="sqlite"\nschema=["schema"]\n')
    (tmp_path / "schema.py").write_text(ENTRY.format(column="v=text(); V=text()", options=""))
    assert "differ only in case" in cli(tmp_path, "generate", fails=True)


@pytest.mark.parametrize("out", ["app.mizzle", "app.py"])
def test_a_pull_that_fails_writes_nothing(tmp_path: Path, out: str) -> None:
    (tmp_path / "mizzle.toml").write_text('dialect="sqlite"\nschema=["schema"]\n')
    with sqlite3.connect(tmp_path / "data.db") as db:
        db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, a INTEGER DEFAULT 9223372036854775808)")
    assert "signed 64 bits" in cli(tmp_path, "pull", "--out", out, fails=True)
    assert not (tmp_path / out).exists()


PULLS = 'dialect="sqlite"\nschema=["schema"]\n'


@pytest.mark.parametrize(
    ("change", "left"),
    [
        ("ALTER TABLE a ADD COLUMN y INTEGER", ["a"]),
        ("DROP TABLE a; CREATE TABLE b (id INTEGER PRIMARY KEY)", ["b"]),
    ],
)
def test_a_baseline_is_judged_with_the_records_after_it(
    tmp_path: Path, change: str, left: list[str]
) -> None:
    # migrate stopped each time: "a differs from the pulled SQLite baseline".
    (tmp_path / "mizzle.toml").write_text(PULLS)
    rows(tmp_path, "CREATE TABLE a (id INTEGER PRIMARY KEY, x TEXT)")
    cli(tmp_path, "pull")
    for statement in change.split(";"):
        rows(tmp_path, statement)
    cli(tmp_path, "pull", "--update")
    assert "Applied 2 migration(s)" in cli(tmp_path, "migrate")
    assert "drift:       none" in cli(tmp_path, "doctor")
    assert "Applied 2 migration(s)" in cli(tmp_path, "migrate", db="empty.db")
    with sqlite3.connect(tmp_path / "empty.db") as db:
        names = [n for (n,) in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")]
    assert [n for n in names if len(n) == 1] == left


def test_pull_update_records_another_table_of_the_same_name(tmp_path: Path) -> None:
    (tmp_path / "mizzle.toml").write_text(PULLS)
    rows(tmp_path, "CREATE TABLE kv (k TEXT PRIMARY KEY) WITHOUT ROWID")
    cli(tmp_path, "pull")
    cli(tmp_path, "migrate")
    rows(tmp_path, "DROP TABLE kv")
    rows(tmp_path, "CREATE TABLE kv (name TEXT PRIMARY KEY) WITHOUT ROWID")
    assert "Recorded" in cli(tmp_path, "pull", "--update")  # "has no columns to copy"
    cli(tmp_path, "migrate")
    assert "drift:       none" in cli(tmp_path, "doctor")
    cli(tmp_path, "migrate", db="empty.db")


async def test_a_migrations_settings_do_not_stay_on_the_apps_connection() -> None:
    # ignore_check_constraints stayed on, so the app could then write any value.
    changed = {"ignore_check_constraints": 1, "recursive_triggers": 1, "cache_size": 77}
    async with await Database.connect("sqlite://:memory:") as db:

        async def values() -> list[object]:
            return [await db.execute(sql(f"PRAGMA {name}")) for name in changed]

        before = await values()
        statements = [Statement(f"PRAGMA {name} = {value}") for name, value in changed.items()]
        async with db.driver.acquire() as conn:
            await apply_statements(conn, [*statements, Statement("SELECT 1")])
            with pytest.raises(DatabaseError):
                await apply_statements(conn, [*statements, Statement("SELECT nothing")])
        assert await values() == before
