"""Table creation from a validated Python schema."""

from __future__ import annotations

import re

from mizzle.core.compiler import close_comment
from mizzle.core.errors import SchemaError
from mizzle.core.snapshot import ColumnSnap, IndexSnap, Snapshot, TableSnap
from mizzle.dialects.mysql.compiler import DEFAULT_SCHEMA, MySQLCompiler
from mizzle.dialects.mysql.types import quoted

quote = MySQLCompiler().quote
# MySQL indexes these only by a prefix of a given length.
_NO_KEY = re.compile(r"(tiny|medium|long)?(text|blob)|json")


def names_sql(names: list[str]) -> str:
    return "(" + ", ".join(quote(n) for n in names) + ")"


def table_sql(schema: str, name: str) -> str:
    return quote(name) if schema == DEFAULT_SCHEMA else f"{quote(schema)}.{quote(name)}"


def column_sql(column: ColumnSnap) -> str:
    name = column["name"]
    if "identity" in column:
        raise SchemaError(f"{name}: MySQL has no identity columns, use serial()")
    kind, auto, _ = column["type"].partition(" auto_increment")
    text = f"{quote(name)} {kind}"
    if collation := column.get("collation"):
        text += f" COLLATE {quote(collation)}"
    if generated := column.get("generated"):
        mode = "STORED" if generated["stored"] else "VIRTUAL"
        text += f" GENERATED ALWAYS AS ({close_comment(generated['expression'])}) {mode}"
    # A timestamp without NULL is NOT NULL on a server with old settings.
    text += " NOT NULL" if column["not_null"] else " NULL"
    if column["default"] is not None:
        text += f" DEFAULT {column['default']}"
    if auto:
        text += " AUTO_INCREMENT"
    if (comment := column.get("comment")) is not None:
        text += f" COMMENT {quoted(comment)}"
    return text


def check_key(table: TableSnap, columns: list[str], what: str) -> None:
    for name in columns:
        if _NO_KEY.fullmatch(table["columns"][name]["type"]):
            raise SchemaError(
                f"MySQL cannot index all of {table['name']}.{name} ({what}), which is "
                f"{table['columns'][name]['type']}: use varchar(), or varbinary() for bytes"
            )


def index_sql(table: TableSnap, index: IndexSnap) -> str:
    if index["where"]:
        raise SchemaError(f"MySQL has no partial indexes (index {index['name']})")
    if any(k in index for k in ("method", "opclasses", "options", "nulls_not_distinct")):
        raise SchemaError(f"unsupported MySQL index options on {index['name']}")
    keys = index.get("expression")
    if keys is None:
        check_key(table, index["columns"], f"index {index['name']}")
        keys = names_sql(index["columns"])
    else:
        keys = f"({keys})"
    return f"{'UNIQUE ' if index['unique'] else ''}KEY {quote(index['name'])} {keys}"


def create_table(table: TableSnap, *, strict: bool = False) -> str:
    name = table["name"]
    if any(key in table for key in ("rls", "policies", "unlogged", "options")):
        raise SchemaError(f"unsupported MySQL table options on {name}")
    if len({c.lower() for c in table["columns"]}) < len(table["columns"]):
        raise SchemaError(f"two columns of {name} differ only in case")
    parts = [column_sql(c) for c in table["columns"].values()]
    if pk := table["primary_key"]:
        if pk.get("deferrable"):
            raise SchemaError(f"MySQL has no deferrable constraints ({pk['name']})")
        check_key(table, pk["columns"], "primary key")
        parts.append(f"PRIMARY KEY {names_sql(pk['columns'])}")
    for unique in table["uniques"].values():
        if unique.get("deferrable") or unique.get("nulls_not_distinct"):
            raise SchemaError(f"unsupported MySQL unique constraint {unique['name']}")
        check_key(table, unique["columns"], f"unique {unique['name']}")
        parts.append(f"UNIQUE KEY {quote(unique['name'])} {names_sql(unique['columns'])}")
    parts += [index_sql(table, index) for index in table["indexes"].values()]
    for check in table["checks"].values():
        if check.get("not_valid"):
            raise SchemaError(f"MySQL has no NOT VALID constraints ({check['name']})")
        expression = close_comment(check["expression"])
        parts.append(f"CONSTRAINT {quote(check['name'])} CHECK ({expression})")
    for fk in table["foreign_keys"].values():
        if fk.get("deferrable") or fk.get("not_valid"):
            raise SchemaError(f"unsupported MySQL foreign key {fk['name']}")
        clause = (
            f"CONSTRAINT {quote(fk['name'])} FOREIGN KEY {names_sql(fk['columns'])} REFERENCES "
            f"{table_sql(fk['ref_schema'], fk['ref_table'])} {names_sql(fk['ref_columns'])}"
        )
        for event, action in (("DELETE", fk["on_delete"]), ("UPDATE", fk["on_update"])):
            if action == "set default":
                raise SchemaError(f"MySQL has no ON {event} SET DEFAULT ({fk['name']})")
            if action:
                clause += f" ON {event} {action.upper()}"
        parts.append(clause)
    guard = "" if strict else "IF NOT EXISTS "
    text = f"CREATE TABLE {guard}{table_sql(table['schema'], name)} ({', '.join(parts)})"
    if (comment := table.get("comment")) is not None:
        text += f" COMMENT = {quoted(comment)}"
    return text


def in_order(snapshot: Snapshot) -> tuple[list[TableSnap], bool]:
    """The tables, each after those its foreign keys point to; and whether that is so for all
    of them, which it is not when two tables point to each other."""
    left = dict(snapshot["tables"])
    ordered: list[TableSnap] = []
    clean = True
    while left:
        names = {(t["schema"], t["name"]) for t in left.values()}

        def ready(table: TableSnap, names: set[tuple[str, str]] = names) -> bool:
            own = (table["schema"], table["name"])
            refs = {(fk["ref_schema"], fk["ref_table"]) for fk in table["foreign_keys"].values()}
            return not (refs - {own}) & names

        free = [key for key, table in left.items() if ready(table)]
        if not free:
            clean, free = False, [next(iter(left))]
        ordered += [left.pop(key) for key in free]
    return ordered, clean


def create_statements(snapshot: Snapshot) -> list[str]:
    if snapshot["enums"] or snapshot.get("roles") or snapshot.get("views"):
        raise SchemaError("MySQL schema creation supports only tables")
    tables, clean = in_order(snapshot)
    statements = [create_table(table) for table in tables]
    # Else a foreign key cannot name a table that is made after it.
    return statements if clean else ["SET SESSION foreign_key_checks = 0", *statements]
