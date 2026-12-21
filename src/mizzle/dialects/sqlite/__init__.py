"""SQLite query and schema dialect."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence

from mizzle.core.errors import QueryError, SchemaError
from mizzle.core.naming import Casing
from mizzle.core.schema.column import MISSING, ColumnBase
from mizzle.core.snapshot import Snapshot
from mizzle.core.sql.nodes import Node
from mizzle.dialects.base import Connection, ResetMode
from mizzle.dialects.sqlite.compiler import SQLiteCompiler
from mizzle.dialects.sqlite.driver import SQLiteDriver
from mizzle.dialects.sqlite.introspect import introspect
from mizzle.dialects.sqlite.migrations import SQLiteMigrations
from mizzle.dialects.sqlite.types import STORAGE, custom


class SQLiteDialect(SQLiteMigrations):
    name: str = "sqlite"
    default_schema: str = "main"

    def compiler(self, casing: Casing | None = None) -> SQLiteCompiler:
        return SQLiteCompiler(casing)

    async def connect(
        self,
        url: str,
        *,
        pool_size: int,
        statement_cache_size: int,
        pool_min_size: int = 1,
        max_idle: float = 300.0,
        query_timeout: float | None = None,
        reset_connections: ResetMode = "auto",
        on_connect: Callable[[Connection], Awaitable[None]] | None = None,
        server_settings: Mapping[str, str] | None = None,
        connect_timeout: float = 10.0,
        acquire_timeout: float | None = 30.0,
        readonly: bool = False,
    ) -> SQLiteDriver:
        del pool_size, pool_min_size, max_idle  # A single persistent connection per Database.
        if server_settings or reset_connections != "auto":
            raise QueryError("SQLite does not support server settings or PostgreSQL session resets")
        return await SQLiteDriver.connect(
            url,
            cache=statement_cache_size,
            query_timeout=query_timeout,
            acquire_timeout=acquire_timeout,
            connect_timeout=connect_timeout,
            on_connect=on_connect,
            readonly=readonly,
        )

    def column_type(self, column: ColumnBase) -> str:
        if isinstance(column, custom):
            return column.sql_type
        if column.enum is not None or column.item is not None or column.sql_type not in STORAGE:
            raise SchemaError(
                f"unsupported SQLite type for {column.qualified_name}: {column.sql_type}"
            )
        return STORAGE[column.sql_type]

    def column_default(self, column: ColumnBase, casing: Casing | None) -> str | None:
        value = column.default_value
        if value is MISSING:
            return None
        if isinstance(value, Node):
            return self.expression(value, casing)
        return self.compiler(casing).literal(column.encode(value))

    def expression(self, node: Node, casing: Casing | None) -> str:
        return SQLiteCompiler(casing, inline_literals=True, qualify_columns=False).compile(node).sql

    def view_definition(self, query: Node, casing: Casing | None) -> str:
        del query, casing
        raise SchemaError("SQLite schema creation does not support views yet")

    def truncate_name(self, name: str) -> str:
        return name

    def normalize_type(self, sql_type: str) -> str:
        return sql_type.upper()

    def same_type(self, a: str, b: str) -> bool:
        return self.normalize_type(a) == self.normalize_type(b)

    def normalize_default(self, text: str | None, column_type: str | None = None) -> str | None:
        del column_type
        return text

    async def normalize_snapshot(self, conn: Connection, snapshot: Snapshot) -> Snapshot:
        del conn
        return snapshot

    async def skipped_objects(self, conn: Connection, schemas: Sequence[str]) -> list[str]:
        del schemas
        return [
            f"{kind} {name}"
            for kind, name in await conn.fetch(
                "SELECT iif(type='table','virtual table',type),name FROM sqlite_schema "
                "WHERE type IN ('view','trigger') OR (type='table' AND rootpage=0)",
                [],
            )
        ]

    async def introspect(
        self,
        conn: Connection,
        schemas: Sequence[str],
        roles: Sequence[str] = (),
        *,
        references: Sequence[str] | None = None,
    ) -> Snapshot:
        del references
        if roles:
            raise SchemaError("SQLite does not support database roles")
        return await introspect(conn, schemas)
