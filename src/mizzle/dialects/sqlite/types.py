"""SQLite declared types shared by DDL, introspection and schema writers."""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

from mizzle.core.errors import SchemaError
from mizzle.core.schema.column import Column
from mizzle.core.snapshot import TableSnap

# SQLite folds only ASCII letters when resolving identifiers.
_CASE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def identifier_key(name: str) -> str:
    return name.translate(_CASE)


def rowid_column(table: TableSnap) -> str | None:
    """The declared column that aliases SQLite's rowid, if any."""
    pk = table["primary_key"]
    if (
        not pk
        or len(pk["columns"]) != 1
        or "without_rowid" in table.get("options", {})
        or table.get("sqlite_unsupported") == "PRIMARY KEY DESC"
    ):
        return None
    key = pk["columns"][0]
    if table["columns"][key]["type"] in ("INTEGER", "INTEGER AUTOINCREMENT"):
        return key
    return None


STORAGE = {
    "bigint": "INTEGER",
    "bigserial": "INTEGER AUTOINCREMENT",
    "integer": "INTEGER",
    "boolean": "BOOLEAN INTEGER",
    "date": "DATE TEXT",
    "timestamp": "TIMESTAMP TEXT",
    "timestamptz": "TIMESTAMPTZ TEXT",
    "json text": "JSON TEXT",
    "text": "TEXT",
    "real": "REAL",
    "blob": "BLOB",
}


def declared_type(value: str) -> str:
    value = value.lower()
    aliases = {"bool": "boolean", "int": "integer", "json": "json text", "float": "real"}
    if value == "untyped":
        return ""
    if value == "serial":
        return "INTEGER AUTOINCREMENT"
    if value.upper() in STORAGE.values():
        return value.upper()
    if (name := aliases.get(value, value)) not in STORAGE:
        raise SchemaError(f"unsupported SQLite type {value!r}")
    return STORAGE[name]


class custom(Column[object]):
    """A nonstandard SQLite declaration. Values use sqlite3's native Python types."""

    def __init__(self, declaration: str, name: str | None = None) -> None:
        # An empty declaration represents a column with no type at all.
        if (declaration and not declaration.strip()) or "\x00" in declaration:
            raise SchemaError("invalid SQLite type name")
        super().__init__(declaration.upper(), None, name)
        self.json_decoder: Callable[[object], object] | None = _custom_value


def _custom_value(raw: object) -> object:
    """Unpack the storage class and value sent by SQLiteCompiler for nested rows."""
    kind, value = cast(list[object], raw)
    if kind == "blob":
        return bytes.fromhex(str(value))
    if kind == "real":
        return float(str(value))
    return value


def builder_name(declared: str) -> str | None:
    # Preserve declarations from other tools. INT PRIMARY KEY, for example,
    # lacks the rowid behavior of INTEGER PRIMARY KEY.
    if declared == "":
        return "untyped"
    if declared == "INTEGER AUTOINCREMENT":
        return "serial"
    if declared in STORAGE.values():
        return declared.split()[0].lower()
    return None
