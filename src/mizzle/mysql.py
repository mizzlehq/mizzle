"""MySQL column types and schema creation: ``from mizzle.mysql import serial, varchar, json``."""

from __future__ import annotations

from mizzle.core.errors import SchemaError
from mizzle.db import Database
from mizzle.dialects.mysql import MySQLDialect
from mizzle.dialects.mysql.ddl import create_statements
from mizzle.dialects.mysql.types import (
    bigint,
    bigserial,
    binary,
    blob,
    boolean,
    char,
    custom,
    date,
    double_precision,
    integer,
    json,
    longblob,
    longtext,
    mediumtext,
    mysql_enum,
    numeric,
    serial,
    smallint,
    text,
    time,
    timestamp,
    uuid,
    varbinary,
    varchar,
)
from mizzle.kit.snapshot import build_snapshot

__all__ = [
    "MySQLDialect",
    "bigint",
    "bigserial",
    "binary",
    "blob",
    "boolean",
    "char",
    "create_all",
    "custom",
    "date",
    "double_precision",
    "integer",
    "json",
    "longblob",
    "longtext",
    "mediumtext",
    "mysql_enum",
    "numeric",
    "serial",
    "smallint",
    "text",
    "time",
    "timestamp",
    "uuid",
    "varbinary",
    "varchar",
]


async def create_all(db: Database) -> None:
    """Create the missing tables of ``db.tables``, with their indexes and foreign keys.

    Existing tables are left alone. MySQL saves each statement at once, so an error leaves
    the tables that were made before it."""
    if not isinstance(db.dialect, MySQLDialect):
        raise SchemaError("mysql.create_all requires a MySQL database")
    snapshot = build_snapshot(db.tables, db.dialect, db.casing)
    async with db.driver.acquire() as conn:
        for statement in create_statements(snapshot):
            await conn.execute(statement, [])
