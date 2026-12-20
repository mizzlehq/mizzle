"""SQLite declared types shared by DDL, introspection and schema writers."""

from __future__ import annotations

from mizzle.core.errors import SchemaError
from mizzle.core.schema.column import Column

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
        if not declaration.strip() or "\x00" in declaration:
            raise SchemaError("invalid SQLite type name")
        super().__init__(declaration.upper(), None, name)


def builder_name(declared: str) -> str | None:
    # Preserve declarations from other tools. INT PRIMARY KEY, for example,
    # lacks the rowid behavior of INTEGER PRIMARY KEY.
    if declared == "INTEGER AUTOINCREMENT":
        return "serial"
    if declared in STORAGE.values():
        return declared.split()[0].lower()
    return None
