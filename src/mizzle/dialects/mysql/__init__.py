"""MySQL query and schema dialect."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import NoReturn

from mizzle.core.errors import SchemaError
from mizzle.core.naming import Casing
from mizzle.core.schema.column import MISSING, ColumnBase
from mizzle.core.snapshot import Snapshot
from mizzle.core.sql.nodes import Node
from mizzle.core.steps import Statement, Step
from mizzle.dialects.base import Connection, ResetMode
from mizzle.dialects.mysql.compiler import DEFAULT_SCHEMA, MAX_IDENTIFIER, MySQLCompiler
from mizzle.dialects.mysql.driver import MySQLDriver
from mizzle.dialects.mysql.types import storage_type

# Types of mizzle.pg that MySQL does not have, or reads back in another form.
_FOREIGN = frozenset(
    ("uuid", "jsonb", "bytea", "interval", "inet", "cidr", "macaddr", "money", "xml", "citext")
)


def _later() -> NoReturn:
    raise SchemaError("mizzle does not support MySQL migrations yet: use mysql.create_all()")


class MySQLDialect:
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
        if value is MISSING:
            return None
        if isinstance(value, Node):
            return f"({self.expression(value, casing)})"
        text = MySQLCompiler(casing, inline_literals=True).literal(column.encode(value))
        # MySQL takes a plain literal for most types, and for these only an expression. A plain
        # date has no DATE in front.
        text = re.sub("^(DATE|TIMESTAMP|TIME)(?=')", "", text)
        large = column.sql_type.endswith(("text", "blob")) or column.sql_type == "json"
        return f"({text})" if large else text

    def expression(self, node: Node, casing: Casing | None) -> str:
        return MySQLCompiler(casing, inline_literals=True, qualify_columns=False).compile(node).sql

    def view_definition(self, query: Node, casing: Casing | None) -> str:
        del query, casing
        raise SchemaError("MySQL schema creation does not support views yet")

    def truncate_name(self, name: str) -> str:
        return name[:MAX_IDENTIFIER]

    def normalize_type(self, sql_type: str) -> str:
        return sql_type.lower()

    def same_type(self, a: str, b: str) -> bool:
        return self.normalize_type(a) == self.normalize_type(b)

    def normalize_default(self, text: str | None, column_type: str | None = None) -> str | None:
        del column_type
        return text

    async def normalize_snapshot(self, conn: Connection, snapshot: Snapshot) -> Snapshot:
        del conn, snapshot
        _later()

    async def skipped_objects(self, conn: Connection, schemas: Sequence[str]) -> list[str]:
        del conn, schemas
        _later()

    async def introspect(
        self,
        conn: Connection,
        schemas: Sequence[str],
        roles: Sequence[str] = (),
        *,
        references: Sequence[str] | None = None,
    ) -> Snapshot:
        del conn, schemas, roles, references
        _later()

    def render(self, steps: Sequence[Step], *, qualify: bool = False) -> list[Statement]:
        del steps, qualify
        _later()

    async def acquire_migration_lock(self, conn: Connection, timeout: float) -> None:
        del conn, timeout
        _later()

    async def release_migration_lock(self, conn: Connection) -> None:
        del conn
        _later()

    async def ensure_migrations_table(self, conn: Connection, schema: str) -> None:
        del conn, schema
        _later()

    async def drop_migrations_table(self, conn: Connection, schema: str) -> None:
        del conn, schema
        _later()

    async def applied_migrations(self, conn: Connection, schema: str) -> dict[str, str]:
        del conn, schema
        _later()

    def record_migration(self, schema: str, name: str, hash: str) -> tuple[str, list[object]]:
        del schema, name, hash
        _later()

    def forget_migration(self, schema: str, name: str) -> tuple[str, list[object]]:
        del schema, name
        _later()
