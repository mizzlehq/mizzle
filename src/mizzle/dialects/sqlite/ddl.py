"""Initial table and index creation from a validated Python schema."""

from __future__ import annotations

from mizzle.core.errors import SchemaError
from mizzle.core.snapshot import ColumnSnap, Snapshot, TableSnap
from mizzle.dialects.sqlite.compiler import SQLiteCompiler

_quote = SQLiteCompiler().quote


def _names(names: list[str]) -> str:
    return "(" + ", ".join(_quote(n) for n in names) + ")"


def _column(c: ColumnSnap) -> str:
    if "identity" in c or "comment" in c:
        raise SchemaError("SQLite does not support identity clauses or column comments")
    text = f"{_quote(c['name'])} {c['type']}"
    if c["not_null"]:
        text += " NOT NULL"
    if c["default"] is not None:
        text += f" DEFAULT ({c['default']})"
    if collation := c.get("collation"):
        text += f" COLLATE {_quote(collation)}"
    if generated := c.get("generated"):
        mode = "STORED" if generated["stored"] else "VIRTUAL"
        text += f" GENERATED ALWAYS AS ({generated['expression']}) {mode}"
    return text


def _table(table: TableSnap) -> str:
    if any(key in table for key in ("comment", "rls", "policies", "options", "unlogged")):
        raise SchemaError(f"unsupported SQLite table options on {table['name']}")
    parts = [_column(c) for c in table["columns"].values()]
    if pk := table["primary_key"]:
        if pk.get("deferrable"):
            raise SchemaError("SQLite cannot defer primary keys")
        parts.append(f"CONSTRAINT {_quote(pk['name'])} PRIMARY KEY {_names(pk['columns'])}")
    for unique in table["uniques"].values():
        if unique.get("deferrable") or unique.get("nulls_not_distinct"):
            raise SchemaError("unsupported SQLite unique constraint")
        parts.append(f"CONSTRAINT {_quote(unique['name'])} UNIQUE {_names(unique['columns'])}")
    for check in table["checks"].values():
        if check.get("not_valid"):
            raise SchemaError("SQLite cannot defer check validation")
        parts.append(f"CONSTRAINT {_quote(check['name'])} CHECK ({check['expression']})")
    for fk in table["foreign_keys"].values():
        if fk["ref_schema"] != "main" or fk.get("not_valid"):
            raise SchemaError("unsupported SQLite foreign key")
        clause = (
            f"CONSTRAINT {_quote(fk['name'])} FOREIGN KEY {_names(fk['columns'])} "
            f"REFERENCES {_quote(fk['ref_table'])} {_names(fk['ref_columns'])}"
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
    return f"CREATE TABLE IF NOT EXISTS {_quote(table['name'])} ({', '.join(parts)})"


def create_statements(snapshot: Snapshot) -> list[str]:
    if snapshot["schemas"] or snapshot["enums"] or snapshot.get("roles"):
        raise SchemaError("SQLite schema creation supports only the main database")
    # Tables and indexes share a case-insensitive namespace. IF NOT EXISTS
    # would silently skip the second definition, even for a unique index.
    names: set[str] = set()

    def reserve(name: str) -> None:
        key = name.lower()
        if key in names:
            raise SchemaError(f"duplicate SQLite table or index name {name!r}")
        names.add(key)

    statements: list[str] = []
    for table in snapshot["tables"].values():
        reserve(table["name"])
        statements.append(_table(table))
        for index in table["indexes"].values():
            reserve(index["name"])
            if any(k in index for k in ("method", "opclasses", "options", "nulls_not_distinct")):
                raise SchemaError(f"unsupported SQLite index options on {index['name']}")
            unique = "UNIQUE " if index["unique"] else ""
            keys = index.get("expression") or ", ".join(_quote(n) for n in index["columns"])
            tail = f" WHERE {index['where']}" if index["where"] else ""
            statements.append(
                f"CREATE {unique}INDEX IF NOT EXISTS {_quote(index['name'])} "
                f"ON {_quote(table['name'])} ({keys}){tail}"
            )
    return statements
