"""SQLite column types and schema creation for local async databases."""

from __future__ import annotations

import json as _json
import math
from datetime import UTC, datetime
from datetime import date as _date
from typing import cast, override

from mizzle.core.errors import QueryError, SchemaError
from mizzle.core.schema.column import Column
from mizzle.core.schema.types import text
from mizzle.core.sql.nodes import Raw
from mizzle.db import Database
from mizzle.dialects.sqlite import SQLiteDialect
from mizzle.dialects.sqlite.compiler import encode_json
from mizzle.dialects.sqlite.ddl import create_statements
from mizzle.dialects.sqlite.types import custom
from mizzle.kit.snapshot import build_snapshot

__all__ = [
    "SQLiteDialect",
    "blob",
    "boolean",
    "create_all",
    "custom",
    "date",
    "integer",
    "json",
    "real",
    "serial",
    "text",
    "timestamp",
]


class _Integer(Column[int | None]):
    @property
    @override
    def has_default(self) -> bool:
        # A single INTEGER PRIMARY KEY is SQLite's rowid alias.
        storage = self.table.__table__.storage if self.table is not None else None
        rowid = not storage or storage.get("without_rowid") != "true"
        return (self.is_primary_key and rowid) or super().has_default


def integer(name: str | None = None) -> Column[int | None]:
    """Signed 64-bit integer. A primary key may be omitted on insert."""
    return _Integer("bigint", (int,), name)


def serial(name: str | None = None) -> Column[int | None]:
    """Use with primary_key() to request SQLite AUTOINCREMENT and prevent ID reuse."""
    return _Integer("bigserial", (int,), name)


def boolean(name: str | None = None) -> Column[bool | None]:
    return Column("boolean", (bool,), name, decoder=bool)


def real(name: str | None = None) -> Column[float | None]:
    def finite(value: object) -> float:
        number = float(cast(float | int | str, value))
        if not math.isfinite(number):
            raise QueryError("SQLite real() requires a finite number")
        return number

    column = Column[float | None]("real", (float, int), name, encoder=finite, decoder=finite)
    column.json_decoder = lambda v: v
    return column


def blob(name: str | None = None) -> Column[bytes | None]:
    return Column("blob", (bytes,), name)


def date(name: str | None = None) -> Column[_date | None]:
    """A calendar date stored as ISO 8601 text."""

    def encode(value: object) -> str:
        if not isinstance(value, _date) or isinstance(value, datetime):
            raise QueryError("SQLite date() requires a calendar date")
        return value.isoformat()

    column = Column[_date | None](
        "date",
        (_date,),
        name,
        encoder=encode,
        decoder=lambda v: _date.fromisoformat(str(v)),
    )
    column.json_decoder = lambda v: v
    return column


def timestamp(name: str | None = None, *, tz: bool = False) -> Column[datetime | None]:
    """A datetime stored as text. With tz=True, store and return aware values in UTC."""

    def encode(value: object) -> str:
        if not isinstance(value, datetime) or (value.utcoffset() is not None) != tz:
            kind = "an aware" if tz else "a naive"
            raise QueryError(f"SQLite timestamp(tz={tz}) requires {kind} datetime")
        if tz:
            value = value.astimezone(UTC).replace(tzinfo=None)
        return value.isoformat(" ")

    def decode(value: object) -> datetime:
        stamp = datetime.fromisoformat(str(value))
        if not tz:
            return stamp
        return stamp.astimezone(UTC) if stamp.tzinfo else stamp.replace(tzinfo=UTC)

    column = Column[datetime | None](
        "timestamptz" if tz else "timestamp", (datetime,), name, encoder=encode, decoder=decode
    )
    column.json_decoder = lambda v: v
    return column


class json[T](Column[T | None]):
    """A JSON document stored as TEXT. T describes the decoded value."""

    def __init__(self, name: str | None = None) -> None:
        super().__init__(
            "json text",
            None,
            name,
            encoder=encode_json,
            decoder=lambda v: cast(object, _json.loads(str(v))),
        )


async def create_all(db: Database) -> None:
    """Create missing tables and indexes from db.tables in one transaction.

    Existing definitions are left alone. This does not migrate or reconcile them.
    """
    if not isinstance(db.dialect, SQLiteDialect):
        raise SchemaError("sqlite.create_all requires a SQLite database")
    snapshot = build_snapshot(db.tables, db.dialect, db.casing)
    statements = create_statements(snapshot)
    async with db.transaction() as tx:
        for statement in statements:
            await tx.execute(Raw((statement,)))
