"""MySQL schema changes and migration history.

MySQL commits before and after each CREATE, ALTER and DROP, so a migration of several
statements can stop in the middle. All changes of one table are therefore one ALTER TABLE,
which MySQL makes as a whole or not at all, and the history counts the statements that ran:
the next run goes on after them.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import re
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import cast, override

from mizzle.core.errors import (
    ConnectionError,
    DatabaseError,
    MigrationError,
    MigrationLockTimeout,
    SchemaError,
)
from mizzle.core.snapshot import (
    ColumnSnap,
    ForeignKeySnap,
    IndexSnap,
    Snapshot,
    TableSnap,
    key,
)
from mizzle.core.steps import (
    CreateSchema,
    CreateTable,
    DropTable,
    RenameColumn,
    RenameTable,
    SetTableSchema,
    Statement,
    Step,
)
from mizzle.dialects.base import Connection
from mizzle.dialects.mysql.compiler import DEFAULT_SCHEMA
from mizzle.dialects.mysql.ddl import (
    check_sql,
    collate,
    column_sql,
    create_table,
    foreign_key_sql,
    keys,
    primary_key_sql,
    quote,
    table_sql,
)
from mizzle.dialects.mysql.introspect import MIGRATIONS_TABLE, has_collation
from mizzle.dialects.mysql.text import (
    first_token,
    mentions,
    rewrite,
    split,
    unquote,
    user_variables,
)
from mizzle.dialects.mysql.types import quoted


@dataclass(frozen=True)
class AlterTable(Step):
    """All changes of one table, in one statement."""

    schema: str
    table: str
    clauses: tuple[str, ...]
    changes: tuple[str, ...]
    losses: bool = False

    @property
    @override
    def data_loss(self) -> bool:
        return self.losses

    @override
    def describe(self) -> str:
        return f"change table {self.table}: {', '.join(self.changes)}"


_INTS = ("tinyint", "smallint", "mediumint", "int", "bigint")
_TEXTS = ("tinytext", "text", "mediumtext", "longtext")
_BLOBS = ("tinyblob", "blob", "mediumblob", "longblob")
_KIND = re.compile(r"(\w+)(?:\((\d+)(?:,(\d+))?\))?( unsigned)?")


def widens(old: str, new: str) -> bool:
    """Whether every value of type ``old`` fits ``new`` unchanged."""
    old, new = old.removesuffix(" auto_increment"), new.removesuffix(" auto_increment")
    if old == new:
        return True
    if old.startswith("enum(") and new.startswith("enum("):
        return set(_labels(old)) <= set(_labels(new))
    a, b = _KIND.fullmatch(old), _KIND.fullmatch(new)
    if a is None or b is None:
        return False
    x, y = a[1], b[1]
    n, m = int(a[2] or 0), int(b[2] or 0)
    if x in _INTS and y in _INTS:
        grows = _INTS.index(y) - _INTS.index(x)
        return grows >= 0 if a[4] == b[4] else grows > 0 and bool(a[4])
    if x == y == "decimal":
        scale, other = int(a[3] or 0), int(b[3] or 0)
        return other >= scale and m - other >= n - scale
    if x in ("char", "varchar") and y == "varchar":
        return m >= n
    if x in ("binary", "varbinary") and y == "varbinary":
        return m >= n
    if x == y and x in ("char", "datetime", "timestamp", "time"):
        return m >= n
    if x in ("char", "varchar") and y in _TEXTS:
        # A character is at most 4 bytes.
        return n * 4 <= 255 or y != "tinytext"
    if x in ("binary", "varbinary") and y in _BLOBS:
        return n <= 255 or y != "tinyblob"
    for sizes in (_TEXTS, _BLOBS):
        if x in sizes and y in sizes:
            return sizes.index(y) >= sizes.index(x)
    return (x, y) == ("float", "double")


def enum_labels(kind: str) -> list[str] | None:
    """The labels of an ENUM that ``mysql_enum()`` can hold, else None."""
    labels = _labels(kind) if kind.startswith("enum(") else []
    fits = all(v and v == v.rstrip(" ") for v in labels)
    return labels if labels and fits and len({v.lower() for v in labels}) == len(labels) else None


def _labels(kind: str) -> list[str]:
    return [unquote(m[0]) for m in re.finditer(r"'(?:[^'\\]|''|\\.)*'", kind)]


def _virtual(column: ColumnSnap) -> bool:
    return "generated" in column and not column["generated"]["stored"]


def _renamed(column: ColumnSnap, renames: Mapping[str, str]) -> ColumnSnap:
    """An old column with the new names in its expressions."""
    out = column.copy()
    if out["default"] is not None:
        out["default"] = rewrite(out["default"], renames)
    if generated := out.get("generated"):
        text = rewrite(generated["expression"], renames)
        out["generated"] = {"expression": text, "stored": generated["stored"]}
    return out


@dataclass
class _Change:
    """What one table that stays needs."""

    old: TableSnap  # with its new name, and new column names in its keys
    new: TableSnap
    written: TableSnap
    renames: dict[str, str]  # columns, old: new
    clauses: list[str] = field(default_factory=list[str])
    said: list[str] = field(default_factory=list[str])
    later: list[str] = field(default_factory=list[str])  # clauses after the columns
    losses: bool = False
    # Columns whose foreign keys must go before the change, and come back after it.
    moved: set[str] = field(default_factory=set[str])
    lost_keys: list[list[str]] = field(default_factory=list[list[str]])
    dropped_checks: list[str] = field(default_factory=list[str])
    added_checks: list[str] = field(default_factory=list[str])

    @property
    def collations(self) -> tuple[str | None, str | None]:
        return collate(self.old), collate(self.new)

    def _collation(self, column: ColumnSnap, table: str | None) -> str | None:
        """A column without a collation of its own gets that of the table when it is made."""
        return column.get("collation", table) if has_collation(column["type"]) else None

    def plan(self) -> None:
        old, new, written = self.old, self.new, self.written
        back = {b: a for a, b in self.renames.items()}
        before = {n: _renamed(c, self.renames) for n, c in old["columns"].items()}
        # MySQL cannot make a VIRTUAL column of another one, or the other way round.
        rebuilt = {
            n
            for n, c in new["columns"].items()
            if n in before and _virtual(before[n]) != _virtual(c)
        }
        gone = [n for n in before if n not in new["columns"]]
        fresh = {*rebuilt, *(n for n in new["columns"] if n not in before)}
        # A generated column cannot read one after it: a column made again goes to the end.
        place = {n: i for i, n in enumerate(before)}
        for _ in new["columns"]:
            for n, c in new["columns"].items():
                if n in fresh or "generated" not in c:
                    continue
                later = {
                    m
                    for m, d in new["columns"].items()
                    if "generated" in d and (m in fresh or place[m] > place[n])
                }
                if mentions(c["generated"]["expression"], later):
                    rebuilt.add(n)
                    fresh.add(n)

        # An expression on a column that gets another name or goes away: MySQL refuses it.
        touched = {*self.renames, *self.renames.values(), *gone, *rebuilt}
        checks = {n: rewrite(c["expression"], self.renames) for n, c in old["checks"].items()}
        for name, text in checks.items():
            wanted = new["checks"].get(name)
            if wanted and wanted["expression"] == text and not mentions(text, touched):
                continue
            self.clauses.append(f"DROP CHECK {quote(name)}")
            self.dropped_checks.append(name)
            if not wanted or wanted["expression"] != text:
                self.said.append(f"drop check {name}")
        added_checks = [
            c for n, c in written["checks"].items() if n in self.dropped_checks or n not in checks
        ]
        self.added_checks = [c["name"] for c in added_checks]

        self._keys(touched, rebuilt, before, gone, back)
        for name in new["columns"]:
            if name in fresh:
                self.clauses.append(f"ADD COLUMN {column_sql(written['columns'][name])}")
                self.said.append(f"{'make again' if name in rebuilt else 'add'} column {name}")
        self.clauses += self.later
        for check in added_checks:
            self.clauses.append(f"ADD {check_sql(check)}")
            was = checks.get(check["name"])
            if was is None or was != new["checks"][check["name"]]["expression"]:
                self.said.append(f"add check {check['name']}")
        if self.collations[0] != self.collations[1]:
            if self.collations[1] is None:
                raise SchemaError(
                    f"{new['name']}: MySQL cannot take back a table's collate; set it to the "
                    "collation of the database"
                )
            self.clauses.append(f"COLLATE = {collate(written)}")
            self.said.append(f"collate {self.collations[1]}")
        if old.get("comment") != new.get("comment"):
            self.clauses.append(f"COMMENT = {quoted(new.get('comment') or '')}")
            self.said.append("comment")

    def _keys(
        self,
        touched: set[str],
        rebuilt: set[str],
        before: dict[str, ColumnSnap],
        gone: list[str],
        back: dict[str, str],
    ) -> None:
        """The keys and the columns that stay, in the order MySQL needs."""
        old, new, written = self.old, self.new, self.written
        was, now, sql = _definitions(old, self.renames), _definitions(new, {}), keys(written)
        # An index on an expression also holds what its generated columns read.
        read = set(touched)
        for name, column in before.items():
            if mentions(column.get("generated", {}).get("expression"), read):
                read |= {name, back.get(name, name)}
        stay = {n for n in was if now.get(n) == was[n] and not self._stale(old, n, read, rebuilt)}
        freed = [n for n in was if n not in stay]
        needed = [n for n in now if n not in stay]
        for name in list(freed):
            match = next(
                (n for n in needed if n not in was and now[n] == was[name] and name not in now),
                None,
            )
            if match is not None and not self._stale(old, name, read, rebuilt):
                freed.remove(name)
                needed.remove(match)
                self.later.append(f"RENAME INDEX {quote(name)} TO {quote(match)}")
                self.said.append(f"rename index {name} to {match}")
        for name in freed:
            self.clauses.append(f"DROP INDEX {quote(name)}")
            if now.get(name) != was[name]:
                self.said.append(f"drop index {name}")
            if name in old["uniques"]:
                self.lost_keys.append(old["uniques"][name]["columns"])
            elif name in old["indexes"]:
                self.lost_keys.append(old["indexes"][name]["columns"])
        old_pk, new_pk = old["primary_key"], new["primary_key"]
        a = old_pk["columns"] if old_pk else None
        b = new_pk["columns"] if new_pk else None
        again = bool(a and rebuilt & set(a))
        if a is not None and (a != b or again):
            self.clauses.append("DROP PRIMARY KEY")
            self.lost_keys.append(a)
            self.said.append("drop primary key")
        for name in [*gone, *sorted(rebuilt)]:
            self.clauses.append(f"DROP COLUMN {quote(back.get(name, name))}")
            self.moved.add(name)
            if "generated" not in before[name] or (
                name in rebuilt and "generated" not in new["columns"][name]
            ):
                self.losses = True
            if name not in rebuilt:
                self.said.append(f"drop column {name}")
        for name, column in new["columns"].items():
            if name not in before or name in rebuilt:
                continue
            self._column(before[name], column, back.get(name, name), touched)
        if b is not None and (a != b or again):
            self.later.append(f"ADD {primary_key_sql(written)}")
            self.said.append("add primary key")
        for name in needed:
            self.later.append(f"ADD {sql[name]}")
            if now[name] != was.get(name):
                self.said.append(f"add index {name}")

    def _stale(self, table: TableSnap, name: str, touched: set[str], rebuilt: set[str]) -> bool:
        index = table["indexes"].get(name)
        columns = set(index["columns"]) if index else set[str]()
        if unique := table["uniques"].get(name):
            columns = set(unique["columns"])
        if fk := table["foreign_keys"].get(name):
            columns |= set(fk["columns"])
        return bool(columns & rebuilt) or (
            index is not None and mentions(index.get("expression"), touched)
        )

    def _column(self, was: ColumnSnap, now: ColumnSnap, old_name: str, touched: set[str]) -> None:
        name = now["name"]
        text = f"{was['default'] or ''} {was.get('generated', {}).get('expression') or ''}"
        parts = [
            what
            for what, differs in (
                ("type", was["type"] != now["type"]),
                (
                    "collation",
                    self._collation(was, self.collations[0])
                    != self._collation(now, self.collations[1]),
                ),
                ("null", was["not_null"] != now["not_null"]),
                ("default", was["default"] != now["default"]),
                ("expression", was.get("generated") != now.get("generated")),
                ("on update", bool(was.get("on_update")) != bool(now.get("on_update"))),
                ("comment", was.get("comment") != now.get("comment")),
            )
            if differs
        ]
        if old_name != name:
            self.said.append(f"rename column {old_name} to {name}")
        if parts or mentions(text, touched):
            definition = column_sql(self.written["columns"][name])
            verb = "MODIFY COLUMN" if old_name == name else f"CHANGE COLUMN {quote(old_name)}"
            self.clauses.append(f"{verb} {definition}")
        elif old_name != name:
            self.clauses.append(f"RENAME COLUMN {quote(old_name)} TO {quote(name)}")
        # MySQL refuses NOT NULL as well when it has to copy the table.
        if {"type", "collation", "expression"} & set(parts) or (
            "null" in parts and now["not_null"]
        ):
            self.moved.add(name)
        if "type" in parts:
            self.said.append(f"change type of {name} from {was['type']} to {now['type']}")
            self.losses |= "generated" not in was and not widens(was["type"], now["type"])
        if "generated" in now and "generated" not in was:
            self.losses = True
        if parts and parts != ["type"]:
            listed = ", ".join(p for p in parts if p != "type")
            self.said.append(f"change {listed} of {name}")


def _definitions(table: TableSnap, renames: Mapping[str, str]) -> dict[str, str]:
    """The keys to compare: without their names."""
    out: dict[str, str] = {}
    for name, sql in keys(table).items():
        index = table["indexes"].get(name)
        text = rewrite(sql, renames) if index and "expression" in index else sql
        out[name] = text.replace(quote(name), "", 1)
    return out


def _same_fk(a: ForeignKeySnap | None, b: ForeignKeySnap) -> bool:
    return a is not None and all(
        a[k] == b[k]
        for k in ("columns", "ref_schema", "ref_table", "ref_columns", "on_delete", "on_update")
    )


def _constraint_names(tables: Sequence[TableSnap]) -> set[tuple[str, str]]:
    return {(t["schema"], n.lower()) for t in tables for n in (*t["checks"], *t["foreign_keys"])}


def _follow_rename(table: TableSnap, old: str, new: str) -> None:
    """RENAME TABLE also renames the constraints that MySQL named after the table."""
    implicit = keys(table).keys() & table["foreign_keys"].keys()
    for name in [n for n in table["checks"] if n.startswith(f"{old}_chk_")]:
        check = table["checks"].pop(name)
        check["name"] = new + name[len(old) :]
        table["checks"][check["name"]] = check
    for name in [n for n in table["foreign_keys"] if n.startswith(f"{old}_ibfk_")]:
        fk = table["foreign_keys"].pop(name)
        fk["name"] = new + name[len(old) :]
        table["foreign_keys"][fk["name"]] = fk
        if name in implicit:  # the index keeps its name
            table["indexes"][name] = IndexSnap(
                name=name, columns=fk["columns"], unique=False, where=None
            )


def _free_check_names(changes: Sequence[_Change]) -> list[Step]:
    """A check name that goes to another table: MySQL has one space of them for all."""
    steps: list[Step] = []
    for change in changes:
        table = change.new
        wanted = {
            name.lower()
            for other in changes
            if other is not change and other.new["schema"] == table["schema"]
            for name in other.added_checks
        }
        for name in change.dropped_checks:
            if name.lower() in wanted:
                clause = f"DROP CHECK {quote(name)}"
                change.clauses.remove(clause)
                said = (f"release check {name}",)
                steps.append(AlterTable(table["schema"], table["name"], (clause,), said))
    return steps


def plan(
    old_tables: Mapping[str, TableSnap],
    new: Snapshot,
    written: Snapshot,
    schemas: Sequence[str],
    renames: Sequence[Step],
) -> list[Step]:
    """``old_tables`` have their new names already, as ``renames`` gives them."""
    steps: list[Step] = [CreateSchema(s) for s in schemas]
    columns: dict[str, dict[str, str]] = {}
    for step in renames:
        if isinstance(step, RenameColumn):
            columns.setdefault(key(step.schema, step.table), {})[step.old] = step.new
        else:
            steps.append(step)
        if isinstance(step, RenameTable):
            table = next(
                t
                for t in old_tables.values()
                if (t["schema"], t["name"]) == (step.schema, step.new)
            )
            _follow_rename(table, step.old, step.new)
    changes: dict[str, _Change] = {}
    for k, table in new["tables"].items():
        if (before := old_tables.get(k)) is not None:
            change = _Change(before, table, written["tables"][k], columns.get(k, {}))
            change.plan()
            changes[k] = change
    created = [t for k, t in written["tables"].items() if k not in old_tables]
    dropped = [t for k, t in old_tables.items() if k not in new["tables"]]

    def moves(k: str, fk: ForeignKeySnap) -> bool:
        """Whether MySQL refuses the changes while the foreign key is there."""
        ref = changes.get(key(fk["ref_schema"], fk["ref_table"]))
        own = changes.get(k)
        n = len(fk["ref_columns"])
        return bool(
            (own and own.moved & set(fk["columns"]))
            or (ref and ref.moved & set(fk["ref_columns"]))
            or (ref and any(lost[:n] == fk["ref_columns"] for lost in ref.lost_keys))
        )

    late: list[Step] = []
    for k, table in old_tables.items():
        stays = k in new["tables"]
        wanted = new["tables"][k]["foreign_keys"] if stays else {}
        out: list[str] = []
        said: list[str] = []
        for name, fk in table["foreign_keys"].items():
            same = name in wanted and _same_fk(fk, wanted[name])
            if (same or not stays) and not moves(k, fk):  # one of a dropped table goes with it
                continue
            out.append(name)
            if stays and not same:
                said.append(f"drop foreign key {name}")
        if out:
            clauses = tuple(f"DROP FOREIGN KEY {quote(n)}" for n in out)
            said = said or [f"release foreign key {n}" for n in out]
            steps.append(AlterTable(table["schema"], table["name"], clauses, tuple(said)))
        if stays:
            late += _add_foreign_keys(written["tables"][k], table, out)
    drops: list[Step] = [DropTable(t["schema"], t["name"]) for t in dropped]
    # At the end, so that nothing is lost when an earlier statement fails; but MySQL has one
    # space of constraint names for all tables.
    early = bool(_constraint_names(dropped) & _constraint_names([*written["tables"].values()]))
    steps += drops if early else []
    steps += _free_check_names([*changes.values()])
    for change in changes.values():
        if change.clauses:
            table = change.new
            steps.append(
                AlterTable(
                    table["schema"],
                    table["name"],
                    tuple(change.clauses),
                    tuple(change.said) or ("make keys again",),
                    change.losses,
                )
            )
    steps += [CreateTable(t) for t in created]
    for table in created:
        late += _add_foreign_keys(table, None, [])
    return [*steps, *late, *([] if early else drops)]


def _own_indexes(table: TableSnap, old: TableSnap | None, added: list[str]) -> Iterator[str]:
    """MySQL drops an index that it made for a foreign key when another key can take its place.
    Such an index has the name of the column, or of a foreign key. A new name, even the same
    one, makes it one of the table."""
    if old is None:
        return
    columns = [table["foreign_keys"][n]["columns"] for n in added]
    for name in sorted(keys(table).keys() & keys(old).keys() - table["uniques"].keys()):
        own = (table["indexes"].get(name) or table["foreign_keys"][name])["columns"]
        given = name in old["foreign_keys"] or re.fullmatch(
            rf"{re.escape(own[0])}(_\d+)?" if own else "", name
        )
        if own in columns and given:
            yield f"RENAME INDEX {quote(name)} TO {quote(name)}"


def _add_foreign_keys(table: TableSnap, old: TableSnap | None, dropped: list[str]) -> list[Step]:
    names = [
        n
        for n in table["foreign_keys"]
        if old is None or n not in old["foreign_keys"] or n in dropped
    ]
    if not names:
        return []
    clauses = (
        *_own_indexes(table, old, names),
        *(f"ADD {foreign_key_sql(table, table['foreign_keys'][n])}" for n in names),
    )
    return [
        AlterTable(
            table["schema"], table["name"], clauses, tuple(f"add foreign key {n}" for n in names)
        )
    ]


def render(steps: Sequence[Step]) -> list[Statement]:
    out: list[str] = []
    drops: list[str] = []
    for step in steps:
        if not isinstance(step, DropTable) and drops:
            out.append(f"DROP TABLE {', '.join(drops)}")
            drops = []
        match step:
            case AlterTable():
                target = table_sql(step.schema, step.table)
                out.append(f"ALTER TABLE {target}\n  " + ",\n  ".join(step.clauses))
            case CreateTable():
                out.append(create_table(step.table, strict=True))
            case DropTable():  # in one statement they may point to each other
                drops.append(table_sql(step.schema, step.name))
            case RenameTable():
                a, b = table_sql(step.schema, step.old), table_sql(step.schema, step.new)
                out.append(f"RENAME TABLE {a} TO {b}")
            case SetTableSchema():
                a, b = table_sql(step.schema, step.name), table_sql(step.new_schema, step.name)
                out.append(f"RENAME TABLE {a} TO {b}")
            case CreateSchema():
                out.append(f"CREATE DATABASE IF NOT EXISTS {quote(step.name)}")
            case _:
                raise SchemaError(f"MySQL cannot {step.describe()}")
    if drops:
        out.append(f"DROP TABLE {', '.join(drops)}")
    return [Statement(sql) for sql in out]


# -- history -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Partial:
    """A migration that stopped: the first ``done`` of its statements ran."""

    name: str
    hash: str  # of those statements
    done: int
    variables: dict[str, object]  # the user variables after them, see _variables()


_NO_TABLE = ("42S02", "42000")  # no such table or database yet


def history(schema: str) -> str:
    return table_sql(schema, MIGRATIONS_TABLE)


def _digest(statements: Sequence[Statement]) -> str:
    return hashlib.sha256("\0".join(s.sql for s in statements).encode()).hexdigest()


async def partial(conn: Connection, schema: str) -> Partial | None:
    try:
        rows = await conn.fetch(
            f"SELECT name, hash, done, CAST(variables AS CHAR) FROM {history(schema)} "
            "WHERE done IS NOT NULL",
            [],
        )
    except DatabaseError as exc:
        if exc.sqlstate in _NO_TABLE:
            return None
        raise
    if not rows:
        return None
    name, digest, done, variables = rows[0]
    text = str(variables or "{}")
    kept = cast("dict[str, object]", json.loads(text, parse_float=Decimal))
    return Partial(str(name), str(digest), int(str(done)), kept)


_CHANGES_ROWS = re.compile(r"(INSERT|UPDATE|DELETE|REPLACE)\b", re.IGNORECASE)
_SESSION = re.compile(r"(SET|USE)\b", re.IGNORECASE)
# What a migration may SET for itself, and the next one must not get.
_SETTINGS = (
    *("sql_mode", "foreign_key_checks", "unique_checks", "time_zone", "lc_time_names"),
    *("character_set_client", "character_set_connection", "character_set_results"),
    *("collation_connection", "transaction_read_only", "transaction_isolation"),
    *("sql_safe_updates", "sql_select_limit", "default_storage_engine", "group_concat_max_len"),
    *("lock_wait_timeout", "innodb_lock_wait_timeout", "div_precision_increment"),
)
_LAST_ID = ""  # LAST_INSERT_ID() among the user variables


def _variables(statements: Sequence[Statement]) -> str:
    """A JSON object of the user variables that ``statements`` name: a run that goes on
    after them is another session, and must have the same values."""
    names = dict.fromkeys(n for s in statements for n in user_variables(s.sql))
    pairs = [f"{quoted(n)}, @{quote(n)}" for n in names]
    return f"JSON_OBJECT({', '.join([f"'{_LAST_ID}', LAST_INSERT_ID()", *pairs])})"


async def _restore(conn: Connection, variables: Mapping[str, object]) -> None:
    for name, value in variables.items():
        if isinstance(value, str) and value.startswith("base64:type"):  # bytes, in JSON
            value = base64.b64decode(value.split(":", 2)[2])
        if name == _LAST_ID:
            await conn.execute("DO LAST_INSERT_ID(?)", [value])
        else:
            await conn.execute(f"SET @{quote(name)} = ?", [value])


def _only_variables(sql: str) -> bool:
    """Whether a SET is of user variables alone."""
    body = sql[first_token(sql) :]
    parts = split(body[3:], ",") if body[:3].upper() == "SET" else [""]
    return all(re.match(r"\s*@[^@]", p) for p in parts)


async def _settings(conn: Connection) -> list[object]:
    names = ", ".join(f"@@SESSION.{s}" for s in _SETTINGS)
    [row] = await conn.fetch(f"SELECT DATABASE(), {names}", [])
    return list(row)


async def _put_back(conn: Connection, settings: Sequence[object]) -> None:
    now = await _settings(conn)
    if settings[0] is not None and now[0] != settings[0]:
        await conn.execute(f"USE {quote(str(settings[0]))}", [])
    for setting, was, value in zip(_SETTINGS, settings[1:], now[1:], strict=True):
        if was != value:
            await conn.execute(f"SET SESSION {setting} = ?", [was])


def changes_rows_only(statements: Sequence[Statement]) -> bool:
    """Whether they can run in one transaction: MySQL commits at each CREATE and DROP."""
    starts = [(s.sql, first_token(s.sql)) for s in statements]
    return all(_CHANGES_ROWS.match(*s) or _SESSION.match(*s) for s in starts)


async def apply(
    conn: Connection, schema: str, name: str, hash: str, statements: Sequence[Statement]
) -> None:
    """Run a migration, or the rest of one that stopped."""
    table = history(schema)
    start = 0
    if (stopped := await partial(conn, schema)) is not None:
        start = stopped.done
        ran = statements[:start]
        if stopped.name != name or len(ran) < start or _digest(ran) != stopped.hash:
            raise MigrationError(
                f"{stopped.name} stopped after {start} statement(s), and these are not the same "
                "in migration.sql any more: MySQL cannot undo them, so put them back. You can "
                "change the statements after them"
            )
    else:
        await conn.execute(
            f"INSERT INTO {table} (name, hash, done) VALUES (?, ?, 0)", [name, _digest([])]
        )
    settings = await _settings(conn)
    try:
        if stopped:
            await _restore(conn, stopped.variables)  # a SET below may read them
        for i, statement in enumerate(statements):
            sql = statement.sql
            if i < start:
                # The later ones may need it.
                if _SESSION.match(sql, first_token(sql)) and not _only_variables(sql):
                    await conn.execute(sql, [])
                if stopped and i == start - 1:
                    await _restore(conn, stopped.variables)
                continue
            count = (
                f"UPDATE {table} SET done = ?, hash = ?, "
                f"variables = {_variables(statements[: i + 1])} WHERE name = ?"
            )
            done: list[object] = [i + 1, _digest(statements[: i + 1]), name]
            try:
                if _CHANGES_ROWS.match(sql, first_token(sql)):
                    async with conn.transaction():
                        await conn.execute(sql, [])
                        await conn.execute(count, done)
                else:
                    await conn.execute(sql, [])
                    await conn.execute(count, done)
            except DatabaseError as exc:
                raise MigrationError(
                    f"{name} stopped at statement {i + 1} of {len(statements)}: {exc}\n"
                    + (f"The {i} before it stay, as MySQL cannot undo them. " if i else "")
                    + "Fix the cause and run migrate again: it goes on with this statement"
                ) from exc
        await conn.execute(
            f"UPDATE {table} SET done = NULL, hash = ?, variables = NULL, "
            "applied_at = CURRENT_TIMESTAMP(6) WHERE name = ?",
            [hash, name],
        )
    finally:
        with contextlib.suppress(ConnectionError):  # else it hides the migration's own error
            await _put_back(conn, settings)


class MySQLMigrations:
    def render(self, steps: Sequence[Step], *, qualify: bool = False) -> list[Statement]:
        del qualify
        return render(steps)

    async def acquire_migration_lock(self, conn: Connection, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while True:
            [row] = await conn.fetch(f"SELECT GET_LOCK({_LOCK}, 0)", [])
            if row[0]:
                return
            if time.monotonic() >= deadline:
                raise MigrationLockTimeout(
                    f"another migration run held the lock for more than {timeout:g}s"
                )
            await asyncio.sleep(0.2)

    async def release_migration_lock(self, conn: Connection) -> None:
        await conn.fetch(f"SELECT RELEASE_LOCK({_LOCK})", [])

    async def ensure_migrations_table(self, conn: Connection, schema: str) -> None:
        if schema != DEFAULT_SCHEMA and not await conn.fetch(
            "SELECT 1 FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = ?", [schema]
        ):
            await conn.execute(f"CREATE DATABASE IF NOT EXISTS {quote(schema)}", [])
        await conn.execute(
            f"CREATE TABLE IF NOT EXISTS {history(schema)} (id int NOT NULL AUTO_INCREMENT, "
            "name varchar(255) COLLATE utf8mb4_bin NOT NULL, hash char(64) NOT NULL, "
            "applied_at timestamp(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), "
            "done int NULL COMMENT 'statements that ran, when the migration stopped', "
            "variables json NULL, PRIMARY KEY (id), UNIQUE KEY name (name))",
            [],
        )

    async def drop_migrations_table(self, conn: Connection, schema: str) -> None:
        await conn.execute(f"DROP TABLE IF EXISTS {history(schema)}", [])

    async def applied_migrations(self, conn: Connection, schema: str) -> dict[str, str]:
        try:
            rows = await conn.fetch(
                f"SELECT name, hash FROM {history(schema)} WHERE done IS NULL ORDER BY id", []
            )
        except DatabaseError as exc:
            if exc.sqlstate in _NO_TABLE:
                return {}
            raise
        return {str(name): str(digest) for name, digest in rows}

    def record_migration(self, schema: str, name: str, hash: str) -> tuple[str, list[object]]:
        return f"INSERT INTO {history(schema)} (name, hash) VALUES (?, ?)", [name, hash]

    def forget_migration(self, schema: str, name: str) -> tuple[str, list[object]]:
        return f"DELETE FROM {history(schema)} WHERE name = ?", [name]


# User locks are of the whole server, and their names have at most 64 characters. MySQL 9 has no
# SHA1().
_LOCK = "CONCAT('mizzle:', LEFT(SHA2(DATABASE(), 256), 40))"
