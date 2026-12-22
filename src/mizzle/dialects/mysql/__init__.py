"""MySQL query and schema dialect."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence

from mizzle.core.errors import SchemaError
from mizzle.core.naming import Casing
from mizzle.core.schema.column import MISSING, ColumnBase
from mizzle.core.snapshot import Snapshot
from mizzle.core.sql.nodes import Node
from mizzle.dialects.base import Connection, ResetMode
from mizzle.dialects.mysql.compiler import DEFAULT_SCHEMA, MAX_IDENTIFIER, MySQLCompiler
from mizzle.dialects.mysql.ddl import default_text
from mizzle.dialects.mysql.driver import MySQLDriver
from mizzle.dialects.mysql.introspect import introspect, normalize_snapshot, skipped_objects
from mizzle.dialects.mysql.migrations import MySQLMigrations
from mizzle.dialects.mysql.types import Stored, storage_type

# Types of mizzle.pg that MySQL does not have, or reads back in another form.
_FOREIGN = frozenset(
    ("uuid", "jsonb", "bytea", "interval", "inet", "cidr", "macaddr", "money", "xml", "citext")
)


class MySQLDialect(MySQLMigrations):
    name: str = "mysql"
    default_schema: str = DEFAULT_SCHEMA

    def compiler(self, casing: Casing | None = None) -> MySQLCompiler:
        return MySQLCompiler(casing)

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
    ) -> MySQLDriver:
        return await MySQLDriver.connect(
            url,
            pool_size=pool_size,
            statement_cache_size=statement_cache_size,
            pool_min_size=pool_min_size,
            max_idle=max_idle,
            query_timeout=query_timeout,
            reset_connections=reset_connections,
            on_connect=on_connect,
            server_settings=server_settings,
            connect_timeout=connect_timeout,
            acquire_timeout=acquire_timeout,
        )

    def column_type(self, column: ColumnBase) -> str:
        if isinstance(column, Stored):
            return column.storage
        base = column.sql_type.partition("(")[0].lower()
        undecoded = base in ("boolean", "json", "timestamptz") and column.decoder is None
        if column.enum is not None or column.item is not None or undecoded or base in _FOREIGN:
            raise SchemaError(
                f"{column.qualified_name}: MySQL has no {column.sql_type} type; "
                "use the columns of mizzle.mysql"
            )
        return storage_type(column.sql_type)

    def column_default(self, column: ColumnBase, casing: Casing | None) -> str | None:
        value = column.default_value
        if value is MISSING or value is None:
            return None
        if isinstance(value, Node):
            text = self.expression(value, casing)
        else:
            text = MySQLCompiler(casing, inline_literals=True).literal(column.encode(value))
        return default_text(text, self.column_type(column))

    def expression(self, node: Node, casing: Casing | None) -> str:
        return MySQLCompiler(casing, inline_literals=True, qualify_columns=False).compile(node).sql

    def view_definition(self, query: Node, casing: Casing | None) -> str:
        del query, casing
        raise SchemaError("MySQL schema creation does not support views yet")

    def truncate_name(self, name: str) -> str:
        return name[:MAX_IDENTIFIER]

    def normalize_type(self, sql_type: str) -> str:
        kind, paren, size = sql_type.partition("(")
        return kind.lower() + paren + size

    def same_type(self, a: str, b: str) -> bool:
        return self.normalize_type(a) == self.normalize_type(b)

    def normalize_default(self, text: str | None, column_type: str | None = None) -> str | None:
        del column_type
        return text

    async def normalize_snapshot(self, conn: Connection, snapshot: Snapshot) -> Snapshot:
        return await normalize_snapshot(conn, snapshot)

    async def skipped_objects(self, conn: Connection, schemas: Sequence[str]) -> list[str]:
        return await skipped_objects(conn, schemas)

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
            raise SchemaError("mizzle does not manage MySQL roles")
        return await introspect(conn, schemas)
