"""SQLite schema changes and migration history."""

from __future__ import annotations

import copy
import re
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast, override

from mizzle.core.errors import DatabaseError, MigrationError, MigrationLockTimeout, QueryTimeout
from mizzle.core.snapshot import ColumnSnap, Snapshot, TableSnap
from mizzle.core.steps import (
    AddColumn,
    CreateIndex,
    CreateTable,
    DropColumn,
    DropIndex,
    DropTable,
    RenameColumn,
    RenameTable,
    Statement,
    Step,
)
from mizzle.dialects.base import Connection
from mizzle.dialects.sqlite.ddl import (
    column_sql,
    create_index,
    create_statements,
    create_table,
    names_sql,
    quote,
    require_reproducible,
)
from mizzle.dialects.sqlite.types import identifier_key, rowid_column

if TYPE_CHECKING:
    from mizzle.kit.diff import RenameResolver


@dataclass(frozen=True)
class Rebuild(Step):
    before: TableSnap
    after: TableSnap
    renames: dict[str, str]
    temporary: str

    @property
    @override
    def data_loss(self) -> bool:
        for name, col in self.before["columns"].items():
            target = self.after["columns"].get(self.renames.get(name, name))
            if (
                not target
                or col["type"] != target["type"]
                or ("generated" in target and "generated" not in col)
            ):
                return True
        return False

    @override
    def describe(self) -> str:
        name = self.after["name"]
        removed = [
            n for n in self.before["columns"] if self.renames.get(n, n) not in self.after["columns"]
        ]
        return f"rebuild table {name}" + (f" dropping {', '.join(removed)}" if removed else "")


def can_append(column: ColumnSnap) -> bool:
    # SQLite rejects ADD COLUMN with a computed default, or a stored expression.
    default = column["default"]
    if "generated" in column:
        return False
    if default is None:
        return not column["not_null"]
    return bool(
        re.fullmatch(r"(?:-?[0-9]+(?:[.][0-9]+)?|true|false|[x]?'(?:''|[^'])*')", default, re.I)
    )


def occupied_names(tables: Iterable[TableSnap]) -> set[str]:
    # Tables and indexes share one case-insensitive namespace in SQLite.
    return {identifier_key(n) for t in tables for n in (t["name"], *t["indexes"])}


def temporary_name(base: str, occupied: set[str]) -> str:
    candidate = base
    n = 1
    while identifier_key(candidate) in occupied:
        n += 1
        candidate = f"{base}_{n}"
    return candidate


def trimmed(table: TableSnap) -> TableSnap:
    """``table`` with expressions as SQLite stores and introspection reads them: without
    surrounding whitespace. Snapshots keep the model's text, older ones included."""
    table = copy.deepcopy(table)
    for column in table["columns"].values():
        if column["default"] is not None:
            column["default"] = column["default"].strip()
        if generated := column.get("generated"):
            generated["expression"] = generated["expression"].strip()
    for check in table["checks"].values():
        check["expression"] = check["expression"].strip()
    for index in table["indexes"].values():
        if index["where"] is not None:
            index["where"] = index["where"].strip()
    return table


def plan(old: Snapshot, new: Snapshot, resolve: RenameResolver) -> list[Step]:
    # Validate even when the only change would be an unsupported table option.
    create_statements(new)
    before = {t["name"]: trimmed(t) for t in old["tables"].values()}
    after = {t["name"]: trimmed(t) for t in new["tables"].values()}
    occupied = occupied_names(before.values()) | occupied_names(after.values())
    moves = resolve(
        "table", "main", sorted(before.keys() - after.keys()), sorted(after.keys() - before.keys())
    )
    if len(set(moves.values())) != len(moves):
        raise MigrationError("cannot rename multiple tables to the same name")
    steps: list[Step] = []
    indexes: list[Step] = []
    for name, table in before.items():
        target = moves.get(name, name)
        if target not in after:
            steps.append(DropTable("main", name))
            continue
        if name != target:
            if identifier_key(name) == identifier_key(target):
                # SQLite rejects a direct rename to a name differing only in case.
                temporary = temporary_name(f"__mizzle_rename_{name}", occupied)
                steps.append(RenameTable("main", name, temporary))
                steps.append(RenameTable("main", temporary, target))
            else:
                steps.append(RenameTable("main", name, target))
        desired = after[target]
        left, right = table["columns"], desired["columns"]
        renames = resolve(
            "column",
            f"main.{target}",
            sorted(left.keys() - right.keys()),
            sorted(right.keys() - left.keys()),
        )
        if len(set(renames.values())) != len(renames):
            raise MigrationError("cannot rename multiple columns to the same name")
        appended = [col for n, col in right.items() if n not in left]
        simple = (
            dict(table, name=target, indexes={}, columns={})
            == dict(desired, indexes={}, columns={})
            and all(right.get(n) == col for n, col in left.items())
            and all(can_append(col) for col in appended)
        )
        if not simple:
            temporary = temporary_name(f"__mizzle_new_{target}", occupied)
            steps.append(Rebuild(table, desired, renames, temporary))
            indexes.extend(CreateIndex("main", target, i) for i in desired["indexes"].values())
            continue
        steps.extend(AddColumn("main", target, col) for col in appended)
        for key, index in table["indexes"].items():
            if desired["indexes"].get(key) != index:
                steps.append(DropIndex("main", key))
        for key, index in desired["indexes"].items():
            if table["indexes"].get(key) != index:
                indexes.append(CreateIndex("main", target, index))
    for name, table in after.items():
        if name not in before and name not in moves.values():
            steps.append(CreateTable(table))
            indexes.extend(CreateIndex("main", name, i) for i in table["indexes"].values())
    return steps + indexes


def _rowid_alias(table: TableSnap) -> str:
    taken = {identifier_key(c) for c in table["columns"]}
    for alias in ("rowid", "_rowid_", "oid"):
        if alias not in taken:
            return alias
    raise MigrationError(f"cannot preserve the hidden rowid of {table['name']}, use custom SQL")


def _rebuild(step: Rebuild) -> list[str]:
    require_reproducible(step.before)
    table = step.after
    name = table["name"]
    temporary = step.temporary
    old = step.before["columns"]
    inverse = {v: k for k, v in step.renames.items()}
    pairs = [
        (n, inverse.get(n, n))
        for n, c in table["columns"].items()
        if "generated" not in c and inverse.get(n, n) in old
    ]
    identity = rowid_column(table)
    if (
        "without_rowid" not in step.before.get("options", {})
        and "without_rowid" not in table.get("options", {})
        and not any(dest == identity for dest, _ in pairs)
    ):
        # Preserve gaps after deletes, even when the rowid gains or loses
        # an explicit INTEGER PRIMARY KEY name.
        pairs.append(
            (
                identity or _rowid_alias(table),
                rowid_column(step.before) or _rowid_alias(step.before),
            )
        )
    if not pairs:
        raise MigrationError(f"rebuilding {name} has no columns to copy, use a custom migration")

    def copy_value(dest: str, src: str) -> str:
        ref = "src." + quote(src)
        if dest == identity and src in old and not old[src]["not_null"]:
            # NULL in an INTEGER PRIMARY KEY silently generates a new ID.
            # Use a non-integer sentinel so SQLite aborts the copy instead.
            return f"ifnull({ref}, 'NULL primary key')"
        return ref

    source = ", ".join(copy_value(dest, src) for dest, src in pairs)
    sequence: list[str] = []
    if any(c["type"] == "INTEGER AUTOINCREMENT" for c in table["columns"].values()):
        # Copy the historical high-water mark even if the largest row was deleted.
        from mizzle.dialects.sqlite.compiler import SQLiteCompiler

        literal = SQLiteCompiler().literal
        sequence.append(
            "UPDATE main.sqlite_sequence SET seq = max(seq, coalesce("
            f"(SELECT seq FROM main.sqlite_sequence WHERE name={literal(name)}),0)) "
            f"WHERE name={literal(temporary)}"
        )
    columns = names_sql([dest for dest, _ in pairs])
    return [
        create_table({**table, "name": temporary}, strict=True),
        f"INSERT INTO main.{quote(temporary)} {columns} "
        f"SELECT {source} FROM main.{quote(name)} AS src",
        *sequence,
        f"DROP TABLE main.{quote(name)}",
        # Views and triggers of other tables that use the table are valid again after
        # the rename; the legacy rename does not check them while it is missing.
        # apply_sqlite checks them before it commits.
        "PRAGMA legacy_alter_table = ON",
        f"ALTER TABLE main.{quote(temporary)} RENAME TO {quote(name)}",
        "PRAGMA legacy_alter_table = OFF",
    ]


def render_steps(steps: Sequence[Step]) -> list[Statement]:
    result: list[Statement] = []
    for step in steps:
        match step:
            case CreateTable(table):
                sql = create_table(table, strict=True)
            case DropTable(_, name):
                sql = f"DROP TABLE main.{quote(name)}"
            case RenameTable(_, old, new):
                sql = f"ALTER TABLE main.{quote(old)} RENAME TO {quote(new)}"
            case RenameColumn(_, name, old, new):
                sql = f"ALTER TABLE main.{quote(name)} RENAME COLUMN {quote(old)} TO {quote(new)}"
            case AddColumn(_, name, col):
                sql = f"ALTER TABLE main.{quote(name)} ADD COLUMN {column_sql(col)}"
            case DropColumn(_, name, key):
                sql = f"ALTER TABLE main.{quote(name)} DROP COLUMN {quote(key)}"
            case CreateIndex(_, name, index):
                sql = create_index(name, index, strict=True)
            case DropIndex(_, name):
                sql = f"DROP INDEX main.{quote(name)}"
            case Rebuild():
                result.extend(Statement(s) for s in _rebuild(step))
                continue
            case _:
                raise MigrationError(f"unsupported SQLite change: {step.describe()}")
        result.append(Statement(sql))
    return result


def split_sql(text: str) -> list[str]:
    """Use SQLite's parser for triggers, quoted semicolons and multi-statement seeds."""
    from mizzle.dialects.sqlite.introspect import tokens

    result: list[str] = []
    start = 0
    for i, char in enumerate(text):
        if char == ";" and sqlite3.complete_statement(text[start : i + 1]):
            result.append(text[start : i + 1])
            start = i + 1
    if rest := text[start:].strip():
        result.append(rest)
    return [s for s in result if any(t != ";" for t in tokens(s))]


async def check_foreign_keys(conn: Connection) -> None:
    # foreign_key_check only lists broken rows. An empty child table can
    # still refer to a dropped parent, making subsequent inserts fail.
    if await conn.fetch("PRAGMA main.foreign_key_check", []):
        raise MigrationError("SQLite foreign key check failed, rolling back schema changes")
    missing = await conn.fetch(
        """SELECT child.name, fk."table" FROM main.sqlite_schema AS child
           JOIN pragma_foreign_key_list(child.name, 'main') AS fk
           LEFT JOIN main.sqlite_schema AS parent
             ON parent.type='table' AND parent.name=fk."table" COLLATE NOCASE
           WHERE child.type='table' AND parent.name IS NULL LIMIT 1""",
        [],
    )
    if missing:
        child, parent = missing[0]
        raise MigrationError(f"SQLite foreign key from {child} refers to missing table {parent}")


class SQLiteMigrations:
    def render(self, steps: Sequence[Step], *, qualify: bool = False) -> list[Statement]:
        del qualify
        return render_steps(steps)

    async def acquire_migration_lock(self, conn: Connection, timeout: float) -> None:
        [(busy,)] = await conn.fetch("PRAGMA busy_timeout", [])
        milliseconds = max(0, min(2147483647, int(timeout * 1000)))
        try:
            await conn.execute(f"PRAGMA busy_timeout = {milliseconds}", [])
            try:
                await conn.execute("BEGIN IMMEDIATE", [], timeout if timeout > 0 else None)
            finally:
                await conn.execute(f"PRAGMA busy_timeout = {busy}", [])
        except BaseException as exc:
            await self.release_migration_lock(conn)
            if isinstance(exc, QueryTimeout) or (
                isinstance(exc, DatabaseError)
                and getattr(exc.original, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY
            ):
                raise MigrationLockTimeout(
                    f"SQLite database remained locked for {timeout:g}s"
                ) from exc
            raise

    async def release_migration_lock(self, conn: Connection) -> None:
        from mizzle.dialects.sqlite.driver import SQLiteConnection

        if isinstance(conn, SQLiteConnection):
            await conn.reset()

    async def ensure_migrations_table(self, conn: Connection, schema: str) -> None:
        _check_schema(schema)
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS main.__mizzle_migrations "
            "(name TEXT PRIMARY KEY NOT NULL, hash TEXT "
            "NOT NULL, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)",
            [],
        )

    async def drop_migrations_table(self, conn: Connection, schema: str) -> None:
        _check_schema(schema)
        await conn.execute("DROP TABLE IF EXISTS main.__mizzle_migrations", [])

    async def applied_migrations(self, conn: Connection, schema: str) -> dict[str, str]:
        _check_schema(schema)
        if not await conn.fetch(
            "SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name='__mizzle_migrations'", []
        ):
            return {}
        return {
            str(n): str(digest)
            for n, digest in await conn.fetch(
                "SELECT name, hash FROM main.__mizzle_migrations ORDER BY rowid", []
            )
        }

    def record_migration(self, schema: str, name: str, hash: str) -> tuple[str, list[object]]:
        _check_schema(schema)
        return "INSERT INTO main.__mizzle_migrations (name, hash) VALUES (?, ?)", [name, hash]

    def forget_migration(self, schema: str, name: str) -> tuple[str, list[object]]:
        _check_schema(schema)
        return "DELETE FROM main.__mizzle_migrations WHERE name = ?", [name]


def _check_schema(schema: str) -> None:
    if schema != "main":
        raise MigrationError("SQLite stores migration history in main")


def forbidden_command(sql: str) -> str | None:
    from mizzle.dialects.sqlite.introspect import TRANSACTION_COMMANDS, statement_command

    first = statement_command(sql)
    return first if first in TRANSACTION_COMMANDS or first in ("ATTACH", "DETACH") else None


def _table_operation(words: list[str]) -> tuple[str, list[str]] | None:
    from mizzle.dialects.sqlite.introspect import unquote

    if len(words) < 3 or words[1].upper() != "TABLE":
        return None
    rest = words[2:]
    if [w.upper() for w in rest[:2]] == ["IF", "EXISTS"]:
        rest = rest[2:]
    if len(rest) >= 3 and rest[1] == ".":
        rest = rest[2:]
    return (unquote(rest[0]), rest[1:]) if rest else None


async def check_table_drops(
    conn: Connection, statements: Sequence[Statement], previous: Snapshot
) -> None:
    """Check the original table before a generated drop or copy-and-replace."""
    from mizzle.dialects.sqlite.introspect import introspect, tokens, unquote

    renamed: dict[str, str] = {}
    drops: set[str] = set()
    for statement in statements:
        for sql in split_sql(statement.sql):
            words = list(tokens(sql))
            if not (operation := _table_operation(words)):
                continue
            name, rest = operation
            if words[0].upper() == "DROP":
                drops.add(renamed.get(name, name))
            elif words[0].upper() == "ALTER" and len(rest) >= 3 and rest[:2] == ["RENAME", "TO"]:
                renamed[unquote(rest[2])] = renamed.get(name, name)
    if drops:
        live = await introspect(conn, ["main"])
        for name in sorted(drops):
            key = f"main.{name}"
            if key in previous["tables"] and live["tables"].get(key) != trimmed(
                previous["tables"][key]
            ):
                raise MigrationError(
                    f"{key} differs from the previous migration snapshot, "
                    "reconcile the schema before replacing the table"
                )


async def check_views_and_triggers(conn: Connection) -> None:
    """legacy_alter_table skips SQLite's check of views and triggers. Compiling a
    statement, without running it, compiles the views it reads and the triggers it fires."""
    from mizzle.dialects.sqlite.introspect import tokens

    rows = await conn.fetch(
        "SELECT type, name, tbl_name, sql FROM main.sqlite_schema "
        "WHERE type IN ('view', 'trigger') ORDER BY type DESC",  # views first
        [],
    )
    for kind, name, table, definition in rows:
        target = f"main.{quote(str(table))}"
        # The first INSERT, UPDATE or DELETE keyword is the trigger's event.
        words = [w.upper() for w in tokens(str(definition))]
        event = next((w for w in words if w in ("INSERT", "UPDATE", "DELETE")), None)
        if kind == "view":
            probe = f"SELECT * FROM {target}"
        elif event == "INSERT":
            probe = f"INSERT INTO {target} DEFAULT VALUES"
        elif event == "DELETE":
            probe = f"DELETE FROM {target}"
        else:
            columns = await conn.fetch(
                "SELECT name FROM pragma_table_xinfo(?, 'main') WHERE hidden = 0", [table]
            )
            probe = f"UPDATE {target} SET " + ", ".join(
                f"{quote(str(c))} = {quote(str(c))}" for (c,) in columns
            )
        try:
            await conn.fetch(f"EXPLAIN {probe}", [])
        except DatabaseError as exc:
            raise MigrationError(
                f"SQLite {kind} {name} no longer works ({exc.original or exc}). Drop it "
                "before the change and recreate it after, in a custom migration"
            ) from exc


async def apply_sqlite(
    conn: Connection, statements: Sequence[Statement], after: tuple[str, list[object]] | None
) -> None:
    from mizzle.dialects.sqlite.introspect import tokens

    # A rebuild sets legacy_alter_table, and a failed transaction does not undo a PRAGMA.
    [(legacy,)] = await conn.fetch("PRAGMA legacy_alter_table", [])
    relaxed = False
    try:
        async with conn.transaction():
            for statement in statements:
                if not statement.transactional:
                    raise MigrationError("SQLite migrations must be transactional")
                for sql in split_sql(statement.sql):
                    words = list(tokens(sql))
                    if not words:
                        continue
                    if forbidden_command(sql):
                        raise MigrationError(
                            "SQLite migrations cannot change transactions or attach databases"
                        )
                    if words[0].upper() == "DROP" and (operation := _table_operation(words)):
                        name, _ = operation
                        if await conn.fetch(
                            "SELECT 1 FROM main.sqlite_schema WHERE type='trigger' "
                            "AND tbl_name=? COLLATE NOCASE",
                            [name],
                        ):
                            raise MigrationError(
                                f"{name} has triggers, use a custom migration to preserve them"
                            )
                    await conn.execute(sql, [])
                    relaxed |= words[0].upper() == "PRAGMA" and any(
                        w.lower() == "legacy_alter_table" for w in words
                    )
            if relaxed:
                await check_views_and_triggers(conn)
            if after is not None:
                await conn.execute(*after)
    finally:
        await conn.execute(f"PRAGMA legacy_alter_table = {int(cast(int, legacy))}", [])
