"""SQLite schema changes and migration history."""

from __future__ import annotations

import copy
import logging
import re
import sqlite3
from collections import Counter
from collections.abc import Iterable, Sequence
from contextlib import closing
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

log = logging.getLogger("mizzle")
ROWID_NAMES = ("rowid", "_rowid_", "oid")


@dataclass(frozen=True)
class Rebuild(Step):
    before: TableSnap
    after: TableSnap
    renames: dict[str, str]
    temporary: str

    @property
    @override
    def data_loss(self) -> bool:
        # Outside a STRICT table, ANY turns the text '007' into the number 7.
        loose = "strict" in self.before.get("options", {}).keys() - self.after.get("options", {})
        for name, col in self.before["columns"].items():
            target = self.after["columns"].get(self.renames.get(name, name))
            if (
                not target
                or col["type"] != target["type"]
                or (loose and target["type"] == "ANY")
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
    # From 3.54 it also rejects the names of the rowid.
    default = column["default"]
    if "generated" in column or identifier_key(column["name"]) in ROWID_NAMES:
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
    surrounding whitespace, with line ends that a migration file can hold, and without a
    UNIQUE that repeats the primary key, as build_snapshot. Snapshots keep the model's text,
    older ones included."""
    from mizzle.dialects.sqlite.introspect import key_parts, one_form, unquote

    table = copy.deepcopy(table)
    for column in table["columns"].values():
        if column["default"] is not None:
            column["default"] = one_form(column["default"].strip())
        if generated := column.get("generated"):
            generated["expression"] = one_form(generated["expression"].strip())
    for check in table["checks"].values():
        check["expression"] = one_form(check["expression"].strip())
    names = {identifier_key(n): n for n in table["columns"]}
    for index in table["indexes"].values():
        if index["where"] is not None:
            # SQLite drops the last semicolon of a statement, also one that ends a comment.
            index["where"] = one_form(index["where"].strip().rstrip("; \t\r\n"))
        if "expression" in index:
            index["expression"] = one_form(index["expression"].strip())
            # sql("name") as a key is that column.
            keys = list(key_parts(f"({index['expression']}\n)"))
            columns = [names.get(identifier_key(unquote(k[0]))) for k in keys if len(k) == 1]
            if len(columns) == len(keys) and all(columns):
                index["columns"] = [c for c in columns if c]
                del index["expression"]
    if pk := table["primary_key"]:
        table["uniques"] = {
            n: u for n, u in table["uniques"].items() if u["columns"] != pk["columns"]
        }
    return table


def plan(
    old: Snapshot, new: Snapshot, resolve: RenameResolver, *, pulled: bool = False
) -> list[Step]:
    """``pulled``: for a record of what another app did (``pull --update``)."""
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
    # A name must be free before a rename takes it: drops first, then the renames.
    drops: list[Step] = []
    renamed: list[Step] = []
    settled: list[Step] = []
    steps: list[Step] = []
    indexes: list[Step] = []
    leaving = {identifier_key(name) for name in moves}
    arriving = {identifier_key(name) for name in moves.values()}
    for name, table in before.items():
        target = moves.get(name, name)
        if target not in after:
            drops.append(DropTable("main", name))
            continue
        if name != target:
            if identifier_key(target) in leaving:
                # Its own name in another case, or that of a table renamed too.
                temporary = temporary_name(f"__mizzle_rename_{name}", occupied)
                renamed.append(RenameTable("main", name, temporary))
                settled.append(RenameTable("main", temporary, target))
            else:
                renamed.append(RenameTable("main", name, target))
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
        if pulled and not any(n in left and "generated" not in c for n, c in right.items()):
            # No column to copy: the other app made another table of this name.
            drops.append(DropTable("main", name))
            steps.append(CreateTable(desired))
            indexes.extend(CreateIndex("main", target, i) for i in desired["indexes"].values())
            continue
        if not simple:
            temporary = temporary_name(f"__mizzle_new_{target}", occupied)
            drops += [
                DropIndex("main", i) for i in table["indexes"] if identifier_key(i) in arriving
            ]
            steps.append(Rebuild(table, desired, renames, temporary))
            indexes.extend(CreateIndex("main", target, i) for i in desired["indexes"].values())
            continue
        steps.extend(AddColumn("main", target, col) for col in appended)
        for key, index in table["indexes"].items():
            if desired["indexes"].get(key) != index:
                drops.append(DropIndex("main", key))
        for key, index in desired["indexes"].items():
            if table["indexes"].get(key) != index:
                indexes.append(CreateIndex("main", target, index))
    for name, table in after.items():
        if name not in before and name not in moves.values():
            steps.append(CreateTable(table))
            indexes.extend(CreateIndex("main", name, i) for i in table["indexes"].values())
    return drops + renamed + settled + steps + indexes


def _rowid_alias(table: TableSnap) -> str:
    taken = {identifier_key(c) for c in table["columns"]}
    for alias in ROWID_NAMES:
        if alias not in taken:
            return alias
    raise MigrationError(f"cannot preserve the hidden rowid of {table['name']}, use custom SQL")


# Types that hold the same values.
_SAME = {"INTEGER AUTOINCREMENT": "INTEGER", "TIMESTAMPTZ TEXT": "TIMESTAMP TEXT"}


def _conversion(ref: str, new: str, source: str, target: str) -> tuple[str, str]:
    """Plain SQL for a column that changes type: ``ref`` converted where its meaning is
    clear (unchanged otherwise), and the condition for the stored value ``new`` to be
    readable. An empty condition needs no check."""
    source, target = _SAME.get(source, source), _SAME.get(target, target)
    if source == target:
        return ref, ""
    day = f"substr({ref}, 1, 10)"
    # date() moves February 30 to March (an old SQLite only with a modifier), and reads
    # 'now' and numbers. Every function here stops at a NUL character.
    whole_text = f"instr({new}, char(0)) = 0"
    valid = (
        f"date({day}, '+0 days') = {day} AND datetime({ref}) IS NOT NULL "
        f"AND instr({ref}, char(0)) = 0"
    )
    if source == "BOOLEAN INTEGER" and target in ("TEXT", "JSON TEXT"):
        ref = f"CASE {ref} WHEN 1 THEN 'true' WHEN 0 THEN 'false' ELSE {ref} END"
    match target:
        case "INTEGER":
            return ref, f"typeof({new}) = 'integer'"
        case "BOOLEAN INTEGER":
            return (
                f"CASE WHEN lower(trim({ref})) IN ('true', 't', 'yes', 'y', 'on', '1') THEN 1 "
                f"WHEN lower(trim({ref})) IN ('false', 'f', 'no', 'n', 'off', '0') THEN 0 "
                f"ELSE {ref} END",
                f"{new} IN (0, 1)",
            )
        case "REAL":
            numeric = f"typeof({new}) IN ('real', 'integer')"
            return ref, f"{numeric} AND {new} > -9e999 AND {new} < 9e999"
        case "TEXT":
            return ref, f"typeof({new}) = 'text'"
        case "JSON TEXT":
            return ref, f"typeof({new}) = 'text' AND json_valid({new}) AND {whole_text}"
        case "BLOB":
            return (
                f"CASE typeof({ref}) WHEN 'text' THEN CAST({ref} AS BLOB) ELSE {ref} END",
                f"typeof({new}) = 'blob'",
            )
        case "DATE TEXT":
            # A value with an offset is read as UTC, without its fraction: SQLite 3.46 rounds
            # 23:59:59.9995 to the next day.
            offset = f"substr(rtrim({ref}), -6)"
            # The modifier makes an old SQLite move 24:00 to the next day.
            zero = "'+0 days'"
            utc = f"ifnull(date(substr({ref}, 1, 19) || {offset}, {zero}), date({ref}, {zero}))"
            zoned = f"substr({ref}, 11) GLOB '*:*' AND {offset} GLOB '[-+][0-9][0-9]:[0-9][0-9]'"
            midnight = f"ltrim(substr({ref}, 11), ' T') LIKE '24:%'"  # it is of the next day
            date = (
                f"CASE WHEN {zoned} THEN {utc} "
                f"WHEN {midnight} THEN date({day}, '+1 day') ELSE {day} END"
            )
            return (
                f"CASE WHEN {valid} THEN {date} ELSE {ref} END",
                f"date({new}, '+0 days') = {new} AND {new} > '0001'",
            )
        case "TIMESTAMP TEXT":
            # As timestamp() writes it: a space, seconds, and six digits of a fraction. An
            # offset other than Z is left as it is, and refused.
            text = f"rtrim(replace({ref}, 'T', ' '), 'Z ')"
            fraction = f"substr({text}, 20)"
            seconds = f"substr({new}, 1, 19)"
            # datetime() also reads several spaces or Ts, which move the seconds past 19:
            # its NULL was then stored, and the value was lost.
            whole = f"datetime(substr({text}, 1, 19))"
            return (
                f"CASE WHEN {valid} AND {whole} IS NOT NULL "
                f"AND {fraction} NOT GLOB '*[^.0-9]*' "
                f"THEN {whole} || CASE WHEN CAST({fraction} AS REAL) > 0 "
                f"THEN substr({fraction} || '000000', 1, 7) ELSE '' END ELSE {ref} END",
                f"datetime({seconds}, '+0 days') = {seconds} AND substr({new}, 12, 2) < '24' "
                f"AND {new} > '0001' AND {whole_text} AND (length({new}) = 19 "
                f"OR substr({new}, 20) GLOB '.{'[0-9]' * 6}')",
            )
        case _:
            return ref, ""


def _rebuild(step: Rebuild) -> list[str]:
    from mizzle.dialects.sqlite.compiler import SQLiteCompiler

    literal = SQLiteCompiler().literal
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

    misfits: list[str] = []

    def copy_value(dest: str, src: str) -> str:
        ref = "src." + quote(src)
        if dest in table["columns"] and src in old:
            declared = table["columns"][dest]["type"]
            new = "NEW." + quote(dest)
            ref, fits = _conversion(ref, new, old[src]["type"], declared)
            if fits:
                text = literal(f"{name}.{dest}: a value does not fit {declared}")
                misfits.append(
                    f"WHEN {new} IS NOT NULL AND NOT coalesce({fits}, 0) THEN RAISE(ABORT, {text})"
                )
        if dest == identity and src in old and not old[src]["not_null"]:
            # NULL in an INTEGER PRIMARY KEY silently generates a new ID.
            # Use a non-integer sentinel so SQLite aborts the copy instead.
            return f"ifnull({ref}, 'NULL primary key')"
        return ref

    source = ", ".join(copy_value(dest, src) for dest, src in pairs)
    # Only a trigger can stop plain SQL with a message.
    trigger = f"main.{quote(temporary + '_check')}"
    check = [
        f"CREATE TRIGGER {trigger} BEFORE INSERT ON {quote(temporary)} "
        f"BEGIN SELECT CASE {' '.join(misfits)} END; END"
    ]
    sequence: list[str] = []
    if any(c["type"] == "INTEGER AUTOINCREMENT" for c in table["columns"].values()):
        # Copy the historical high-water mark even if the largest row was deleted.
        sequence.append(
            "UPDATE main.sqlite_sequence SET seq = max(seq, coalesce("
            f"(SELECT seq FROM main.sqlite_sequence WHERE name={literal(name)}),0)) "
            f"WHERE name={literal(temporary)}"
        )
    columns = names_sql([dest for dest, _ in pairs])
    return [
        create_table({**table, "name": temporary}, strict=True),
        *(check if misfits else []),
        f"INSERT INTO main.{quote(temporary)} {columns} "
        f"SELECT {source} FROM main.{quote(name)} AS src",
        *([f"DROP TRIGGER {trigger}"] if misfits else []),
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
    from mizzle.dialects.sqlite.introspect import semicolons, tokens

    result: list[str] = []
    start = 0
    for end in semicolons(text):  # not those in strings: each check reads the statement again
        if sqlite3.complete_statement(text[start:end]):
            result.append(text[start:end])
            start = end
    if rest := text[start:].strip():
        result.append(rest)
    return [s for s in result if any(t != ";" for t in tokens(s))]


# child, parent, and a description or the rowid (None without one) and columns of the row
type ForeignKeyProblem = tuple[str, str, str | tuple[object, str]]
# The tables, the broken foreign keys, and each child table's INTEGER PRIMARY KEY, if any.
type ForeignKeyState = tuple[set[str], list[ForeignKeyProblem], dict[str, str | None]]

_MISSING = "missing table"
_MISMATCH = "foreign key mismatch"  # SQLite's text names both tables, which can be renamed


async def foreign_key_problems(conn: Connection) -> ForeignKeyState:
    """The tables of the database, and the foreign keys that are broken in it."""
    names = await conn.fetch("SELECT name FROM main.sqlite_schema WHERE type='table'", [])
    tables = {identifier_key(str(name)) for (name,) in names}
    problems: list[ForeignKeyProblem] = []
    children: dict[str, dict[object, str]] = {}  # child -> foreign key id -> its columns
    # foreign_key_check only lists broken rows. An empty child table can
    # still refer to a dropped parent, making subsequent inserts fail.
    numbered: dict[str, str | None] = {}
    # No HAVING without a GROUP BY: SQLite before 3.39 refuses it.
    for child, parent, number, seq, column, key in await conn.fetch(
        """SELECT child.name, fk."table", fk.id, fk.seq, fk."from",
           (SELECT CASE WHEN count(*) = 1 AND upper(max(type)) = 'INTEGER' THEN max(name) END
            FROM pragma_table_info(child.name, 'main') WHERE pk) FROM main.sqlite_schema AS child
           JOIN pragma_foreign_key_list(child.name, 'main') AS fk
           WHERE child.type='table' ORDER BY child.name, fk.id, fk.seq""",
        [],
    ):
        numbered[identifier_key(str(child))] = None if key is None else identifier_key(str(key))
        columns = children.setdefault(str(child), {})
        columns[number] = columns.get(number, "") + quote(identifier_key(str(column)))
        if seq == 0 and identifier_key(str(parent)) not in tables:
            problems.append((str(child), str(parent), _MISSING))
    for child, columns in children.items():
        try:
            rows = await conn.fetch(f"PRAGMA main.foreign_key_check({quote(child)})", [])
        except QueryTimeout:
            raise
        except DatabaseError as exc:  # the parent has no unique index on the columns
            reason = str(exc.original or exc)
            problems.append((child, "", _MISMATCH if _MISMATCH in reason else reason))
        else:
            problems += [(child, str(p), (rowid, columns[n])) for _, rowid, p, n in rows]
    return tables, problems, numbered


async def check_foreign_keys(conn: Connection, before: ForeignKeyState) -> None:
    """Refuse the foreign keys broken since ``before``; older ones are not the migration's."""
    tables, problems, numbered = await foreign_key_problems(conn)
    moved = tables ^ before[0]  # a renamed table keeps its broken rows
    # Rows whose rowid is gone or can be another one are only counted: the table changed to
    # WITHOUT ROWID, to another INTEGER PRIMARY KEY, or its name.
    unnumbered = {identifier_key(c) for c, _, w in (*problems, *before[1]) if w[0] is None}
    unnumbered |= {c for c in numbered if numbered[c] != before[2].get(c)}
    unnumbered |= moved

    def key(problem: ForeignKeyProblem) -> ForeignKeyProblem:
        child, parent, what = problem
        child, parent = identifier_key(child), identifier_key(parent)
        if child in unnumbered and isinstance(what, tuple):
            what = (None, what[1])
        return (
            "" if child in moved else child,
            "" if parent in moved and what != _MISSING else parent,
            what,
        )

    new = Counter(map(key, problems)) - Counter(map(key, before[1]))
    for problem in problems:
        if key(problem) not in new:
            continue
        child, parent, what = problem
        if what == _MISSING:
            raise MigrationError(
                f"SQLite foreign key from {child} refers to missing table {parent}"
            )
        raise MigrationError(
            "SQLite foreign key check failed, rolling back schema changes: "
            + (
                f"{child} has rows that refer to no row of {parent}"
                if parent
                else f"{child} refers to columns without a unique index"
                if what == _MISMATCH
                else str(what)
            )
        )


class SQLiteMigrations:
    def render(self, steps: Sequence[Step], *, qualify: bool = False) -> list[Statement]:
        del qualify
        return render_steps(steps)

    async def acquire_migration_lock(self, conn: Connection, timeout: float) -> None:
        from mizzle.dialects.sqlite.driver import SQLiteConnection

        assert isinstance(conn, SQLiteConnection)
        [(busy,)] = await conn.fetch("PRAGMA busy_timeout", [])
        milliseconds = max(0, min(2147483647, int(timeout * 1000)))
        try:
            try:
                await conn.execute(f"PRAGMA busy_timeout = {milliseconds}", [])
                await conn.execute("BEGIN IMMEDIATE", [], timeout if timeout > 0 else None)
            finally:
                await conn.restore_pragmas([("busy_timeout", busy)])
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


type _Dependents = dict[tuple[str, str, bool], str | None]


def _compile_dependents(db: sqlite3.Connection) -> _Dependents:
    """The error of every view and trigger, or None if it works. Compiling a statement,
    without running it, compiles the views it reads and the triggers it fires.

    Each is compiled as the database runs it, then (True in the key) without SQLite's
    reading of an unknown "name" as the string 'name', which hides a dropped column. Only
    one trigger exists at a time: a broken one must not hide what another does."""
    from mizzle.dialects.sqlite.introspect import tokens

    result: _Dependents = {}
    rows = cast(
        list[tuple[str, str, str, str]],
        db.execute(
            "SELECT type, name, tbl_name, sql FROM main.sqlite_schema "
            "WHERE type IN ('view', 'trigger') ORDER BY type DESC"  # views first
        ).fetchall(),
    )
    option = sqlite3.SQLITE_DBCONFIG_DQS_DML
    previous = db.getconfig(option)
    drops = {n: f"DROP TRIGGER IF EXISTS main.{quote(n)}" for k, n, *_ in rows if k == "trigger"}
    db.execute("SAVEPOINT mizzle_dependents")
    try:
        for drop in drops.values():
            db.execute(drop)
        for strict in (False, True):
            if strict:
                db.setconfig(option, False)
            for kind, name, table, definition in rows:
                target = f"main.{quote(table)}"
                # The first INSERT, UPDATE or DELETE keyword is the trigger's event.
                words = [w.upper() for w in tokens(definition)]
                event = next((w for w in words if w in ("INSERT", "UPDATE", "DELETE")), None)
                error = None
                try:
                    if kind == "trigger":
                        db.execute(definition)
                    if kind == "view":
                        probe = f"SELECT * FROM {target}"
                    elif event == "INSERT":
                        probe = f"INSERT INTO {target} DEFAULT VALUES"
                    elif event == "DELETE":
                        probe = f"DELETE FROM {target}"
                    else:
                        found = db.execute(
                            "SELECT name FROM pragma_table_xinfo(?, 'main') WHERE hidden = 0",
                            [table],
                        ).fetchall()
                        columns = [quote(c) for (c,) in cast(list[tuple[str]], found)]
                        probe = f"UPDATE {target} SET " + ", ".join(f"{c} = {c}" for c in columns)
                    db.execute(f"EXPLAIN {probe}").close()
                except sqlite3.Error as exc:
                    if exc.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT:
                        raise
                    error = str(exc)
                if kind == "trigger":
                    db.execute(drops[name])
                result[kind, name, strict] = error
    finally:
        db.setconfig(option, previous)
        if db.in_transaction:  # an interrupted write can end it
            db.execute("ROLLBACK TO mizzle_dependents")
            db.execute("RELEASE mizzle_dependents")
    return result


async def _dependents(conn: Connection) -> _Dependents:
    from mizzle.dialects.sqlite.driver import SQLiteConnection

    assert isinstance(conn, SQLiteConnection)
    db = conn._db  # pyright: ignore[reportPrivateUsage]
    return await conn._run(  # pyright: ignore[reportPrivateUsage]
        "EXPLAIN", lambda: _compile_dependents(db)
    )


async def check_views_and_triggers(conn: Connection, before: _Dependents) -> None:
    """legacy_alter_table skips SQLite's check of views and triggers. Refuse those that
    worked before the migration only: one may need a function that only the application
    registers, or a table that a later migration creates."""
    for (kind, name, strict), error in (await _dependents(conn)).items():
        if error and before.get((kind, name, strict), "") is None:
            raise MigrationError(
                f"SQLite {kind} {name} no longer works ({error}). Drop it "
                "before the change and recreate it after, in a custom migration"
            )


def _foreign_keys_after(sql: str, enabled: bool) -> bool | None:
    """The foreign key setting after ``sql``, or None when it is not that PRAGMA."""
    from mizzle.dialects.sqlite.driver import pragma
    from mizzle.dialects.sqlite.introspect import statement_command

    if statement_command(sql) != "PRAGMA" or pragma(sql)[0] != "foreign_keys":
        return None
    # SQLite reads every spelling of the value itself, outside a transaction.
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
        db.execute(f"PRAGMA foreign_keys = {int(enabled)}")
        try:
            db.execute(sql)
        except sqlite3.Error:
            return None  # running it reports the error
        return bool(db.getconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_FKEY))


# SQLite accepts these inside a transaction, and does not say that it ignores them.
_IGNORED_PRAGMAS = ("auto_vacuum", "encoding", "journal_mode", "page_size")
# These stay as set until the connection closes, which can be the one of an app.
_SESSION_PRAGMAS = frozenset(
    {
        *("automatic_index", "cache_size", "cell_size_check", "count_changes", "locking_mode"),
        *("full_column_names", "ignore_check_constraints", "legacy_alter_table"),
        *("recursive_triggers", "reverse_unordered_selects", "short_column_names"),
        *("temp_store", "trusted_schema", "writable_schema"),
    }
)


async def _session_pragmas(
    conn: Connection, statements: Sequence[Statement]
) -> list[tuple[str, object]]:
    """The settings that ``statements`` change, with their values before."""
    from mizzle.dialects.sqlite.driver import pragma
    from mizzle.dialects.sqlite.introspect import statement_command

    names = {"legacy_alter_table"}  # a rebuild sets it
    for statement in statements:
        if "pragma" in statement.sql.lower():
            parts = (p for p in split_sql(statement.sql) if statement_command(p) == "PRAGMA")
            names |= {name for name, changes in map(pragma, parts) if changes}
    found: list[tuple[str, object]] = []
    for name in sorted(names & _SESSION_PRAGMAS):
        # Some have no value to read in some builds of SQLite.
        found += [(name, value) for (value,) in await conn.fetch(f"PRAGMA {name}", [])]
    return found


async def _execute(conn: Connection, sql: str) -> None:
    """Run one migration statement, and say what to do about errors that need it."""
    from mizzle.dialects.sqlite.driver import pragma
    from mizzle.dialects.sqlite.introspect import statement_command

    if statement_command(sql) == "PRAGMA":
        name, changes = pragma(sql)
        if changes and name in _IGNORED_PRAGMAS:
            log.warning(
                "mizzle: PRAGMA %s has no effect in a migration, which runs in a transaction: "
                "run it on the database yourself",
                name,
            )
    try:
        await conn.execute(sql, [])
    except DatabaseError as exc:
        reason = str(exc.original)
        if broken := re.match(r"error in (view|trigger) (.+?)( after [a-z ]+)?: ", reason, re.S):
            kind, name = broken[1], broken[2]
            raise MigrationError(
                f"SQLite cannot make this change because of the {kind} {name} ({reason}). Fix "
                f"the {kind}, or drop it before the change and recreate it after, in a custom "
                f"migration\nSQL: {sql}"
            ) from exc
        if 'INSERT INTO main."__mizzle_new_' in sql and getattr(
            exc.original, "sqlite_errorcode", 0
        ) in (
            sqlite3.SQLITE_CONSTRAINT_TRIGGER,
            3091,  # SQLITE_CONSTRAINT_DATATYPE, in a STRICT table
            sqlite3.SQLITE_MISMATCH,  # an INTEGER PRIMARY KEY
        ):
            raise MigrationError(
                f"{reason}. Change the values that do not fit first\nSQL: {sql}"
            ) from exc
        raise


async def apply_sqlite(
    conn: Connection, statements: Sequence[Statement], after: tuple[str, list[object]] | None
) -> None:
    from mizzle.dialects.sqlite.driver import SQLiteConnection
    from mizzle.dialects.sqlite.introspect import tokens

    assert isinstance(conn, SQLiteConnection)
    settings = await _session_pragmas(conn, statements)  # a rollback does not undo a PRAGMA
    # SQLite checks views and triggers on some changes only: not on DROP TABLE, or on an
    # ADD COLUMN that a SELECT * in a trigger reads.
    changes_tables = any(
        "table" in text and ("drop" in text or "alter" in text)
        for text in (s.sql.lower() for s in statements)
    )
    [(enforced,)] = await conn.fetch("PRAGMA foreign_keys", [])
    # A generated migration runs without them from start to end, whatever it says.
    sets_keys = enforced and any(
        _foreign_keys_after(sql, True) is not None
        for s in statements
        if "foreign_keys" in s.sql.lower()
        for sql in split_sql(s.sql)
    )
    # migration_lock checks the foreign keys itself, before it commits. A seed has no lock.
    commits = not conn._db.in_transaction  # pyright: ignore[reportPrivateUsage]
    try:
        async with conn.foreign_keys(bool(enforced)), conn.transaction():
            before = await _dependents(conn) if changes_tables else {}
            keys = await foreign_key_problems(conn) if sets_keys and commits else None
            enabled = bool(enforced)
            for statement in statements:
                if not statement.transactional:
                    raise MigrationError("SQLite migrations must be transactional")
                for sql in split_sql(statement.sql):
                    words = list(tokens(sql))
                    if not words:
                        continue
                    if forbidden_command(sql):
                        raise MigrationError(
                            "SQLite migrations and seeds run in one transaction: remove BEGIN, "
                            "COMMIT, ROLLBACK, SAVEPOINT, RELEASE, ATTACH and DETACH"
                        )
                    if words[0].upper() == "DROP" and (operation := _table_operation(words)):
                        name, _ = operation
                        if await conn.fetch(
                            "SELECT 1 FROM main.sqlite_schema WHERE type='trigger' "
                            "AND tbl_name=? COLLATE NOCASE",
                            [name],
                        ):
                            raise MigrationError(
                                f"{name} has triggers, which DROP TABLE deletes: in a custom "
                                "migration, run DROP TRIGGER for each before it, and create "
                                "those to keep again after it"
                            )
                    await _execute(conn, sql)
                    # SQLite ignores PRAGMA foreign_keys in a transaction, and the usual
                    # table rebuild would then delete the rows of child tables.
                    if sets_keys and (value := _foreign_keys_after(sql, enabled)) is not None:
                        await conn.set_foreign_keys(value)
                        enabled = value
            if keys is not None:
                await check_foreign_keys(conn, keys)
            if changes_tables:
                await check_views_and_triggers(conn, before)
            if after is not None:
                await conn.execute(*after)
    finally:
        await conn.restore_pragmas(settings)
