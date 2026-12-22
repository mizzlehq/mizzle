"""Initial table and index creation from a validated Python schema."""

from __future__ import annotations

import re

from mizzle.core.errors import SchemaError
from mizzle.core.snapshot import ColumnSnap, IndexSnap, Snapshot, TableSnap
from mizzle.dialects.sqlite.compiler import SQLiteCompiler
from mizzle.dialects.sqlite.types import builder_name, identifier_key

quote = SQLiteCompiler().quote


def names_sql(names: list[str]) -> str:
    return "(" + ", ".join(quote(n) for n in names) + ")"


def expression(text: str) -> str:
    # A trailing -- comment would swallow the closing parenthesis or semicolon.
    return text + "\n" if "--" in text.rsplit("\n", 1)[-1] else text


def column_sql(c: ColumnSnap, primary: str | None = None) -> str:
    if "identity" in c or "comment" in c:
        raise SchemaError("SQLite does not support identity clauses or column comments")

    declared = c["type"]
    # A custom declared type is a single name, never SQL clauses.
    text = quote(c["name"])
    if declared:
        text += " " + (declared if builder_name(declared) else quote(declared))
    if c["type"] == "INTEGER AUTOINCREMENT":
        if primary is None:
            raise SchemaError("SQLite serial() requires a single-column primary key")
        text = f"{quote(c['name'])} INTEGER CONSTRAINT {quote(primary)} PRIMARY KEY AUTOINCREMENT"
    if c["not_null"]:
        text += " NOT NULL"
    if (default := c["default"]) is not None:
        # Defaults can also come from raw .mizzle and Studio expressions. SQLite
        # silently stores out-of-range decimal integers as approximate REALs.
        if declared in ("INTEGER", "INTEGER AUTOINCREMENT") and re.fullmatch(
            r"[+-]?[0-9]+", default.strip()
        ):
            digits = default.strip().lstrip("+-0") or "0"
            limit = 2**63 if default.strip().startswith("-") else 2**63 - 1
            if len(digits) > 19 or int(digits) > limit:
                raise SchemaError(f"{c['name']}: SQLite integer default must fit in signed 64 bits")
        text += f" DEFAULT ({expression(default)})"
    if collation := c.get("collation"):
        text += f" COLLATE {quote(collation)}"
    if generated := c.get("generated"):
        mode = "STORED" if generated["stored"] else "VIRTUAL"
        text += f" GENERATED ALWAYS AS ({expression(generated['expression'])}) {mode}"
    return text


def require_reproducible(table: TableSnap) -> None:
    if reason := table.get("sqlite_unsupported"):
        raise SchemaError(f"SQLite table {table['name']} uses {reason}, use a custom migration")


def create_table(table: TableSnap, *, strict: bool = False) -> str:
    require_reproducible(table)
    if any(key in table for key in ("comment", "rls", "policies", "unlogged")):
        raise SchemaError(f"unsupported SQLite table options on {table['name']}")
    if all("generated" in c for c in table["columns"].values()):
        raise SchemaError(f"SQLite needs a column that is not generated in {table['name']}")
    if len({identifier_key(c) for c in table["columns"]}) < len(table["columns"]):
        raise SchemaError(f"two columns of {table['name']} differ only in case")
    flags = table.get("options", {})
    if any(k not in ("strict", "without_rowid") or v != "true" for k, v in flags.items()):
        raise SchemaError("SQLite storage supports strict=True and without_rowid=True")
    if "without_rowid" in flags and not table["primary_key"]:
        raise SchemaError("SQLite WITHOUT ROWID requires a primary key")
    if "without_rowid" in flags and any(
        c["type"] == "INTEGER AUTOINCREMENT" for c in table["columns"].values()
    ):
        raise SchemaError("SQLite WITHOUT ROWID cannot use AUTOINCREMENT")
    if "strict" in flags and any(
        c["type"] not in ("INTEGER", "INTEGER AUTOINCREMENT", "INT", "TEXT", "BLOB", "REAL", "ANY")
        for c in table["columns"].values()
    ):
        raise SchemaError("SQLite STRICT tables require native storage types")
    suffix = " " + ", ".join(k.upper().replace("_", " ") for k in sorted(flags)) if flags else ""
    pk = table["primary_key"]
    parts = [
        column_sql(c, pk["name"] if pk and pk["columns"] == [c["name"]] else None)
        for c in table["columns"].values()
    ]
    if pk:
        if pk.get("deferrable"):
            raise SchemaError("SQLite cannot defer primary keys")
        if not any(c["type"] == "INTEGER AUTOINCREMENT" for c in table["columns"].values()):
            parts.append(f"CONSTRAINT {quote(pk['name'])} PRIMARY KEY {names_sql(pk['columns'])}")
    for unique in table["uniques"].values():
        if unique.get("deferrable") or unique.get("nulls_not_distinct"):
            raise SchemaError("unsupported SQLite unique constraint")
        parts.append(f"CONSTRAINT {quote(unique['name'])} UNIQUE {names_sql(unique['columns'])}")
    for check in table["checks"].values():
        if check.get("not_valid"):
            raise SchemaError("SQLite cannot defer check validation")
        parts.append(f"CONSTRAINT {quote(check['name'])} CHECK ({expression(check['expression'])})")
    for fk in table["foreign_keys"].values():
        if fk["ref_schema"] != "main" or fk.get("not_valid"):
            raise SchemaError("unsupported SQLite foreign key")
        clause = (
            f"CONSTRAINT {quote(fk['name'])} FOREIGN KEY {names_sql(fk['columns'])} "
            f"REFERENCES {quote(fk['ref_table'])} {names_sql(fk['ref_columns'])}"
        )
        for event, action in (("DELETE", fk["on_delete"]), ("UPDATE", fk["on_update"])):
            if action:
                if action not in {"cascade", "restrict", "set null", "set default", "no action"}:
                    raise SchemaError("unsupported SQLite foreign key action")
                clause += f" ON {event} {action.upper()}"
        if fk.get("deferrable"):
            clause += " DEFERRABLE"
            if fk.get("initially_deferred"):
                clause += " INITIALLY DEFERRED"
        parts.append(clause)
    guard = "" if strict else "IF NOT EXISTS "
    return f"CREATE TABLE {guard}main.{quote(table['name'])} ({', '.join(parts)}){suffix}"


def create_statements(snapshot: Snapshot) -> list[str]:
    if snapshot["schemas"] or snapshot["enums"] or snapshot.get("roles"):
        raise SchemaError("SQLite schema creation supports only the main database")
    # Tables and indexes share a case-insensitive namespace. IF NOT EXISTS
    # would silently skip the second definition, even for a unique index.
    names: set[str] = set()

    def reserve(name: str) -> None:
        key = identifier_key(name)
        if key == "__mizzle_migrations":
            raise SchemaError("reserved SQLite migration table name")
        if key in names:
            raise SchemaError(f"duplicate SQLite table or index name {name!r}")
        names.add(key)

    statements: list[str] = []
    for table in snapshot["tables"].values():
        reserve(table["name"])
        statements.append(create_table(table))
        for index in table["indexes"].values():
            reserve(index["name"])
            statements.append(create_index(table["name"], index))
    return statements


def create_index(table: str, index: IndexSnap, *, strict: bool = False) -> str:
    if any(k in index for k in ("method", "opclasses", "options", "nulls_not_distinct")):
        raise SchemaError(f"unsupported SQLite index options on {index['name']}")
    unique = "UNIQUE " if index["unique"] else ""
    keys = index.get("expression")
    keys = expression(keys) if keys else ", ".join(quote(n) for n in index["columns"])
    tail = f" WHERE {expression(index['where'])}" if index["where"] else ""
    guard = "" if strict else "IF NOT EXISTS "
    return (
        f"CREATE {unique}INDEX {guard}main.{quote(index['name'])} ON {quote(table)} ({keys}){tail}"
    )
