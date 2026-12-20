"""SQLite query and schema dialect."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping

from mizzle.core.errors import QueryError, SchemaError
from mizzle.core.naming import Casing
from mizzle.core.schema.column import MISSING, ColumnBase
from mizzle.core.sql.nodes import Node
from mizzle.dialects.base import Connection, ResetMode
from mizzle.dialects.sqlite.compiler import SQLiteCompiler
from mizzle.dialects.sqlite.driver import SQLiteDriver

_STORAGE = {
    "bigint": "INTEGER",
    "integer": "INTEGER",
    "boolean": "INTEGER",
    "text": "TEXT",
    "real": "REAL",
    "blob": "BLOB",
}


class SQLiteDialect:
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
        )

    def column_type(self, column: ColumnBase) -> str:
        if column.enum is not None or column.item is not None or column.sql_type not in _STORAGE:
            raise SchemaError(
                f"unsupported SQLite type for {column.qualified_name}: {column.sql_type}"
            )
        return _STORAGE[column.sql_type]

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
