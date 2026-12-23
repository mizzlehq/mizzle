"""Table creation from a validated Python schema."""

from __future__ import annotations

import re
from decimal import Decimal

from mizzle.core.compiler import close_comment
from mizzle.core.errors import SchemaError
from mizzle.core.snapshot import (
    CheckSnap,
    ColumnSnap,
    ForeignKeySnap,
    IndexSnap,
    Snapshot,
    TableSnap,
)
from mizzle.dialects.mysql.compiler import DEFAULT_SCHEMA, MySQLCompiler
from mizzle.dialects.mysql.text import one_form, skip, unquote
from mizzle.dialects.mysql.types import quoted

quote = MySQLCompiler().quote
# MySQL indexes these only by a prefix of a given length.
_NO_KEY = re.compile(r"(tiny|medium|long)?(text|blob)|json")


NOW = "CURRENT_TIMESTAMP"
_NOW = re.compile(r"(?:now|current_timestamp|localtime|localtimestamp)(\(\d?\))?", re.IGNORECASE)
_LITERAL = re.compile(r"[-+]?\d+(\.\d*)?(e[-+]?\d+)?|[-+]?\.\d+|true|false", re.IGNORECASE)


def precision(kind: str) -> str:
    """``(6)`` of ``datetime(6)``."""
    match = re.match(r"(?:datetime|timestamp|time)(\(\d\))", kind)
    return match[1] if match else ""


def default_text(text: str, kind: str) -> str:
    """A DEFAULT in one spelling, that of MySQL where it has one: a plain value in quotes, or
    an expression in parentheses."""
    base = kind.partition("(")[0].partition(" ")[0]
    text = one_form(text)
    if base in ("datetime", "timestamp") and (now := _NOW.fullmatch(text)):
        digits = "" if now[1] in (None, "()", "(0)") else now[1]
        return NOW + digits if digits == precision(kind) else f"({NOW}{digits})"
    if text.upper() == "NULL":
        return "(NULL)"
    text = re.sub("^(DATE|TIMESTAMP|TIME)(?=')", "", text)  # the word is not allowed here
    if match := re.fullmatch(r"0x([0-9a-f]+)|x'([0-9a-f]*)'", text, re.IGNORECASE):
        return f"(0x{match[1].lower()})" if match[1] else f"(X'{match[2].lower()}')"
    if text.startswith("'") and skip(text, 0) == len(text):
        value = unquote(text)
    elif _LITERAL.fullmatch(text):
        value = {"true": "1", "false": "0"}.get(text.lower(), text)
    else:  # b'101' is a plain value as well
        return text if re.fullmatch(r"b'[01]*'", text) else f"({text})"
    if "\0" in value:  # not in a literal, see quoted(): what MySQL prints for the bytes
        return f"(0x{value.encode().hex()})"
    if base.endswith(("text", "blob")) or base == "json":
        return f"({quoted(value)})"  # MySQL takes only an expression for these
    try:
        if base in ("tinyint", "smallint", "mediumint", "int", "bigint", "year"):
            value = str(int(value))
        elif base == "decimal":
            scale = re.search(r",(\d+)\)", kind)
            value = f"{round(Decimal(value), int(scale[1]) if scale else 0):f}"
        elif base in ("double", "float"):
            value = repr(float(value)).removesuffix(".0")
        elif base in ("datetime", "timestamp", "time"):
            digits = int(precision(kind).strip("()") or 0)
            whole, _, rest = value.partition(".")
            if base != "time" and len(whole) == 10:
                whole += " 00:00:00"
            value = whole + (f".{rest:0<{digits}}" if digits else "")
    except (ValueError, ArithmeticError):  # MySQL says what is wrong with it
        pass
    return quoted(value)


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
    if column.get("on_update"):
        text += f" ON UPDATE {NOW}{precision(kind)}"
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


def foreign_key_sql(table: TableSnap, fk: ForeignKeySnap) -> str:
    if fk.get("deferrable") or fk.get("not_valid"):
        raise SchemaError(f"unsupported MySQL foreign key {fk['name']}")
    if fk["ref_schema"] == DEFAULT_SCHEMA != table["schema"]:
        # MySQL would look for the table in the database of this one.
        raise SchemaError(
            f"foreign key {fk['name']}: a table in database {table['schema']} cannot point to "
            f"{fk['ref_table']} in the database of the URL, whose name a migration does not know"
        )
    if "set null" in (fk["on_delete"], fk["on_update"]):
        for name in fk["columns"]:
            if table["columns"][name]["not_null"]:
                raise SchemaError(
                    f"foreign key {fk['name']}: SET NULL needs a column that can be NULL, and "
                    f"{table['name']}.{name} cannot"
                )
    clause = (
        f"CONSTRAINT {quote(fk['name'])} FOREIGN KEY {names_sql(fk['columns'])} REFERENCES "
        f"{table_sql(fk['ref_schema'], fk['ref_table'])} {names_sql(fk['ref_columns'])}"
    )
    for event, action in (("DELETE", fk["on_delete"]), ("UPDATE", fk["on_update"])):
        if action == "set default":
            raise SchemaError(f"MySQL has no ON {event} SET DEFAULT ({fk['name']})")
        if action:
            clause += f" ON {event} {action.upper()}"
    return clause


def check_sql(check: CheckSnap) -> str:
    if check.get("not_valid"):
        raise SchemaError(f"MySQL has no NOT VALID constraints ({check['name']})")
    return f"CONSTRAINT {quote(check['name'])} CHECK ({close_comment(check['expression'])})"


def primary_key_sql(table: TableSnap) -> str:
    pk = table["primary_key"]
    assert pk is not None
    if pk.get("deferrable"):
        raise SchemaError(f"MySQL has no deferrable constraints ({pk['name']})")
    check_key(table, pk["columns"], "primary key")
    return f"PRIMARY KEY {names_sql(pk['columns'])}"


def _leads(table: TableSnap, columns: list[str]) -> bool:
    """Whether a key of the table starts with ``columns``: a foreign key can use it."""
    keys = [u["columns"] for u in table["uniques"].values()]
    keys += [i["columns"] for i in table["indexes"].values()]
    keys += [pk["columns"]] if (pk := table["primary_key"]) else []
    return any(k[: len(columns)] == columns for k in keys)


def keys(table: TableSnap) -> dict[str, str]:
    """``name: SQL`` of the keys other than the primary one. A UNIQUE constraint and a unique
    index are the same. MySQL needs an index for a foreign key: without another one there is
    one of its name, which the snapshot does not list."""
    out: dict[str, str] = {}
    for unique in table["uniques"].values():
        if unique.get("deferrable") or unique.get("nulls_not_distinct"):
            raise SchemaError(f"unsupported MySQL unique constraint {unique['name']}")
        check_key(table, unique["columns"], f"unique {unique['name']}")
        out[unique["name"]] = f"UNIQUE KEY {quote(unique['name'])} {names_sql(unique['columns'])}"
    out |= {name: index_sql(table, index) for name, index in table["indexes"].items()}
    seen: list[list[str]] = []
    for name, fk in table["foreign_keys"].items():
        if not _leads(table, fk["columns"]) and fk["columns"] not in seen and name not in out:
            out[name] = f"KEY {quote(name)} {names_sql(fk['columns'])}"
            seen.append(fk["columns"])
    return out


def collate(table: TableSnap) -> str | None:
    """The default collation of a table: ``storage={"collate": "utf8mb4_bin"}``."""
    options = table.get("options", {})
    value = options.get("collate")
    if set(options) - {"collate"} or (value is not None and not re.fullmatch(r"\w+", value)):
        raise SchemaError(f"{table['name']}: MySQL storage takes a collate only")
    return value


def create_table(table: TableSnap, *, strict: bool = False) -> str:
    """``strict``: the table must be new, and its foreign keys are added later."""
    name = table["name"]
    if any(key in table for key in ("rls", "policies", "unlogged")):
        raise SchemaError(f"unsupported MySQL table options on {name}")
    if len({c.lower() for c in table["columns"]}) < len(table["columns"]):
        raise SchemaError(f"two columns of {name} differ only in case")
    parts = [column_sql(c) for c in table["columns"].values()]
    if table["primary_key"]:
        parts.append(primary_key_sql(table))
    parts += keys(table).values()
    parts += [check_sql(check) for check in table["checks"].values()]
    if not strict:
        parts += [foreign_key_sql(table, fk) for fk in table["foreign_keys"].values()]
    guard = "" if strict else "IF NOT EXISTS "
    text = f"CREATE TABLE {guard}{table_sql(table['schema'], name)} ({', '.join(parts)})"
    if collation := collate(table):
        text += f" COLLATE = {collation}"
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
