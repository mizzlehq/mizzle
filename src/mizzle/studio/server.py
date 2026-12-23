"""Studio backend: a local JSON API over the live database plus the built React UI.

Security model (Studio can read and change data):
- binds to 127.0.0.1 by default, and rejects other Host headers (DNS rebinding);
- every /api request needs ``Authorization: Bearer <token>``; the random token is only
  in the URL fragment that ``mizzle studio`` prints, which browsers never send to servers;
- for remote use, bind another host with ``--host`` and pass ``--auth USER:PASSWORD``
  (HTTP Basic) and/or ``--token`` / ``MIZZLE_STUDIO_TOKEN``; mizzle refuses to listen on a
  non-loopback host with no credentials. A non-loopback bind drops the Host check (clients
  reach it by an address it cannot know), which Basic auth covers;
- no CORS headers, so other websites cannot call the API from a browser;
- ``--read-only`` blocks every write, and raw SQL runs in a read-only transaction; it
  refuses to start as a role with server-side abilities (superuser and friends), which a
  READ ONLY transaction does not stop;
- table and column names are checked against the introspected schema and quoted;
  values are always bind parameters.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import csv
import datetime
import enum
import hashlib
import hmac
import io
import json
import logging
import math
import os
import re
import secrets
import time
import webbrowser
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Collection,
    Generator,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import aclosing, asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import ClassVar, Protocol, cast, final, override
from urllib.parse import unquote

from starlette.applications import Starlette
from starlette.convertors import PathConvertor, register_url_convertor
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import BaseRoute, Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

from mizzle.core.errors import DatabaseError, MigrationError, MizzleError
from mizzle.core.query.base import Row
from mizzle.core.snapshot import ColumnSnap, EnumSnap, TableSnap, key
from mizzle.dialects.base import Connection, Dialect, Driver
from mizzle.dialects.mysql.ddl import quote as mysql_quote
from mizzle.dialects.mysql.ddl import table_sql as mysql_table
from mizzle.dialects.mysql.driver import MySQLConnection
from mizzle.dialects.mysql.introspect import introspect as read_mysql
from mizzle.dialects.postgres.ddl import SERIAL_TYPES, enum_type, literal, quote
from mizzle.kit.config import Config
from mizzle.kit.migrate import apply_statements, migration_lock
from mizzle.kit.sqltext import expression_tokens, first_token, split_statements
from mizzle.studio import mysql
from mizzle.studio.ddl import build_steps, statement_rows

STATIC_DIR = Path(__file__).parent / "static"
MAX_SQL_ROWS = 1000
MAX_PAGE = 500
MAX_HISTORY = 100
# A filter's btree strategy (1-5, as an index into the column's operators); ne is NOT eq.
_OPERATORS = {"eq": "=", "ne": "<>", "lt": "<", "lte": "<=", "gt": ">", "gte": ">="}
_COMPARE = {"lt": 0, "lte": 1, "eq": 2, "ne": 2, "gte": 3, "gt": 4}
# A column's btree operators, OPERATOR(schema.op) for strategies 1-5, and the type both sides
# are cast to (None when they are all pg_catalog's), from ``_BASE_TYPES`` (S9-1).
type Ops = tuple[list[str], str | None]

# Failed-login throttle (SS4, B7, B34): a client address with this many wrong credentials
# within the window gets 429 for every API request, a correct one included, until the oldest
# failure ages out. That caps guessing at LOGIN_MAX_FAILURES per window per address. It is per
# client, so an attacker only blocks themselves, never the real user. At most
# LOGIN_MAX_CLIENTS addresses are tracked (oldest dropped first), so a spray from many
# addresses cannot grow the table without limit.
LOGIN_MAX_FAILURES = 10
LOGIN_WINDOW_SECONDS = 60.0
LOGIN_MAX_CLIENTS = 1024

# Read-only mode's control is the role check in ``privileged_roles``: a role with no
# server-side abilities, in a READ ONLY transaction. The lists below are defence in depth on
# top of that. A text blocklist cannot be complete (``U&"..."`` names, dynamic SQL), so it
# is never the reason read-only holds.
#
# Statements that change the transaction, the session or the process rather than the data.
# A batch must not be able to leave the READ ONLY transaction it runs in (``commit; insert
# ...`` was a working write). Matched on the first token after comments, as one word:
# ``START``/``PREPARE`` alone, since a comment may sit between ``START`` and ``TRANSACTION``
# (``start/**/transaction read write`` made the open transaction writable, B65, B66).
# CLUSTER, REINDEX and ANALYZE are allowed in a READ ONLY transaction but rewrite tables or
# take exclusive locks (B70).
_READ_ONLY_DENIED = re.compile(
    r"(?:BEGIN|START|COMMIT|END|ROLLBACK|ABORT|SAVEPOINT|RELEASE"
    r"|SET|RESET|DISCARD|LOCK|PREPARE|EXECUTE|NOTIFY|LISTEN|UNLISTEN"
    r"|COPY|DO|CHECKPOINT|LOAD|CLUSTER|REINDEX|ANALYZE|ANALYSE|VACUUM|REFRESH)\b",
    re.IGNORECASE,
)
# Server-side functions that read or change things outside the transaction, which READ ONLY
# does not stop, plus the ways found to spell or call them indirectly.
_READ_ONLY_DENIED_CALLS = re.compile(
    r"\b(?:pg_read_file|pg_read_binary_file|pg_ls_\w+|pg_stat_file|pg_terminate_backend"
    r"|pg_cancel_backend|pg_reload_conf|pg_rotate_logfile|pg_switch_wal|pg_promote"
    r"|pg_notify|pg_\w*replication_slot\w*|pg_logical_\w+|pg_log_backend_memory_contexts"
    # Before PostgreSQL 16 a READ ONLY transaction does not stop large-object writes.
    r"|lo_(?:import|export|creat|create|from_bytea|put|truncate|truncate64|unlink)|lowrite"
    r"|dblink|dblink_exec|pg_file_write|pg_file_rename|pg_file_unlink"
    r"|query_to_xml\w*"
    # PostgreSQL 18 statistics and index maintenance write persistently (F41).
    r"|pg_restore_relation_stats|pg_restore_attribute_stats|pg_clear_relation_stats"
    r"|pg_clear_attribute_stats|brin_summarize_new_values|brin_summarize_range"
    r"|brin_desummarize_range|gin_clean_pending_list"
    # These run a query given as text, so any blocked call hides inside the string (C2).
    r"|ts_stat|ts_rewrite|cursor_to_xml\w*)\b"
    r"|\bU&\"",
    re.IGNORECASE,
)
# S8-1: every function, catalog, type and operator Studio's own SQL uses is named in
# pg_catalog.
# Unqualified, a planted public.to_jsonb(public.t) (an exact type match) or a public ``=``
# won over the built-in wherever the role's path searched public first, and ran as the
# Studio user. A column's own type stays as it is; its comparisons use its btree opclass's
# operators, schema-qualified (S9-1, ``_compare``).
_EQ = "OPERATOR(pg_catalog.=)"
# A role that is, or can become, one of these can act on the server from inside a READ ONLY
# transaction, so read-only Studio refuses to run as it (B18).
_PRIVILEGED_ROLES = (
    "pg_read_server_files",
    "pg_write_server_files",
    "pg_execute_server_program",
    "pg_signal_backend",
    "pg_maintain",  # PostgreSQL 17+: CLUSTER/REINDEX on any table
)
# ``session_user`` as well as ``current_user``: a login role with ``ALTER ROLE ... SET role``
# starts as the plain role but can ``set_config('role', 'none', false)`` back to itself
# (B69). Every role the login role can SET ROLE to is in its MEMBER chain.
_PRIVILEGED_SQL = (
    "SELECT rolname, rolsuper, rolreplication FROM pg_catalog.pg_roles "
    "WHERE (pg_catalog.pg_has_role(session_user, oid, 'MEMBER') "
    "OR pg_catalog.pg_has_role(current_user, oid, 'MEMBER')) AND (rolsuper OR rolreplication "
    f"OR rolname {_EQ} ANY (ARRAY[{', '.join(repr(r) for r in _PRIVILEGED_ROLES)}]"
    "::pg_catalog.name[])) "
    "ORDER BY rolname"
)

# Server-side functions PostgreSQL does not grant to PUBLIC. A direct GRANT EXECUTE on one
# gives the abilities of the server roles above without their membership (C2).
_SERVER_FUNCTIONS = (
    "pg_read_file",
    "pg_read_binary_file",
    "pg_stat_file",
    "pg_ls_dir",
    "pg_ls_logdir",
    "pg_ls_waldir",
    "pg_ls_tmpdir",
    "pg_ls_archive_statusdir",
    "pg_reload_conf",
    "pg_rotate_logfile",
    "pg_promote",
    "pg_switch_wal",
    "lo_import",
    "lo_export",
)
_SERVER_FUNCTIONS_SQL = (
    "SELECT DISTINCT p.proname::pg_catalog.text FROM pg_catalog.pg_proc p "
    f"JOIN pg_catalog.pg_namespace n ON n.oid {_EQ} p.pronamespace "
    f"WHERE n.nspname {_EQ} 'pg_catalog' AND p.proname {_EQ} ANY "
    f"(ARRAY[{', '.join(repr(f) for f in _SERVER_FUNCTIONS)}]::pg_catalog.name[]) "
    "AND (pg_catalog.has_function_privilege(session_user, p.oid, 'EXECUTE') "
    "OR pg_catalog.has_function_privilege(current_user, p.oid, 'EXECUTE')) ORDER BY 1"
)

log = logging.getLogger("mizzle")

_NOT_BUILT = """<!doctype html><meta charset="utf-8"><title>mizzle studio</title>
<p>The Studio UI is not built.
Run <code>pnpm install && pnpm build</code> in <code>studio-ui/</code>.
Release packages include it already.</p>"""

type JSON = bool | int | float | str | list[JSON] | dict[str, JSON] | None

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; font-src 'self' data:; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
}


class StudioError(Exception):
    status: int

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Studio:
    dialect: Dialect
    url: str
    schemas: list[str]
    read_only: bool
    driver: Driver | None = None
    # (schema, name) -> table. Not the snapshot's "schema.name" key: public."x.y" and
    # "public.x".y share it, and one table's rows were read and deleted for the other (S6-1).
    tables: dict[tuple[str, str], TableSnap] | None = None
    enums: dict[str, EnumSnap] = field(default_factory=dict)
    # (schema, table) -> column -> the type it behaves as (domains resolved by the server)
    bases: dict[tuple[str, str], dict[str, str]] = field(default_factory=dict)
    # (schema, table) -> its composite columns (and arrays of them): read-only in the grid
    composites: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    # (schema, table) -> its columns of a type no built-in one (an extension's hstore, ...):
    # the grid reads and writes them as their text (S7-4)
    texts: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    # (schema, table) -> column -> its comparison operators (none: no btree opclass)
    ops: dict[tuple[str, str], dict[str, Ops]] = field(default_factory=dict)
    history: list[dict[str, object]] = field(default_factory=list)
    saved: dict[str, str] = field(default_factory=dict)
    # Changes of the state that are not in its file, because a write failed.
    unsaved: list[Callable[[], object]] = field(default_factory=list)
    # Columns with a nondeterministic collation.
    loose: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    state_path: Path | None = None
    encoding: str = "UTF-8"  # of a SQLite database's text

    @property
    def sqlite(self) -> bool:
        return self.dialect.name == "sqlite"

    @property
    def mysql(self) -> bool:
        return self.dialect.name == "mysql"

    def name(self, name: str) -> str:
        return mysql_quote(name) if self.mysql else quote(name)

    def relation(self, table: TableSnap) -> str:
        """Always schema-qualified: ddl.qualified leaves public names bare, and a bare name
        resolves through search_path, so a "$user" schema's same-named table was used (S5-1)."""
        if self.mysql:
            return mysql_table(table["schema"], table["name"])
        return f"{quote(table['schema'])}.{quote(table['name'])}"

    def grid_projection(self, table: TableSnap, base: Mapping[str, str]) -> str:
        if self.mysql:
            return ", ".join(mysql.cell(f"t.{self.name(c)}", b) for c, b in base.items())
        if self.sqlite:
            return ", ".join(_sqlite_cell(quote(c)) for c in table["columns"])
        return _row_sql(base, self.text_columns(table))

    def grid_row(self, table: TableSnap, base: Mapping[str, str], row: Row) -> JSON:
        if self.mysql:
            pairs = zip(base.items(), row, strict=True)
            return {name: jsonable(mysql.shown(v, b)) for (name, b), v in pairs}
        if self.sqlite:
            cells = self.sqlite_cells(row)
            return {name: jsonable(v) for name, v in zip(table["columns"], cells, strict=True)}
        return _row_json(cast(str, row[0]))

    def sqlite_cells(self, row: Row) -> list[object]:
        """The values of cells read through ``_sqlite_cell``."""
        cells: list[object] = []
        for v in row:
            if isinstance(v, bytes):
                try:
                    cells.append(v.decode(self.encoding))
                except UnicodeDecodeError:
                    cells.append(_BadText(v))
            else:
                cells.append(bytes.fromhex(v) if isinstance(v, str) else v)
        return cells

    def pool(self) -> Driver:
        if self.driver is None:
            raise StudioError("not connected", 503)
        return self.driver

    async def load_snapshot(self, refresh: bool = False) -> dict[tuple[str, str], TableSnap]:
        if self.tables is None or refresh:
            async with self.pool().acquire() as conn, conn.transaction(readonly=True):
                # One schema at a time: within one, the "schema.name" key cannot collide.
                # Foreign keys into the other shown schemas are still read (F10).
                unreadable: list[str] = []
                snapshots = [
                    await read_mysql(conn, [s], unreadable)
                    if self.mysql
                    else await self.dialect.introspect(conn, [s], references=self.schemas)
                    for s in self.schemas
                ]
                if unreadable:
                    log.warning("mizzle: Studio does not show %s", "; ".join(unreadable))
                if self.mysql:
                    rows = [
                        {**row, "schema": s}
                        for s in self.schemas
                        for row in await conn.fetch_dicts(mysql.COLUMN_TYPES, [s, s])
                    ]
                elif self.sqlite:
                    rows = []
                else:
                    rows = await conn.fetch_dicts(_BASE_TYPES, [self.schemas])
                if self.sqlite:
                    self.encoding = str((await conn.fetch("PRAGMA encoding", []))[0][0])
            self.tables = {
                (t["schema"], t["name"]): t for s in snapshots for t in s["tables"].values()
            }
            self.enums = {k: e for s in snapshots for k, e in s["enums"].items()}
            self.bases, self.composites, self.texts, self.ops, self.loose = {}, {}, {}, {}, {}
            for row in rows:
                k, column = (str(row["schema"]), str(row["table"])), str(row["name"])
                self.bases.setdefault(k, {})[column] = str(row["base"])
                if self.mysql:
                    continue
                if row["composite"]:
                    self.composites.setdefault(k, []).append(column)
                if row["extension"]:
                    self.texts.setdefault(k, []).append(column)
                if row["loose"]:
                    self.loose.setdefault(k, []).append(column)
                if row["ops"] is not None:
                    opcast = row["opcast"]
                    self.ops.setdefault(k, {})[column] = (
                        [str(o) for o in cast(list[object], row["ops"])],
                        None if opcast is None else str(opcast),
                    )
        return self.tables

    async def table(
        self, schema: str, name: str, *, fresh: bool = False
    ) -> tuple[TableSnap, dict[str, str]]:
        """The table and each column's base type (``_BASE_TYPES``). ``fresh`` re-reads the
        schema: a write built from a stale snapshot matched rows by a dropped key and cast
        values to a column's old type (S4-3)."""
        k = (schema, name)
        table = (await self.load_snapshot(refresh=fresh)).get(k)
        if table is None and not fresh:
            table = (await self.load_snapshot(refresh=True)).get(k)
        if table is None:
            raise StudioError(f"unknown table {schema}.{name}", 404)
        if self.sqlite and table.get("options", {}).get("strict"):
            # ANY has NUMERIC affinity, but in a STRICT table it has none, like no type at all.
            return table, {
                c: "" if t["type"] == "ANY" else t["type"] for c, t in table["columns"].items()
            }
        return table, {
            c: self.bases.get(k, {}).get(c, t["type"]) for c, t in table["columns"].items()
        }

    async def checked_table(self, schema: str, name: str) -> tuple[TableSnap, dict[str, str]]:
        """For a read: the cached table, re-read when its columns changed outside Studio. A
        stale type decoded a column changed to jsonb as JSON, and saving that wrote numbers
        back as strings (S5-4)."""
        if self.sqlite:
            return await self.table(schema, name, fresh=True)
        table, base = await self.table(schema, name)
        if self.mysql:
            async with self.pool().acquire() as conn:
                sql = f"{mysql.COLUMN_TYPES} AND TABLE_NAME = ?"
                rows = await conn.fetch_dicts(sql, [schema, schema, name])
            now = {str(r["name"]): str(r["base"]) for r in rows}
            same = now == self.bases.get((schema, name), {})
            return (table, base) if same else await self.table(schema, name, fresh=True)
        async with self.pool().acquire() as conn, conn.transaction(readonly=True):
            rows = await conn.fetch_dicts(f"{_BASE_TYPES} AND c.relname {_EQ} $2", [[schema], name])
        k = (schema, name)
        if {str(r["name"]): str(r["base"]) for r in rows} != self.bases.get(k, {}) or {
            str(r["name"]) for r in rows if r["loose"]
        } != set(self.loose.get(k, [])):
            return await self.table(schema, name, fresh=True)
        return table, base

    def read_only_columns(self, table: TableSnap) -> list[str]:
        """Composite columns: the grid shows them, but does not write them (S5-2)."""
        if self.sqlite or self.mysql:
            return [n for n, c in table["columns"].items() if "generated" in c]
        composites = self.composites.get((table["schema"], table["name"]), [])
        return [c for c in table["columns"] if c in composites]

    def text_columns(self, table: TableSnap) -> list[str]:
        return self.texts.get((table["schema"], table["name"]), [])

    def operators(self, table: TableSnap) -> dict[str, Ops]:
        return self.ops.get((table["schema"], table["name"]), {})

    # -- query history and saved queries ----------------------------------------------

    def load_state(self) -> bool | None:
        """Whether the state came from the file, or None when it cannot be read."""
        if self.state_path is None:
            return False
        try:
            data = cast(object, json.loads(self.state_path.read_text(encoding="utf-8")))
            if not isinstance(data, dict):
                raise ValueError("not an object")
        except FileNotFoundError:
            return False
        except OSError:
            log.warning("could not read Studio state %s", self.state_path)
            return None
        except ValueError:
            # A mistake in an edit by hand: the next save must not delete the queries in it.
            log.warning("ignoring unreadable Studio state %s", self.state_path)
            if self.read_only:
                return False
            try:
                self.state_path.replace(self.state_path.with_name(f"{self.state_path.name}.bad"))
            except OSError:
                return None
            return False
        state = cast(dict[str, object], data)
        history = state.get("history")
        # S15: a read-only Studio does not see the read-write history (it keeps its own,
        # in memory only).
        if isinstance(history, list) and not self.read_only:
            self.history = [h for h in cast(list[object], history) if isinstance(h, dict)]
            del self.history[:-MAX_HISTORY]
        saved = state.get("saved")
        if isinstance(saved, dict):
            self.saved = {
                k: v for k, v in cast(dict[str, object], saved).items() if isinstance(v, str)
            }
        return True

    def write_state(self) -> bool:
        if self.state_path is None:
            return True
        # Never written through a symlink: a project from someone else could point it at any
        # file of the user. One at state_path is replaced, not followed.
        part = self.state_path.with_name(f"{self.state_path.name}.{os.getpid()}")
        try:
            # The history holds whatever SQL was run, passwords included (C6): keep the file
            # private to this user, and the folder out of version control.
            folder = self.state_path.parent
            folder.mkdir(parents=True, exist_ok=True)
            with (
                contextlib.suppress(FileExistsError),
                (folder / ".gitignore").open("x", encoding="utf-8") as f,
            ):
                f.write("# mizzle Studio state: query history may hold secrets\n*\n")
            payload = json.dumps({"history": self.history, "saved": self.saved}, indent=2)
            # Through a file of its own, so that another Studio never reads half of it.
            part.unlink(missing_ok=True)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            with os.fdopen(os.open(part, flags, 0o600), "w", encoding="utf-8") as f:
                f.write(payload + "\n")
            part.replace(self.state_path)
        except OSError:
            log.warning("could not write Studio state %s", self.state_path)
            with contextlib.suppress(OSError):
                part.unlink(missing_ok=True)
            return False
        return True

    def change_state(self, change: Callable[[], object]) -> None:
        """Make ``change`` in memory and in the file. Another Studio of this project may have
        written the file, so it is read first. A change that could not be saved is made again
        on what the file holds by then."""
        if self.read_only:  # S15: read-only never writes the file
            change()
            return
        loaded = self.load_state()
        for earlier in self.unsaved if loaded else ():
            earlier()
        change()
        self.unsaved.append(change)
        # A file that cannot be read is not replaced: its queries would be lost.
        if loaded is not None and self.write_state():
            self.unsaved.clear()

    def record_history(self, sql: str, *, ok: bool) -> None:
        at = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")

        def change() -> None:
            self.history.append({"sql": sql, "at": at, "ok": ok})
            del self.history[:-MAX_HISTORY]

        self.change_state(change)

    def clear_history(self) -> None:
        self.change_state(lambda: self.history.clear())

    def save_query(self, name: str, sql: str) -> None:
        self.change_state(lambda: self.saved.update({name: sql}))

    def delete_query(self, name: str) -> bool:
        existed: list[bool] = []
        self.change_state(lambda: existed.append(self.saved.pop(name, None) is not None))
        return existed[0]


# -- SQL helpers ----------------------------------------------------------------------


def _column(table: TableSnap, name: object) -> ColumnSnap:
    if not isinstance(name, str) or name not in table["columns"]:
        raise StudioError(f"unknown column {name!r} in {table['name']}")
    return table["columns"][name]


def _object(value: object, what: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise StudioError(f"{what} must be a JSON object")
    return cast(dict[str, object], value)  # JSON object keys are always strings


def _array(value: object, what: str) -> list[object]:
    if not isinstance(value, list):
        raise StudioError(f"{what} must be a JSON list")
    return cast(list[object], value)


# A size or precision modifier, or a quoted name (kept as it is).
_TYPMOD = re.compile(r'"(?:[^"]|"")*"|\(-?\d+(?:\s*,\s*-?\d+)?\)')
# Without its modifier, character means character(1) and bit means bit(1). The quoted name
# has no such rule, and unlike bit varying it also compares with a bit(n)[].
_UNBOUNDED = {"character": "bpchar", "bit": 'pg_catalog."bit"'}


# The interval type as format_type() prints it: interval, interval(3), interval day to
# second(3), and arrays of them. Not a type that merely starts with "interval" (S5-3).
_INTERVAL = re.compile(r"interval(?:\(\d+\)| [a-z ]+(?:\(\d+\))?)?((?:\[\])*)")


def _cast_type(type_name: str, base: str) -> str:
    """The column's type without its modifier. An explicit CAST to varchar(5) or
    numeric(5,2) cuts or rounds the value silently, so an insert stored "qwert" and a key
    filter matched the wrong row (C4). Without it, the column's own assignment and
    comparison check the value."""
    # Introspected types come from format_type(), which already quotes when needed.
    full = SERIAL_TYPES.get(type_name, type_name)
    bare = _TYPMOD.sub(lambda m: m.group(0) if m.group(0).startswith('"') else "", full)
    # Array suffixes only: a "[]" inside a quoted name ("a[]b") is part of the name (S7-6).
    arrays = 0
    while bare.endswith("[]"):
        bare, arrays = bare[:-2].rstrip(), arrays + 1
    bare = bare.strip()
    if interval := _INTERVAL.fullmatch(base):  # "interval year to month" cuts the days off
        return "interval" + interval.group(1)
    return _UNBOUNDED.get(bare, bare) + "[]" * arrays


def _as_text(value: object) -> str | None:
    """Values travel as text and are CAST server-side, so every type uses its input syntax."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict | list):
        return json.dumps(value)
    return str(value)


# Each column's type as it behaves: a domain resolved to its base type, through domains over
# domains and arrays of domains (``d[]`` -> ``jsonb[]``), by the server (S5-6). Every
# type-dependent rule (exact text, CSV signs, key casts, sorting) reads it, so a domain acts
# like its base type everywhere (S7, S4-1, S4-5, S4-6).
# These are arrays by category, with a text form ("1 2") and operators of their own.
_VECTOR = f"t.oid {_EQ} ANY('{{int2vector,oidvector}}'::pg_catalog.regtype[]::pg_catalog.oid[])"
_BASE_TYPES = f"""
WITH RECURSIVE r(rel, name, oid, typmod, dims) AS (
  SELECT a.attrelid, a.attname::pg_catalog.text, a.atttypid, a.atttypmod, 0
  FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid {_EQ} a.attrelid
  JOIN pg_catalog.pg_namespace n ON n.oid {_EQ} c.relnamespace
  WHERE n.nspname {_EQ} ANY($1::pg_catalog.text[])
    AND c.relkind {_EQ} ANY('{{r,p}}'::pg_catalog."char"[])
    AND a.attnum OPERATOR(pg_catalog.>) 0 AND NOT a.attisdropped
  UNION ALL
  SELECT r.rel, r.name,
         CASE WHEN t.typtype {_EQ} 'd' THEN t.typbasetype ELSE t.typelem END,
         CASE WHEN t.typtype {_EQ} 'd' THEN t.typtypmod ELSE r.typmod END,
         r.dims OPERATOR(pg_catalog.+) CASE WHEN t.typtype {_EQ} 'd' THEN 0 ELSE 1 END
  FROM r JOIN pg_catalog.pg_type t ON t.oid {_EQ} r.oid
  WHERE t.typtype {_EQ} 'd' OR (t.typcategory {_EQ} 'A' AND NOT {_VECTOR})
)
SELECT n.nspname AS schema, c.relname AS table, r.name,
       pg_catalog.format_type(r.oid, r.typmod)
         OPERATOR(pg_catalog.||) pg_catalog.repeat('[]', r.dims) AS base,
       t.typtype {_EQ} 'c' AS composite,
       EXISTS (SELECT FROM pg_catalog.pg_attribute a
         JOIN pg_catalog.pg_collation co ON co.oid {_EQ} a.attcollation
         WHERE a.attrelid {_EQ} r.rel AND a.attname {_EQ} r.name::pg_catalog.name
           AND NOT co.collisdeterministic) AS loose,
       -- a base type no built-in one (16384: FirstNormalObjectId), an extension's
       t.typtype {_EQ} 'b' AND t.oid OPERATOR(pg_catalog.>=) 16384 AS extension,
       -- an operator outside pg_catalog: both sides are cast to its exact input type
       ops.ops, CASE WHEN NOT ops.builtin THEN oc.intype END AS opcast
FROM r JOIN pg_catalog.pg_type t ON t.oid {_EQ} r.oid
-- S9-1: the column type's default btree opclass, picked as PostgreSQL picks it (an exact
-- input type, else a polymorphic or binary-coercible one), and its < <= = >= > operators.
-- Only a superuser creates an opclass, so another role cannot plant one.
LEFT JOIN LATERAL (
  SELECT c.opcfamily, c.opcintype,
         pg_catalog.quote_ident(cn.nspname) OPERATOR(pg_catalog.||) '.'
           OPERATOR(pg_catalog.||) pg_catalog.quote_ident(ct.typname) AS intype
  FROM pg_catalog.pg_opclass c
  JOIN pg_catalog.pg_am am ON am.oid {_EQ} c.opcmethod
  JOIN pg_catalog.pg_type ct ON ct.oid {_EQ} c.opcintype
  JOIN pg_catalog.pg_namespace cn ON cn.oid {_EQ} ct.typnamespace
  WHERE am.amname {_EQ} 'btree' AND c.opcdefault AND CASE
    WHEN r.dims OPERATOR(pg_catalog.>) 0
      THEN c.opcintype {_EQ} 'pg_catalog.anyarray'::pg_catalog.regtype
    ELSE c.opcintype {_EQ} r.oid
      OR c.opcintype {_EQ} CASE t.typtype
        WHEN 'e' THEN 'pg_catalog.anyenum'::pg_catalog.regtype
        WHEN 'r' THEN 'pg_catalog.anyrange'::pg_catalog.regtype
        WHEN 'm' THEN 'pg_catalog.anymultirange'::pg_catalog.regtype
        WHEN 'c' THEN 'pg_catalog.record'::pg_catalog.regtype END
      OR EXISTS (SELECT FROM pg_catalog.pg_cast x WHERE x.castsource {_EQ} r.oid
        AND x.casttarget {_EQ} c.opcintype AND x.castmethod {_EQ} 'b'
        AND x.castcontext {_EQ} 'i') END
  ORDER BY c.opcintype {_EQ} r.oid DESC LIMIT 1
) oc ON true
LEFT JOIN LATERAL (
  SELECT pg_catalog.array_agg('OPERATOR(' OPERATOR(pg_catalog.||)
           pg_catalog.quote_ident(n.nspname) OPERATOR(pg_catalog.||) '.'
           OPERATOR(pg_catalog.||) o.oprname OPERATOR(pg_catalog.||) ')'
           ORDER BY a.amopstrategy) AS ops,
         pg_catalog.bool_and(n.nspname {_EQ} 'pg_catalog') AS builtin
  FROM pg_catalog.pg_amop a
  JOIN pg_catalog.pg_operator o ON o.oid {_EQ} a.amopopr
  JOIN pg_catalog.pg_namespace n ON n.oid {_EQ} o.oprnamespace
  WHERE a.amopfamily {_EQ} oc.opcfamily AND a.amoplefttype {_EQ} oc.opcintype
    AND a.amoprighttype {_EQ} oc.opcintype AND a.amoppurpose {_EQ} 's'
) ops ON true
JOIN pg_catalog.pg_class c ON c.oid {_EQ} r.rel
JOIN pg_catalog.pg_namespace n ON n.oid {_EQ} c.relnamespace
WHERE t.typtype OPERATOR(pg_catalog.<>) 'd'
  AND (t.typcategory OPERATOR(pg_catalog.<>) 'A' OR {_VECTOR})
"""

# A column type that is JSON itself (after domains), not something to_jsonb() turned into JSON.
_JSON_TYPE = re.compile(r"jsonb?")


def _hex(value: object) -> bytes | None:
    """The bytes of a ``\\x`` hex string, the grid's form of a SQLite blob."""
    if isinstance(value, str) and value.startswith("\\x"):
        try:
            return bytes.fromhex(value[2:])
        except ValueError:
            pass
    return None


def _blob_affinity(base: str) -> bool:
    """SQLite's BLOB affinity rule, for a cell with no value yet. An untyped column also has
    it, but there a typed value stays text, as it does in SQL."""
    t = base.upper()
    return "BLOB" in t and not any(s in t for s in ("INT", "CHAR", "CLOB", "TEXT"))


def _no_affinity(base: str) -> bool:
    """Whether a SQLite column stores and compares a text as it is, digits or not."""
    return base == "" or _blob_affinity(base)


def _is_boolean(value: object, base: str) -> bool:
    return base.startswith("BOOL") and isinstance(value, str) and value.lower() in ("true", "false")


class _BadText(bytes):
    """A SQLite text cell that is not valid in the database's encoding, as its bytes."""


def _sqlite_cell(ref: str) -> str:
    """A cell as ``Studio.sqlite_cells`` reads it: text as its bytes (the driver fails the whole
    query on text that does not decode), so a blob as hex to tell the two apart."""
    return (
        f"CASE typeof({ref}) WHEN 'text' THEN CAST({ref} AS BLOB)"
        f" WHEN 'blob' THEN hex({ref}) ELSE {ref} END"
    )


# Declared types an infinite number is at home in. Others have numeric affinity by accident
# (STRING, TIMESTAMP), and there "Infinity" is text.
_REAL_TYPE = re.compile(
    r"(?:REAL|FLOAT[48]?|DOUBLE(?: PRECISION)?|NUMERIC|DEC(?:IMAL)?|NUMBER)(?: ?\(.*\))?",
    re.IGNORECASE,
)


# Declared types whose whole numbers must not be rounded (_exact_integer). Without an INT,
# CHAR, CLOB, TEXT and BLOB win: such a column keeps the text.
_EXACT_TYPE = re.compile(r"INT|^(?:NUMERIC|DEC|NUMBER)(?!.*(?:CHAR|CLOB|TEXT|BLOB))", re.IGNORECASE)


def _storage(cell: object, base: str) -> str:
    """The storage class that text typed over a SQLite ``cell`` is read as. An empty cell, or
    one of a new row, goes by its declared type."""
    if cell is None:
        return "blob" if _blob_affinity(base) else "real" if _REAL_TYPE.fullmatch(base) else "text"
    if isinstance(cell, bytes) and not isinstance(cell, _BadText):
        return "blob"
    return "real" if isinstance(cell, float) else "integer" if isinstance(cell, int) else "text"


_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_INFINITY = re.compile(r"[+-]?inf(?:inity)?", re.IGNORECASE | re.ASCII)


def _decimal(text: str) -> Decimal:
    try:
        return Decimal(text)
    except InvalidOperation:  # an exponent past Decimal's own limits
        return Decimal(float(text))


def _number(value: object) -> int | float | None:
    """A text as the number SQLite reads it as, if any, or an infinity as the grid shows it."""
    if not isinstance(value, str) or not (_NUMBER.fullmatch(value) or _INFINITY.fullmatch(value)):
        return None
    number = float(value)
    if abs(number) <= 2**63:
        exact = _decimal(value)
        n = int(exact)  # int() of the text refuses more than 4300 digits, leading zeros too
        if n == exact and -(2**63) <= n < 2**63:
            return n
    return number


def _real(value: str) -> float | None:
    """The REAL that ``value`` gives exactly, or that the grid prints as ``value``."""
    number = float(value)
    if math.isinf(number) or _decimal(value) not in (Decimal(number), Decimal(repr(number))):
        return None
    return number


def _exact_integer(value: str) -> str | int:
    """SQLite reads 9007199254740993.0 as a REAL, rounded, before it makes it an integer: give
    it the integer. It stores a number outside 64 bits as REAL: only one that a REAL holds, or
    that is how a REAL cell prints, is stored as typed."""
    text = value.strip(" \t\n\v\f\r")  # as SQLite's affinity does
    number = _number(text)
    if isinstance(number, int) and abs(number) > _EXACT_INT:
        return number
    past = isinstance(number, float) and abs(number) >= 2**63 and _NUMBER.fullmatch(text)
    if past and _real(text) is None:
        raise StudioError("number out of range: SQLite integers have 64 bits")
    return value


def _param(
    params: list[object],
    type_name: str,
    value: object,
    base: str,
    sqlite: bool = False,
    storage: str | None = None,
) -> str:
    """``value`` cast to ``type_name``: the column's type for a value written,
    ``_compared_type`` for one compared. ``storage``: the ``_storage`` of the SQLite cell
    written. A blob takes its ``\\x`` hex (decided by storage class: SQLite's declared type does
    not fix it, and the grid shows every blob as hex)."""
    if sqlite:
        if isinstance(value, dict | list):
            value = json.dumps(value)
        if storage == "blob" and isinstance(value, str):
            if not value.startswith("\\x"):
                raise StudioError("enter binary values as hexadecimal with a backslash-x prefix")
            if (value := _hex(value)) is None:
                raise StudioError("invalid hexadecimal value")
        if _is_boolean(value, base):
            value = str(value).lower() == "true"
        if storage == "real" and isinstance(value, str) and _INFINITY.fullmatch(value):
            value = float(value)  # the grid shows an infinite REAL as "inf"; affinity keeps text
        if storage is not None and _EXACT_TYPE.search(base) and isinstance(value, str):
            value = _exact_integer(value)
        if (
            storage in ("integer", "real")
            and _no_affinity(base)
            and isinstance(value, str)
            and _NUMBER.fullmatch(value)
        ):  # SQLite converts nothing here: the text of a number made the cell text
            if storage == "integer":
                _exact_integer(value)  # refuses one that does not fit
            real = _real(value) if storage == "real" else None
            value = _number(value) if real is None else real
        params.append(value)
        return f"?{len(params)}"
    if base in ("int2vector", "oidvector") and isinstance(value, list):
        value = " ".join(map(str, cast(list[object], value)))
    if not _JSON_TYPE.fullmatch(base) and isinstance(value, dict | list):
        # S4-8: an array (or a composite in a filter) as the grid has it (to_jsonb's JSON).
        # Its text form is not the type's input syntax ("[1, 2]"), so the server's own
        # JSON-to-type conversion reads it back.
        params.append(json.dumps(value))
        return (
            "(SELECT x.v FROM pg_catalog.jsonb_to_record(pg_catalog.jsonb_build_object("
            f"'v', ${len(params)}::pg_catalog.text::pg_catalog.jsonb)) "
            f"AS x(v {_cast_type(type_name, base)}))"
        )
    params.append(_as_text(value))
    return f"CAST(${len(params)}::pg_catalog.text AS {_cast_type(type_name, base)})"


def _compared_type(column: ColumnSnap, base: str) -> str:
    """F43: a key or filter value is cast to the base type, so a domain's CHECK does not run
    on it (a key failing a NOT VALID check could not be edited). An array of a domain keeps
    its own type: its = has no cast to the base type's array."""
    return column["type"] if column["type"].endswith("[]") else base


def _compare(op: str, ref: str, value: str, ops: Ops | None) -> str:
    """S9-1: ``ref <op> value`` with the column type's own btree operator, schema-qualified.
    A bare ``=`` resolved through search_path: varchar has no ``=`` of its own (it uses text's)
    and an enum uses anyenum's, so a planted exact-type public ``=`` won and ran as the Studio
    user. The opclass operator is also the one a key's index uses."""
    if ops is None:  # no btree opclass (json, point): equal text forms, and no order
        if op not in ("eq", "ne"):
            raise StudioError(f"cannot compare {ref} with {op}: its type has no order")
        expr = f"{ref}::pg_catalog.text {_EQ} ({value})::pg_catalog.text"
    else:
        names, opcast = ops
        if opcast is not None:  # exact operand types: nothing planted in its schema matches
            ref, value = f"{ref}::{opcast}", f"({value})::{opcast}"
        expr = f"{ref} {names[_COMPARE[op]]} {value}"
    return f"NOT ({expr})" if op == "ne" else expr


def _operators(ops: Mapping[str, Ops], column: str, base: Mapping[str, str]) -> Ops | None:
    """point[] has the array operators, but they fail: its elements have none."""
    return None if _UNSORTABLE.fullmatch(base[column]) else ops.get(column)


def _composite_value(text: str) -> object:
    """A composite as the grid shows it (to_jsonb's JSON), or its own text, "(1,2)"."""
    try:
        value = cast(object, json.loads(text))
    except (ValueError, RecursionError):
        return text
    return cast(object, value) if isinstance(value, dict | list) else text


def _shown(ref: str, base: str) -> str | None:
    """A PostgreSQL value as the grid shows it, where that is not its text form: a timestamp
    has a "T", an array is JSON. None for text and for columns shown as their text."""
    if _EXACT_TEXT.fullmatch(base) or re.fullmatch(r"text|character varying(?:\(\d+\))?", base):
        return None
    # to_jsonb() writes "1, 2" where the browser has "1,2", but a float as the grid does.
    function = "to_jsonb" if base in ("real", "double precision") else "to_json"
    return f"(pg_catalog.{function}({ref}) OPERATOR(pg_catalog.#>>) '{{}}'::pg_catalog.text[])"


def _where(
    studio: Studio,
    table: TableSnap,
    base: Mapping[str, str],
    filters: list[object],
    params: list[object],
) -> str:
    sqlite, ops = studio.sqlite, studio.operators(table)
    parts: list[str] = []
    for item in filters:
        f = _object(item, "filter")
        column = _column(table, f.get("column"))
        ref = f"t.{studio.name(column['name'])}"
        op = f.get("op")
        b = base[column["name"]]
        if isinstance(op, str) and op in _COMPARE:
            if studio.mysql:
                parts.append(mysql.compare(params, ref, _OPERATORS[op], f.get("value"), b))
                continue
            if sqlite:
                parts.append(
                    _sqlite_compare(
                        params, ref, _OPERATORS[op], f.get("value"), b, from_filter=True
                    )
                )
                continue
            given = f.get("value")
            if isinstance(given, str) and column["name"] in studio.read_only_columns(table):
                given = _composite_value(given)
            value = _param(params, _compared_type(column, b), given, b)
            parts.append(_compare(op, ref, value, _operators(ops, column["name"], base)))
        elif op in ("like", "ilike"):
            pattern = _as_text(f.get("value")) or ""
            if studio.mysql:
                parts.append(mysql.like(params, ref, b, pattern, op == "like"))
                continue
            if sqlite:
                # A blob matches as the grid shows it. LIKE ignores ASCII case; GLOB keeps it.
                params.append(pattern if op == "ilike" else _glob(pattern))
                shown = (
                    f"CASE WHEN typeof({ref}) = 'blob' THEN '\\x' || lower(hex({ref}))"
                    f" ELSE {ref} END"
                )
                match = (
                    f"LIKE ?{len(params)} ESCAPE '\\'" if op == "ilike" else f"GLOB ?{len(params)}"
                )
                parts.append(f"{shown} {match}")
                continue
            params.append(pattern)
            like = "~~" if op == "like" else "~~*"
            pattern = f"${len(params)}::pg_catalog.text"
            text = f"{ref}::pg_catalog.text"
            if column["name"] in studio.loose.get((table["schema"], table["name"]), []):
                text += ' COLLATE pg_catalog."default"'  # ILIKE refuses a nondeterministic one
            match = f"{text} OPERATOR(pg_catalog.{like}) {pattern}"
            grid = _shown(ref, b)
            if grid and column["name"] not in studio.text_columns(table):
                match = f"({match} OR {grid} OPERATOR(pg_catalog.{like}) {pattern})"
            parts.append(match)
        elif op == "is_null":
            parts.append(f"{ref} IS NULL")
        elif op == "is_not_null":
            parts.append(f"{ref} IS NOT NULL")
        else:
            raise StudioError(f"unknown filter operator {op!r}")
    return f" WHERE {' AND '.join(parts)}" if parts else ""


def _sqlite_compare(
    params: list[object],
    ref: str,
    operator: str,
    value: object,
    base: str,
    from_filter: bool = False,
) -> str:
    """``ref <operator> value``. A ``\\x`` hex value is compared as its bytes with a blob cell
    and as text with any other: the grid shows a blob as hex, and text may look the same.
    ``from_filter``: ``value`` is a filter's text, so it also matches a cell of another storage
    class that the grid shows as that text."""
    text = _param(params, base, value, base, True)
    cases: dict[str, object] = {}  # storage class -> what its cells are compared with
    if (blob := _hex(value)) is not None:
        cases["blob"] = blob
    elif isinstance(value, str) and (number := _number(value)) is not None:
        # The grid shows the REAL 1234567890123456768 as 1234567890123456800.
        real = number if (shown := _real(value)) is None else shown
        # SQLite converts "inf" for no column, and reads 9007199254740993.0 as a REAL, rounded.
        rounded = abs(number) > _EXACT_INT and not value.lstrip("+-").isdigit()
        if math.isinf(number) or (
            from_filter and (_no_affinity(base) or real != number or rounded)
        ):
            cases["integer"], cases["real"] = number, real
    elif from_filter and _is_boolean(value, base):
        cases["text"] = value
    if not cases:
        return f"{ref} {operator} {text}"
    whens: list[str] = []
    for storage, operand in cases.items():
        params.append(operand)
        whens.append(f"WHEN '{storage}' THEN {ref} {operator} ?{len(params)}")
    return f"CASE typeof({ref}) {' '.join(whens)} ELSE {ref} {operator} {text} END"


_GLOB_LITERAL = {"*": "[*]", "?": "[?]", "[": "[[]"}


def _glob(like: str) -> str:
    """A LIKE pattern (``\\`` escapes) as the case-sensitive GLOB pattern that matches the same."""
    out: list[str] = []
    chars = iter(like)
    for ch in chars:
        if ch == "\\":
            ch = next(chars, ch)
            out.append(_GLOB_LITERAL.get(ch, ch))
        else:
            out.append({"%": "*", "_": "?"}.get(ch) or _GLOB_LITERAL.get(ch, ch))
    return "".join(out)


def _sqlite_key(value: object) -> JSON:
    # SQLite's declared type does not determine a key's storage class. A
    # blob and its hex display string can both be keys in the same column.
    if isinstance(value, bytes):
        return {"bad text" if isinstance(value, _BadText) else "blob": value.hex()}
    if isinstance(value, str):
        return {"text": value}
    if isinstance(value, int) and abs(value) > _EXACT_INT:
        return {"integer": str(value)}
    if isinstance(value, float):
        return {"real": repr(value)}
    return jsonable(value)


def _sqlite_key_value(value: object) -> object:
    fields = _object(value, "SQLite key")
    if len(fields) == 1:
        kind, raw = next(iter(fields.items()))
        if isinstance(raw, str):
            try:
                if kind == "text":
                    return raw
                if kind == "blob":
                    return bytes.fromhex(raw)
                if kind == "bad text":
                    return _BadText.fromhex(raw)
                if kind == "integer":
                    return int(raw)
                if kind == "real" and not math.isnan(number := float(raw)):
                    return number
            except ValueError:
                pass
    raise StudioError("invalid SQLite key")


def _key_match(
    studio: Studio,
    table: TableSnap,
    base: Mapping[str, str],
    key_values: object,
    params: list[object],
) -> str:
    sqlite, ops = studio.sqlite, studio.operators(table)
    pk = table["primary_key"]
    if pk is None:
        raise StudioError(f"{table['name']} has no primary key; change its rows with SQL")
    values = _object(key_values, "key")
    if set(values) != set(pk["columns"]):
        raise StudioError(f"key must give exactly the primary key columns {pk['columns']}")
    parts: list[str] = []
    for c in pk["columns"]:
        to = _compared_type(_column(table, c), base[c])
        ref = f"t.{studio.name(c)}"
        if studio.mysql:
            parts.append(mysql.compare(params, ref, "=", values[c], base[c]))
        elif sqlite and isinstance(values[c], dict):
            params.append(value := _sqlite_key_value(values[c]))
            param = f"?{len(params)}"
            if isinstance(value, _BadText):
                param = f"CAST({param} AS TEXT)"
            parts.append(f"{ref} IS {param}")
        elif sqlite:
            parts.append(_sqlite_compare(params, ref, "IS", values[c], base[c]))
        else:
            param = _param(params, to, values[c], base[c])
            parts.append(_compare("eq", ref, param, _operators(ops, c, base)))
    return " AND ".join(parts)


# S4-9: built-in types with no default ordering (and arrays of them).
# ponytail: a fixed list; a composite with such a field still fails in the database (a 400).
_UNSORTABLE = re.compile(
    r"(?:json|xml|point|line|lseg|box|path|polygon|circle|jsonpath|xid|cid|aclitem"
    r"|txid_snapshot|pg_snapshot)(?:\[\])*"
)


def _unsortable(studio: Studio, base: Mapping[str, str]) -> list[str]:
    if studio.mysql:
        return [name for name, t in base.items() if mysql.unsortable(t)]
    return [name for name, t in base.items() if _UNSORTABLE.fullmatch(t)]


def _order_sql(
    studio: Studio, table: TableSnap, base: Mapping[str, str], q: Mapping[str, str]
) -> str:
    order = q.get("order")
    if order:
        column = _column(table, order)
        if column["name"] in _unsortable(studio, base):
            raise StudioError(f"cannot sort by {column['name']}: {column['type']} has no order")
        direction = "DESC" if q.get("dir") == "desc" else "ASC"
        sort = [f"t.{studio.name(column['name'])} {direction}"]
    else:
        sort = []
    if studio.mysql and table["primary_key"] is None:
        # MySQL has no row id. Rows that are equal in all columns may swap places. Without a
        # sort the rows come in the order of the table.
        rest = [f"t.{studio.name(c)}" for c in base if sort and c != order]
        return " ORDER BY " + ", ".join(sort + rest) if sort else ""
    # S13: the key (or ctid) breaks ties, or OFFSET paging repeats and skips rows. A ctid
    # is unique per partition or child table only, so tableoid comes first (S4-7).
    pk = table["primary_key"]
    # json[] can be a key, and has no order. MySQL refuses such keys.
    unsortable = [] if studio.mysql else _unsortable(studio, base)
    keys = [c for c in pk["columns"] if c not in unsortable] if pk else []
    sort += [f"t.{studio.name(c)}" for c in keys]
    if pk is None or len(keys) < len(pk["columns"]):
        sort += ["t.rowid"] if studio.sqlite else ["t.tableoid", "t.ctid"]
    return " ORDER BY " + ", ".join(sort)


# A cell a spreadsheet would evaluate as a formula. CSV has no types, so the only defence is
# to make the text unambiguous: a leading apostrophe is the conventional "this is text" mark
# (Excel, LibreOffice and Sheets all show the rest of the cell and keep it inert).
_FORMULA_LEAD = ("=", "+", "-", "@")
# Types whose text form is a number, interval, date or time: a leading "-" is a sign, not a
# formula, and prefixing it corrupted the value (B19). to_jsonb() turns intervals, money and
# dates into JSON strings, so the column type, not the Python type, tells them apart.
# JSON columns are not here: they arrive as their exact text (``_EXACT_TEXT``), and only that
# text is safe; a JSON string decoded to a str is not (S4-1).
# The whole type name must match (``fullmatch``): a domain ``"date".note`` over text starts
# with ``date`` too (B73). Only modifiers may follow: ``(3)``, ``with time zone``,
# ``day to second``.
_SIGNED_TYPE = re.compile(
    r"(?:smallint|integer|bigint|(?:small|big)?serial|numeric|decimal|real|double precision"
    r"|money|interval|date|time|timestamp)\b[a-z0-9 (),]*",
    re.IGNORECASE,
)


# What a signed value's text can hold: a sign or "@" (verbose interval), then letters,
# digits, spaces and . , : $ + - and currency signs: "-5", "-1 days +02:00", "-$1.00",
# "-infinity". No ( | ! " ' = ; & that a formula needs to call a function or DDE. The
# column type comes from a parsed type name, so the text must look inert too: a text
# column misread as numeric cannot pass "-2+3+cmd|' /C calc'!A0".
_INERT_SIGNED = re.compile(r"[-+@][\w .,:$+\-€£¥₹]*")


def _csv_safe(text: str) -> str:
    # The spreadsheet skips leading whitespace, so " =1+1" and "\n=cmd" are formulas too.
    risky = text.startswith(("\t", "\r")) or text.lstrip().startswith(_FORMULA_LEAD)
    return f"'{text}" if risky else text


def _cell(value: object, base: str) -> str:
    """One CSV cell. Only text is neutralised: a number, a string from a numeric,
    interval, date or time column, or a column's exact text, cannot be a formula."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict | list):
        return json.dumps(value)  # starts with { or [, never a formula
    if isinstance(value, str):
        signed = _SIGNED_TYPE.fullmatch(base) or _EXACT_TEXT.fullmatch(base)
        return value if signed and _INERT_SIGNED.fullmatch(value) else _csv_safe(value)
    return str(value)


def jsonable(value: object) -> JSON:
    match value:
        case None | bool() | str():
            return value
        case int():  # a browser would round a bigger one (C9)
            return value if abs(value) <= _EXACT_INT else str(value)
        case float():
            return value if value == value and abs(value) != float("inf") else str(value)
        case dict():
            return {str(k): jsonable(v) for k, v in cast(dict[object, object], value).items()}
        case list() | tuple():
            return [jsonable(v) for v in cast(list[object] | tuple[object, ...], value)]
        case bytes():
            return "\\x" + value.hex()
        case datetime.datetime() | datetime.date() | datetime.time():
            return value.isoformat()
        case enum.Enum():
            return jsonable(cast(object, value.value))
        case _:  # Decimal, UUID, timedelta, IP addresses, ...
            return str(value)


class _Named(Protocol):
    """A driver row that knows its column names (asyncpg's Record), duplicates included."""

    def keys(self) -> Iterable[str]: ...


# A browser reads a JSON number as a double: past 2**53 an integer is no longer exact.
_EXACT_INT = 2**53
# Each row as the server's JSON text, decoded by ``_row_json``.
_ROW = "pg_catalog.to_json(t.*)::pg_catalog.text"
# Columns sent as their exact text: a JSON value or a numeric decoded into the browser's
# doubles lost digits (1.50 -> 1.5) and turned big numbers inside JSON into strings, which
# an edit then wrote back (S1, S3).
_EXACT_TEXT = re.compile(r"(?:jsonb?|numeric)(?:\([^)]*\))?(?:\[\])*")
_FLOAT = re.compile(r"(?:real|double precision)(?:\[\])*")
# jsonb_build_object takes at most 100 arguments: 50 columns per call.
_PAIRS = 50


def _row_sql(base: Mapping[str, str], texts: Collection[str] = ()) -> str:
    """``_ROW`` with the json, jsonb and numeric columns (and arrays of them, and domains
    over them: S4-5) as text. So are the values to_jsonb changes: an array whose bounds do
    not start at 1 ("[0:1]={5,6}" became [5, 6]) and a float's -0 (became 0), which saving
    the cell unchanged then wrote back (S6-4). ``texts`` are columns of an extension's type
    (hstore): to_jsonb's JSON for them is not their input syntax, so a save failed (S7-4)."""
    pairs: list[str] = []
    for name, t in base.items():
        column = f"t.{quote(name)}"
        ref = f"{column}::pg_catalog.text"
        value = column
        if _EXACT_TEXT.fullmatch(t) or name in texts:
            # Cast before building the row. Valid json need not fit jsonb (B26).
            value = ref
        elif t.endswith("[]") or _FLOAT.fullmatch(t):
            changed = [f"{ref} OPERATOR(pg_catalog.~~) '[%'"] if t.endswith("[]") else []
            if _FLOAT.fullmatch(t):
                changed.append(f"{ref} OPERATOR(pg_catalog.~) '(^|[{{,])-0($|[,}}])'")
            value = (
                f"CASE WHEN {' OR '.join(changed)} THEN pg_catalog.to_jsonb({ref}) "
                f"ELSE pg_catalog.to_jsonb({column}) END"
            )
        pairs.append(f"{literal(name)}, {value}")
    if not pairs:
        return _ROW
    parts = [
        "pg_catalog.jsonb_build_object(" + ", ".join(pairs[i : i + _PAIRS]) + ")"
        for i in range(0, len(pairs), _PAIRS)
    ]
    return "(" + " OPERATOR(pg_catalog.||) ".join(parts) + ")::pg_catalog.text"


def _exact_int(text: str) -> int | str:
    # A numeric inside a composite can exceed Python's decimal conversion
    # limit. A signed integer this long already exceeds the browser's exact range.
    if len(text) > 17:
        return text
    value = int(text)
    return value if abs(value) <= _EXACT_INT else text


def _exact_float(text: str) -> float | str:
    value = float(text)
    return value if math.isfinite(value) and Decimal(repr(value)) == Decimal(text) else text


def _row_json(text: str) -> JSON:
    """A JSON row, with every number a double cannot hold kept as its
    exact text. Decoding through ``float`` showed ``numeric(40,20)`` values rounded (B71)."""
    return cast(JSON, json.loads(text, parse_int=_exact_int, parse_float=_exact_float))


# -- handlers -------------------------------------------------------------------------


async def _body(request: Request) -> dict[str, object]:
    try:
        data = cast(object, await request.json())
        json.dumps(data, ensure_ascii=False).encode()  # half of a surrogate pair is not text
    except ValueError as exc:
        raise StudioError("request body must be JSON") from exc
    return _object(data, "request body")


def _writable(studio: Studio) -> None:
    if studio.read_only:
        raise StudioError("Studio is in read-only mode", 403)


async def _table(
    studio: Studio, request: Request, *, fresh: bool = False
) -> tuple[TableSnap, dict[str, str]]:
    """The table named in ``/api/tables/<schema>/<table>/<action>``. Read from the raw
    path: the decoded one turns a "/" inside a name (sent as %2F) into a separator (S5)."""
    raw = request.scope.get("raw_path")
    path = raw.decode("ascii") if isinstance(raw, bytes) else cast(str, request.scope["path"])
    parts = path.split("/")
    if len(parts) < 6:
        raise StudioError("expected /api/tables/<schema>/<table>/...", 404)
    schema, name = unquote(parts[-3]), unquote(parts[-2])
    if fresh:
        return await studio.table(schema, name, fresh=True)
    return await studio.checked_table(schema, name)


async def meta(studio: Studio, _request: Request) -> Response:
    return JSONResponse(
        {"read_only": studio.read_only, "dialect": studio.dialect.name, "schemas": studio.schemas}
    )


async def tables(studio: Studio, _request: Request) -> Response:
    loaded = await studio.load_snapshot(refresh=True)
    # S4-9: which columns the grid may offer to sort by.
    listed: list[dict[str, object]] = []
    for t in loaded.values():
        _, base = await studio.table(t["schema"], t["name"])
        columns = {
            name: {**col, "base_type": base[name]} if base[name] != col["type"] else col
            for name, col in t["columns"].items()
        }
        if studio.mysql:
            for name, col in t["columns"].items():
                if col["type"].endswith(mysql.AUTO):
                    columns[name] = {**columns[name], "auto_id": True}
        if studio.sqlite:
            from mizzle.dialects.sqlite.types import rowid_column

            if (key := rowid_column(t)) is not None:
                columns[key] = {**columns[key], "auto_id": True}
        listed.append(
            {
                **t,
                "columns": columns,
                "unsortable": _unsortable(studio, base),
                "read_only": studio.read_only_columns(t),
            }
        )
    return JSONResponse({"tables": listed, "enums": studio.enums})


async def relationships(studio: Studio, _request: Request) -> Response:
    """Nodes and foreign-key edges for the ER diagram: enough to draw the schema without
    shipping the full snapshots."""
    loaded = await studio.load_snapshot(refresh=True)
    nodes = [
        {"schema": t["schema"], "name": t["name"], "columns": list(t["columns"])}
        for t in loaded.values()
    ]
    edges: list[dict[str, object]] = []
    for table in loaded.values():
        for fk in table["foreign_keys"].values():
            edges.append(
                {
                    "name": fk["name"],
                    "from_schema": table["schema"],
                    "from_table": table["name"],
                    "from_columns": fk["columns"],
                    "to_schema": fk["ref_schema"],
                    "to_table": fk["ref_table"],
                    "to_columns": fk["ref_columns"],
                }
            )
    return JSONResponse({"tables": nodes, "relationships": edges})


async def list_rows(studio: Studio, request: Request) -> Response:
    table, base = await _table(studio, request)
    q = request.query_params
    try:
        limit = min(int(q.get("limit", "50")), MAX_PAGE)
        offset = int(q.get("offset", "0"))
        filters = _array(cast(object, json.loads(q.get("filters", "[]"))), "filters")
    except ValueError as exc:
        raise StudioError(f"bad query parameters: {exc}") from exc
    if limit < 0 or offset < 0:
        raise StudioError("limit and offset must be >= 0")
    params: list[object] = []
    where = _where(studio, table, base, filters, params)
    order_sql = _order_sql(studio, table, base, q)
    source = f"{studio.relation(table)} AS t"
    # S7-1: READ ONLY, also in a read-write Studio. Reading a table runs code of the
    # database's (an RLS policy, a type's output function): it must not be able to write.
    async with studio.pool().acquire() as conn, conn.transaction(readonly=True):
        count = "count" if studio.sqlite or studio.mysql else "pg_catalog.count"
        [total] = await conn.fetch(f"SELECT {count}(*) FROM {source}{where}", params)
        rows = await conn.fetch(
            f"SELECT {studio.grid_projection(table, base)} FROM {source}{where}{order_sql}"
            f" LIMIT {limit} OFFSET {offset}",
            params,
        )
    result: dict[str, object] = {
        "total": total[0],
        "rows": [studio.grid_row(table, base, r) for r in rows],
    }
    if studio.sqlite and (pk := table["primary_key"]):
        positions = {name: i for i, name in enumerate(table["columns"]) if name in pk["columns"]}
        cells = [studio.sqlite_cells(r) for r in rows]
        result["keys"] = [{name: _sqlite_key(r[i]) for name, i in positions.items()} for r in cells]
    return JSONResponse(result)


def _download_name(schema: str, table: str, fmt: str) -> str:
    """``Content-Disposition`` for an arbitrary table name.

    Names come from the database, so they can be non-Latin-1 (which used to raise
    ``UnicodeEncodeError`` inside the header) or contain ``"`` (which broke the quoting).
    RFC 5987 ``filename*`` carries the real name; ``filename`` keeps an ASCII fallback.
    """
    name = f"{schema}.{table}.{fmt}"
    ascii_name = name.encode("ascii", "replace").decode("ascii").replace('"', "_")
    ascii_name = re.sub(r"[\x00-\x1f\x7f]", "_", ascii_name)  # S5-8: no CR/LF in a header
    from urllib.parse import quote as url_quote

    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{url_quote(name, safe='')}"


async def export_rows(studio: Studio, request: Request) -> Response:
    """Download every matching row as CSV or JSON (not just the current page).

    The rows are streamed from a server-side cursor, so a large export does not have to fit
    in memory. A query error before the first byte is a 400; a later one cuts the
    connection, so the download fails instead of ending early.
    """
    table, base = await _table(studio, request)
    q = request.query_params
    fmt = q.get("format", "csv").lower()
    if fmt not in ("csv", "json"):
        raise StudioError("format must be 'csv' or 'json'")
    try:
        filters = _array(cast(object, json.loads(q.get("filters", "[]"))), "filters")
    except ValueError as exc:
        raise StudioError(f"bad query parameters: {exc}") from exc
    params: list[object] = []
    where = _where(studio, table, base, filters, params)
    order_sql = _order_sql(studio, table, base, q)
    source = f"{studio.relation(table)} AS t"
    row = (
        studio.grid_projection(table, base)
        if fmt == "csv" or studio.sqlite or studio.mysql
        else _ROW
    )  # JSON export: the server's own JSON
    sql = f"SELECT {row} FROM {source}{where}{order_sql}"
    headers = {
        "Content-Disposition": _download_name(table["schema"], table["name"], fmt),
        "Cache-Control": "no-store",
    }
    columns = list(table["columns"])
    types = [base[c] for c in columns]
    batch_size = 1000

    def chunk(batch: Sequence[Row], first: bool) -> bytes:
        if studio.mysql:
            shown = [[mysql.shown(v, t) for v, t in zip(r, types, strict=True)] for r in batch]
            if fmt == "csv":
                return _csv_chunk(
                    [_cell(v, t) for v, t in zip(r, types, strict=True)] for r in shown
                )
            batch = [(mysql.json_row(base, r),) for r in shown]
        elif studio.sqlite:
            cells = [studio.sqlite_cells(r) for r in batch]
            if fmt == "csv":  # the value, not its declared type, tells a number from text
                return _csv_chunk(
                    [_cell(v if isinstance(v, int | float) else jsonable(v), "") for v in r]
                    for r in cells
                )
            # Integers stay numbers of any size, as in PostgreSQL's own JSON.
            exact = [[v if isinstance(v, int) else jsonable(v) for v in r] for r in cells]
            batch = [(json.dumps(dict(zip(columns, r, strict=True))),) for r in exact]
        elif fmt == "csv":
            named = (cast("Mapping[str, object]", _row_json(cast(str, r[0]))) for r in batch)
            return _csv_chunk(
                [_cell(r.get(c), t) for c, t in zip(columns, types, strict=True)] for r in named
            )
        # The server's own JSON text: exact numbers, nothing re-encoded.
        rows = [cast(str, row[0]).encode() for row in batch]
        return (b"" if first or not rows else b",") + b",".join(rows)

    async def body() -> AsyncGenerator[bytes]:
        async with studio.pool().acquire() as conn, conn.transaction(readonly=True):
            async with aclosing(conn.cursor(sql, params, batch_size)) as batches:
                # The first batch is read before any byte is sent, so a query that fails
                # (a bad filter value) is a 400, not a 200 with a cut-off file (C7).
                none: list[Row] = []
                batch = await anext(batches, none)
                if fmt == "csv":
                    buffer = io.StringIO()
                    csv.writer(buffer).writerow([_csv_safe(c) for c in columns])  # S10
                    head = buffer.getvalue().encode()
                else:
                    head = b"["
                yield head + chunk(batch, True)
                empty = not batch
                async for batch in batches:
                    yield chunk(batch, empty)
                    empty = empty and not batch
            if fmt == "json":
                yield b"]"

    stream = body()
    try:
        first_chunk = await anext(stream)
    except BaseException:
        await stream.aclose()
        raise

    async def rest() -> AsyncGenerator[bytes]:
        # A later failure raises out of the response, so the connection is cut instead of
        # ending the file cleanly.
        yield first_chunk
        async for part in stream:
            yield part

    media = "text/csv; charset=utf-8" if fmt == "csv" else "application/json"
    return _Export(rest(), stream, media_type=media, headers=headers)


@final
class _Export(StreamingResponse):
    """Gives the connection back when the browser stops the download: Starlette cancels the
    response and leaves the generators open."""

    def __init__(
        self,
        content: AsyncGenerator[bytes],
        rows: AsyncGenerator[bytes],
        *,
        media_type: str,
        headers: Mapping[str, str],
    ) -> None:
        super().__init__(content, media_type=media_type, headers=headers)
        self._generators = content, rows

    @override
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await asyncio.shield(asyncio.create_task(self._close()))

    async def _close(self) -> None:
        for generator in self._generators:
            await generator.aclose()


def _csv_chunk(rows: Iterable[Sequence[str]]) -> bytes:
    buffer = io.StringIO()
    csv.writer(buffer).writerows(rows)
    return buffer.getvalue().encode()


async def insert_row(studio: Studio, request: Request) -> Response:
    _writable(studio)
    table, base = await _table(studio, request, fresh=True)
    values = _object((await _body(request)).get("values", {}), "values")
    # S6-3: a new row may give a composite column as its text ("(1,2)"), cast by the server:
    # a NOT NULL one could not be added at all.
    _reject_composites(studio, table, values, text_ok=True)
    if studio.mysql:
        return JSONResponse({"row": await _mysql_insert(studio, table, base, values)}, 201)
    params: list[object] = []
    target = f"{studio.relation(table)} AS t"
    returning = studio.grid_projection(table, base)
    if values:
        columns = [_column(table, c) for c in values]
        names = ", ".join(quote(c["name"]) for c in columns)
        placeholders = ", ".join(
            _param(
                params,
                c["type"],
                values[c["name"]],
                base[c["name"]],
                studio.sqlite,
                _storage(None, base[c["name"]]),
            )
            for c in columns
        )
        sql = f"INSERT INTO {target} ({names}) VALUES ({placeholders}) RETURNING {returning}"
    else:
        sql = f"INSERT INTO {target} DEFAULT VALUES RETURNING {returning}"
    async with studio.pool().acquire() as conn:
        rows = await conn.fetch(sql, params)
    if not rows:  # S14: a BEFORE trigger returned NULL (or a rule did nothing)
        raise StudioError("no row was inserted: a trigger or rule on the table skipped it", 409)
    return JSONResponse({"row": studio.grid_row(table, base, rows[0])}, status_code=201)


async def _mysql_insert(
    studio: Studio, table: TableSnap, base: Mapping[str, str], values: Mapping[str, object]
) -> JSON:
    """MySQL has no RETURNING. The new row is read by its key, or null when Studio does not
    know the key (no primary key, or one from a DEFAULT or a trigger)."""
    params: list[object] = []
    names = ", ".join(studio.name(_column(table, c)["name"]) for c in values)
    marks = ", ".join(mysql.param(params, v, base[c]) for c, v in values.items())
    sql = f"INSERT INTO {studio.relation(table)} ({names}) VALUES ({marks})"
    async with studio.pool().acquire() as conn, conn.transaction():
        assert isinstance(conn, MySQLConnection)
        answer = await conn.run(sql, params, None, False)
        return await _mysql_row(
            studio, conn, table, base, mysql.new_key(table, values, answer.insert_id)
        )


async def _mysql_row(
    studio: Studio,
    conn: Connection,
    table: TableSnap,
    base: Mapping[str, str],
    key: Mapping[str, object],
) -> JSON:
    pk = table["primary_key"]
    if pk is None or set(key) != set(pk["columns"]):
        return None
    params: list[object] = []
    match = _key_match(studio, table, base, key, params)
    source = f"{studio.relation(table)} AS t"
    rows = await conn.fetch(
        f"SELECT {studio.grid_projection(table, base)} FROM {source} WHERE {match}", params
    )
    return studio.grid_row(table, base, rows[0]) if rows else None


async def _mysql_update(
    studio: Studio,
    table: TableSnap,
    base: Mapping[str, str],
    key: object,
    values: Mapping[str, object],
) -> JSON:
    params: list[object] = []
    sets = ", ".join(
        f"{studio.name(_column(table, c)['name'])} = {mysql.param(params, v, base[c])}"
        for c, v in values.items()
    )
    match = _key_match(studio, table, base, key, params)
    async with studio.pool().acquire() as conn, conn.transaction():
        count = await conn.execute(
            f"UPDATE {studio.relation(table)} AS t SET {sets} WHERE {match}", params
        )
        _one_row(count)
        if not count:
            raise StudioError("row not found", 404)
        old = _object(key, "key")
        new = {c: values.get(c, old[c]) for c in old}
        return await _mysql_row(studio, conn, table, base, new)


async def update_row(studio: Studio, request: Request) -> Response:
    _writable(studio)
    table, base = await _table(studio, request, fresh=True)
    body = await _body(request)
    values = _object(body.get("values"), "values")
    if not values:
        raise StudioError("values must not be empty")
    _reject_composites(studio, table, values)
    if studio.mysql:
        row = await _mysql_update(studio, table, base, body.get("key"), values)
        return JSONResponse({"row": row})
    params: list[object] = []
    match = _key_match(studio, table, base, body.get("key"), params)
    key_params = list(params)  # the key's placeholders come first, so ``match`` reuses them
    columns = [_column(table, name) for name in values]
    target = f"{studio.relation(table)} AS t"
    returning = studio.grid_projection(table, base)
    async with studio.pool().acquire() as conn, conn.transaction():
        cells: Sequence[object] = [None] * len(columns)
        if studio.sqlite:  # a cell's storage class, not its declared type, says it holds a blob
            current = ", ".join(_sqlite_cell(f"t.{quote(c['name'])}") for c in columns)
            found = await conn.fetch(f"SELECT {current} FROM {target} WHERE {match}", key_params)
            if not found:
                raise StudioError("row not found", 404)
            cells = studio.sqlite_cells(found[0])
        sets: list[str] = []
        for c, cell in zip(columns, cells, strict=True):
            name = quote(c["name"])
            value, b = values[c["name"]], base[c["name"]]
            if isinstance(cell, _BadText) and (raw := _hex(value)) is not None:
                # Shown as its bytes: unchanged it keeps them, and other hex is not its text.
                if raw != cell:
                    raise StudioError(
                        f"{c['name']} holds text that is not valid {studio.encoding}:"
                        " replace it with plain text, or change its bytes with SQL"
                    )
                sets.append(f"{name} = {name}")
                continue
            if isinstance(cell, str) and value == cell:  # not the text 'true' made a 1
                sets.append(f"{name} = {name}")
                continue
            param = _param(params, c["type"], value, b, studio.sqlite, _storage(cell, b))
            sets.append(f"{name} = {param}")
        sql = f"UPDATE {target} SET {', '.join(sets)} WHERE {match} RETURNING {returning}"
        rows = await conn.fetch(sql, params)
        _one_row(len(rows))
        if not rows and await conn.fetch(f"SELECT 1 FROM {target} WHERE {match}", key_params):
            # S4-10: the row is there, a BEFORE trigger (or a rule) skipped the update.
            raise StudioError("no row was updated: a trigger or rule on the table skipped it", 409)
    if not rows:
        raise StudioError("row not found", 404)
    return JSONResponse({"row": studio.grid_row(table, base, rows[0])})


def _reject_composites(
    studio: Studio, table: TableSnap, values: Mapping[str, object], *, text_ok: bool = False
) -> None:
    for c in studio.read_only_columns(table):
        if c in values and not (text_ok and (values[c] is None or isinstance(values[c], str))):
            if "generated" in table["columns"][c]:
                raise StudioError(f"{c} is a generated column: the database computes it")
            hint = "give it as text, e.g. (1,2)" if text_ok else "change it with SQL"
            raise StudioError(f"{c} is a composite column: {hint}")


def _one_row(count: int) -> None:
    """S4-3: a key that matches several rows (its primary key was dropped since the UI
    loaded the table) changes none of them: raising rolls the transaction back."""
    if count > 1:
        raise StudioError(
            f"the key matches {count} rows, so nothing was changed; reload the table", 409
        )


async def delete_rows(studio: Studio, request: Request) -> Response:
    _writable(studio)
    table, base = await _table(studio, request, fresh=True)
    keys = _array((await _body(request)).get("keys"), "keys")
    if not keys:
        raise StudioError("keys must not be empty")
    deleted = 0
    async with studio.pool().acquire() as conn, conn.transaction():
        for k in keys:
            params: list[object] = []
            match = _key_match(studio, table, base, k, params)
            sql = f"DELETE FROM {studio.relation(table)} AS t WHERE {match}"
            count = await conn.execute(sql, params)
            _one_row(count)
            deleted += count
    return JSONResponse({"deleted": deleted})


# "cannot run inside a transaction block"
_NO_TRANSACTION_BLOCK = "25001"
# Statements that start, end or split a transaction (first token, as in _READ_ONLY_DENIED).
_TX_CONTROL = re.compile(
    r"(?:BEGIN|START|COMMIT|END|ROLLBACK|ABORT|SAVEPOINT|RELEASE|PREPARE)\b", re.IGNORECASE
)
# A procedure call or an anonymous block: either may COMMIT, which only works outside a
# transaction block.
_RUNS_ALONE = re.compile(r"(?:CALL|DO)\b", re.IGNORECASE)
# Commands PostgreSQL refuses inside a transaction (VACUUM, CREATE DATABASE, CREATE INDEX
# CONCURRENTLY, ALTER SYSTEM...). Only these run again on their own after 25001: a query
# whose function raised 25001 had already run part way (nextval() ran twice).
_UTILITY = re.compile(r"(?:VACUUM|CREATE|DROP|ALTER|REINDEX|CLUSTER)\b", re.IGNORECASE)


def _reject_read_only(statements: Sequence[str]) -> None:
    """Refuse a read-only batch that could leave the READ ONLY transaction or act on the server.

    The transaction is one per request, so a ``COMMIT``/``ROLLBACK`` in the middle ended it
    and the rest of the batch ran read-write. ``SET transaction_read_only = off`` did the
    same. Rejecting the statement class is cheaper to reason about than tracking whether the
    transaction is still the one we opened.
    """
    for statement in statements:
        body = statement[first_token(statement) :]
        if (match := _READ_ONLY_DENIED.match(body)) is not None:
            raise StudioError(f"{match.group(0).upper()} is not allowed in read-only mode", 403)
        if (call := _READ_ONLY_DENIED_CALLS.search(body)) is not None:
            raise StudioError(f"{call.group(0)} is not allowed in read-only mode", 403)


_COPY = re.compile(r"COPY\b", re.IGNORECASE)


def _reject_client_copy(statements: Sequence[str]) -> None:
    """Refuse COPY from or to the client: the console has no data to send, and the server
    waited for it for ever."""
    for statement in statements:
        if not _COPY.match(statement, first_token(statement)):
            continue
        depth, prev = 0, ""
        for token in expression_tokens(statement):
            depth += (token == "(") - (token == ")")
            # PostgreSQL takes either word in either direction.
            if depth == 0 and prev in ("from", "to") and token in ("stdin", "stdout"):
                raise StudioError(
                    f"COPY {prev.upper()} {token.upper()} does not work in the SQL console: "
                    "use psql, or COPY with a file on the server"
                )
            prev = token


# F42: a plain query's rows as PostgreSQL's own text, as the grid reads them. The driver's
# Python values failed (a BC date, year 10000, 24:00) or changed (an interval, infinity,
# jsonb digits, a real). to_json gives the names (duplicates kept) and keeps integers and
# booleans JSON; every other value is the column's text from the record's.
_CONSOLE_ROW = (
    "SELECT pg_catalog.to_json(mizzle_row.*)::pg_catalog.text, "
    "pg_catalog.record_out(mizzle_row.*)::pg_catalog.text FROM (\n{}\n) mizzle_row"
)


# INSERT/UPDATE/DELETE/MERGE ... RETURNING cannot be a cursor's query, but can be a
# top-level WITH's: its rows come out as text the same way (the statement always runs to
# its end). A data-modifying WITH gets the main statement as one more WITH query (G14).
_CONSOLE_DML = (
    "WITH mizzle_dml AS (\n{}\n) SELECT pg_catalog.to_json(mizzle_row.*)::pg_catalog.text, "
    "pg_catalog.record_out(mizzle_row.*)::pg_catalog.text FROM mizzle_dml mizzle_row"
)
_DML = re.compile(r"(?i)(insert|update|delete|merge)\b")
_WITH = re.compile(r"(?i)with\b")
# Words, parentheses and what to step over (quotes, dollar quotes, comments) in a WITH. A
# rarer spelling (a nested comment, E'\'') misreads it: the rewrite then fails to plan and
# the statement runs as written.
_WITH_TOKEN = re.compile(
    r"""(?is)'(?:[^']|'')*'|"(?:[^"]|"")*"|(\$(?:[a-z_]\w*)?\$).*?\1|--[^\r\n]*|/\*.*?\*/"""
    r"|[()]|[a-z_][\w$]*"
)
_MAIN = frozenset(("select", "insert", "update", "delete", "merge", "values", "table"))


def _text_query(statement: str) -> str | None:
    """``statement`` as a query whose rows are ``_CONSOLE_ROW``'s, for statements DECLARE
    refuses (DML ... RETURNING, a data-modifying WITH), or None."""
    start = first_token(statement)
    if _DML.match(statement, start):
        return _CONSOLE_DML.format(statement)
    if not _WITH.match(statement, start):
        return None
    depth = 0
    for token in _WITH_TOKEN.finditer(statement, start + 4):
        word = token.group(0)
        depth += (word == "(") - (word == ")")
        if depth == 0 and word.lower() in _MAIN:
            main = token.start()
            return statement[:main] + "," + _CONSOLE_DML.format(statement[main:])[4:]
    return None


def _record_fields(text: str) -> list[str | None]:
    """The fields of a record's text, as in ``(1,"a b",)``. An empty unquoted field is
    NULL; a quoted one doubles its quotes and escapes backslashes."""
    fields: list[str | None] = []
    i, end = 1, len(text) - 1  # inside the parentheses
    while True:
        if i < end and text[i] == '"':
            chunk: list[str] = []
            i += 1
            while text[i] != '"' or text[i + 1] == '"':
                skip = 2 if text[i] == "\\" or text[i] == '"' else 1
                chunk.append(text[i + skip - 1])
                i += skip
            fields.append("".join(chunk))
            i += 1
        else:
            j = text.find(",", i, end)
            j = end if j < 0 else j
            fields.append(text[i:j] or None)
            i = j
        if i >= end:
            return fields
        i += 1


type _Shown = tuple[list[str], list[list[JSON]]]


def _text_rows(rows: list[Row]) -> _Shown:
    """Rows of ``_CONSOLE_ROW``: column names and values."""
    columns: list[str] = []
    shown: list[list[JSON]] = []
    for row_json, record in rows:
        # A long integer stays text: int() refuses more than 4300 digits.
        pairs = cast(
            list[tuple[str, object]],
            json.loads(
                cast(str, row_json),
                object_pairs_hook=list,
                parse_int=lambda s: int(s) if len(s) <= 17 else s,
            ),
        )
        texts = _record_fields(cast(str, record)) if pairs else []
        columns = [name for name, _ in pairs]
        shown.append(
            [
                # JSON only if it reads the same: -0 is 0 to json.loads, ' 5 ' 5 (G15).
                jsonable(value)
                if isinstance(value, bool) or (isinstance(value, int) and str(value) == text)
                else text
                for (_, value), text in zip(pairs, texts, strict=True)
            ]
        )
    return columns, shown


def _decoded(rows: list[Row]) -> _Shown:
    """Rows as the driver decoded them (statements ``_text_query`` cannot wrap: FETCH,
    EXPLAIN, SHOW...)."""
    # By position: a dict would merge two columns with the same name (C9).
    columns = list(cast(_Named, cast(object, rows[0])).keys()) if rows else []
    return columns, [[jsonable(v) for v in r] for r in rows]


@contextmanager
def _undecodable() -> Generator[None]:
    """A value the driver cannot make a Python value of (a BC date, year 10000, 24:00) is
    a clear error, not a 500 (F42)."""
    try:
        yield
    except (ValueError, OverflowError) as exc:
        raise StudioError(
            f"a value in the result cannot be shown ({exc}); select it as ::text"
        ) from exc


async def run_sql(studio: Studio, request: Request) -> Response:
    text = (await _body(request)).get("sql")
    if not isinstance(text, str) or not text.strip():
        raise StudioError("sql must be a non-empty string")
    if studio.sqlite:
        from mizzle.dialects.sqlite.migrations import split_sql

        statements = split_sql(text)
    elif studio.mysql:
        from mizzle.dialects.mysql.text import split_sql as split_mysql

        statements = split_mysql(text)
    else:
        statements = split_statements(text)
    if not statements:
        raise StudioError("sql must be a non-empty string")

    if studio.mysql:
        if studio.read_only and (refused := mysql.refuse_writes(statements)):
            raise StudioError(refused, 403)
    elif studio.read_only:
        _reject_read_only(statements)
    if not (studio.sqlite or studio.mysql):
        _reject_client_copy(statements)

    async def first_rows(conn: Connection, statement: str) -> _Shown:
        """At most MAX_SQL_ROWS + 1 rows, with the statement run to its end. A huge result
        is never loaded whole, whatever its first word (C5, S6).

        A query is a server-side cursor: FETCH keeps the first rows and MOVE runs the rest
        without sending it. A portal stopped after 1001 rows, so a volatile function in a
        SELECT ran for those rows only (S4-4). DECLARE takes plain queries only; anything
        else (INSERT ... RETURNING, a data-modifying WITH, EXPLAIN, FETCH) runs to its end
        on a portal's first fetch."""
        # A new name each time: the driver caches each FETCH with its first result's columns.
        cursor = f"mizzle_studio_{secrets.token_hex(8)}"
        try:
            async with conn.transaction():  # a savepoint: DECLARE may refuse the statement
                query = _CONSOLE_ROW.format(statement)
                await conn.fetch(f"DECLARE {cursor} NO SCROLL CURSOR FOR {query}", [])
        except DatabaseError:
            none: list[Row] = []
            if (wrapped := _text_query(statement)) is not None:
                try:
                    # Planned, not run: only a query refused before it runs (no RETURNING,
                    # MERGE before PostgreSQL 17) runs as written instead (G13).
                    async with conn.transaction():
                        await conn.execute(f"EXPLAIN {wrapped}", [])
                except DatabaseError:
                    pass
                else:
                    async with aclosing(conn.cursor(wrapped, [], MAX_SQL_ROWS + 1)) as batches:
                        return _text_rows(await anext(batches, none))
            with _undecodable():
                async with aclosing(conn.cursor(statement, [], MAX_SQL_ROWS + 1)) as batches:
                    return _decoded(await anext(batches, none))
        rows = await conn.fetch(f"FETCH {MAX_SQL_ROWS + 1} FROM {cursor}", [])
        if len(rows) > MAX_SQL_ROWS:
            # ponytail: MOVE also builds _CONSOLE_ROW's text for rows it skips; split the
            # cursor if a huge console query's run time matters.
            await conn.execute(f"MOVE FORWARD ALL IN {cursor}", [])
        await conn.execute(f"CLOSE {cursor}", [])
        return _text_rows(rows)

    async def statement_rows(conn: Connection, statement: str) -> _Shown:
        if studio.mysql:
            keys, found = await mysql.query(conn, statement, MAX_SQL_ROWS + 1)
            return keys, [[jsonable(v) for v in row] for row in found]
        if studio.sqlite:
            from mizzle.dialects.sqlite.driver import SQLiteConnection

            assert isinstance(conn, SQLiteConnection)
            keys, raw = await conn.studio_query(statement, MAX_SQL_ROWS + 1, studio.read_only)
            return keys, [[jsonable(v) for v in row] for row in raw]
        body = statement[first_token(statement) :]
        if studio.read_only:  # already inside the READ ONLY transaction
            return await first_rows(conn, statement)
        if _TX_CONTROL.match(body) or _RUNS_ALONE.match(body):
            # S4-2: BEGIN/COMMIT/ROLLBACK/SAVEPOINT run as written, never inside a
            # transaction of ours (which committed the rows the user rolled back). S5-5: so
            # do CALL and DO, which may COMMIT themselves (inside a BEGIN of the user's they
            # run in it, as in psql). They return at most one row.
            with _undecodable():
                return _decoded(await conn.fetch(statement, []))
        # A cursor needs a transaction; each statement commits on its own (a savepoint
        # inside a BEGIN of the user's).
        try:
            async with conn.transaction():
                return await first_rows(conn, statement)
        except DatabaseError as exc:
            if exc.sqlstate != _NO_TRANSACTION_BLOCK or not _UTILITY.match(body):
                raise
            # VACUUM, CREATE DATABASE, ...: refused before they started, so running them on
            # their own is safe. They return no rows.
            with _undecodable():
                return _decoded(await conn.fetch(statement, []))

    async def run(conn: Connection) -> list[dict[str, object]]:
        results: list[dict[str, object]] = []
        for statement in statements:
            try:
                columns, rows = await statement_rows(conn, statement)
            except DatabaseError as exc:
                if exc.sql is None or exc.sql == statement:
                    raise
                # S5-7: name the user's statement, not Studio's FETCH or MOVE.
                message = str(exc).removesuffix(f"\nSQL: {exc.sql}")
                raise DatabaseError(message, sql=statement, original=exc.original) from exc
            shown = rows[:MAX_SQL_ROWS]
            results.append(
                {
                    "statement": statement,
                    "columns": columns,
                    "rows": shown,
                    "truncated": len(rows) > MAX_SQL_ROWS,
                    "count": len(shown),
                }
            )
        return results

    try:
        async with studio.pool().acquire() as conn:
            if studio.read_only:
                async with conn.transaction(readonly=True):
                    results = await run(conn)
            else:
                try:
                    results = await run(conn)
                finally:
                    # S4-2: a transaction the batch left open (BEGIN with no COMMIT, or a
                    # failed statement inside it) is rolled back, never committed.
                    if studio.mysql or (
                        not studio.sqlite
                        and any(_TX_CONTROL.match(s[first_token(s) :]) for s in statements)
                    ):
                        await conn.execute("ROLLBACK", [])
                    # S4-3: the batch may have changed the schema.
                    studio.tables = None
    except MizzleError:
        studio.record_history(text, ok=False)
        raise
    studio.record_history(text, ok=True)
    payload: dict[str, object] = {"results": results}
    if len(results) == 1:  # keep the single-statement shape clients already use
        payload.update(results[0])
    return JSONResponse(payload)


async def get_history(studio: Studio, _request: Request) -> Response:
    return JSONResponse({"history": studio.history})


async def clear_history(studio: Studio, _request: Request) -> Response:
    studio.clear_history()
    return JSONResponse({"cleared": True})


async def _current_table(studio: Studio, data: dict[str, object]) -> TableSnap | None:
    """The table an operation changes, from the live snapshot (None if it does not exist)."""
    schema = data.get("schema", "public")
    # The field build_steps uses: a table-level operation names the table in "name", a
    # column one in "table" (where "name" is the column). Mixing them checked one table
    # and dropped another (C8).
    field = "name" if data.get("operation") in ("create_table", "drop_table") else "table"
    name = data.get(field)
    if not isinstance(schema, str) or not isinstance(name, str):
        return None
    # Re-read: steps built from a stale snapshot hid data loss and refused real changes (H18).
    return (await studio.load_snapshot(refresh=True)).get((schema, name))


def _enum_names(studio: Studio) -> frozenset[str]:
    """The enums as a column's type spells them (loaded by ``_current_table``)."""
    return frozenset(studio.enums) | frozenset(
        enum_type(e["schema"], e["name"]) for e in studio.enums.values()
    )


def _configured_schema(studio: Studio, data: Mapping[str, object]) -> None:
    """DDL may only touch the schemas Studio was told to manage.

    ``_schema`` checks the name is a plain identifier, not that it is one of ours, so
    ``information_schema`` used to be created in.
    """
    schema = data.get("schema", "public")
    if not isinstance(schema, str) or schema not in studio.schemas:
        raise StudioError(
            f"schema {schema!r} is outside this Studio's schema filter "
            f"({', '.join(studio.schemas)})",
            403,
        )


async def ddl_preview(studio: Studio, request: Request) -> Response:
    """Generate the SQL for an operation without running it (the review screen)."""
    data = await _body(request)
    data.setdefault("schema", studio.dialect.default_schema)
    _configured_schema(studio, data)
    current = await _current_table(studio, data)
    steps = build_steps(
        studio.dialect, data, current, _enum_names(studio), tables=(studio.tables or {}).values()
    )
    return JSONResponse({"statements": statement_rows(studio.dialect, steps)})


async def ddl_apply(studio: Studio, request: Request) -> Response:
    _writable(studio)
    data = await _body(request)
    data.setdefault("schema", studio.dialect.default_schema)
    _configured_schema(studio, data)
    current = await _current_table(studio, data)
    steps = build_steps(
        studio.dialect, data, current, _enum_names(studio), tables=(studio.tables or {}).values()
    )
    # S8-2: tables are named with their schema ("public"."t", never a "$user" schema's t),
    # and everything else in the DDL (a default's uuid_generate_v4(), a type) resolves
    # through the role's own path, as psql would. Only pg_temp is moved, to the end:
    # unlisted it is searched first, and a temporary type left on this pooled connection
    # must not stand in for a real one. The statement calls only pg_catalog functions.
    statements = studio.dialect.render(steps, qualify=True)
    if studio.sqlite or studio.mysql:
        async with studio.pool().acquire() as conn, migration_lock(conn, studio.dialect, 60):
            live = await studio.dialect.introspect(conn, studio.schemas)
            if (
                current is not None
                and live["tables"].get(key(current["schema"], current["name"])) != current
            ):
                raise StudioError("the schema changed, refresh and try again", 409)
            if studio.mysql and current is not None and data["operation"] == "alter_column":
                column = f" of column {current['name']}.{data['name']}"
                for what in await studio.dialect.skipped_objects(conn, [current["schema"]]):
                    if what.endswith(column):  # MODIFY would take it away
                        raise StudioError(f"mizzle does not keep the {what}: change it with SQL")
            await apply_statements(conn, statements)
        studio.tables = None
        return JSONResponse(
            {"applied": len(statements), "statements": statement_rows(studio.dialect, steps)}
        )
    async with studio.pool().acquire() as conn:
        await conn.execute(
            "SELECT pg_catalog.set_config('search_path', "
            "pg_catalog.concat_ws(', ', "
            "NULLIF(pg_catalog.current_setting('search_path'), ''), 'pg_temp'), "
            "false)",
            [],
        )
        try:
            await apply_statements(conn, statements)
        finally:
            await conn.execute("RESET search_path", [])
    await studio.load_snapshot(refresh=True)
    return JSONResponse(
        {"applied": len(statements), "statements": statement_rows(studio.dialect, steps)}
    )


async def list_saved(studio: Studio, _request: Request) -> Response:
    return JSONResponse({"saved": [{"name": n, "sql": s} for n, s in studio.saved.items()]})


async def put_saved(studio: Studio, request: Request) -> Response:
    _writable(studio)  # S15
    path: dict[str, object] = request.path_params
    name = str(path["name"])
    if not name.strip():  # S15
        raise StudioError("saved query name must not be empty")
    sql = (await _body(request)).get("sql")
    if not isinstance(sql, str) or not sql.strip():
        raise StudioError("sql must be a non-empty string")
    studio.save_query(name, sql)
    return JSONResponse({"name": name}, status_code=201)


async def delete_saved(studio: Studio, request: Request) -> Response:
    _writable(studio)  # S15
    path: dict[str, object] = request.path_params
    name = str(path["name"])
    if not studio.delete_query(name):
        raise StudioError(f"no saved query {name!r}", 404)
    return JSONResponse({"deleted": name})


def _api(
    studio: Studio,
    handler: Callable[[Studio, Request], Awaitable[Response]],
) -> Callable[[Request], Awaitable[Response]]:
    async def wrapped(request: Request) -> Response:
        try:
            return await handler(studio, request)
        except StudioError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)
        except DatabaseError as exc:
            # S9: the driver hides class-22 messages (they quote the value); here the user
            # typed that value, so show the server's message (never its DETAIL).
            # It hides every message of SQLite's.
            if studio.sqlite and exc.original is not None:
                sql = "" if exc.sql is None else f"\nSQL: {exc.sql}"
                return JSONResponse({"error": f"{exc.original}{sql}"}, status_code=400)
            if studio.mysql and exc.original is not None and len(exc.original.args) > 1:
                code, text = cast("tuple[object, object]", exc.original.args[:2])
                sql = f"\nSQL: {exc.sql}" if exc.sql else ""
                return JSONResponse({"error": f"{text} (MySQL error {code}){sql}"}, 400)
            message = getattr(exc.original, "message", None)
            if (exc.sqlstate or "").startswith("22") and isinstance(message, str):
                return JSONResponse({"error": message}, status_code=400)
            return JSONResponse({"error": str(exc)}, status_code=400)
        except MizzleError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RecursionError:  # in the request, or in a value of the database's
            return JSONResponse({"error": "the JSON is nested too deeply"}, status_code=400)

    return wrapped


def _basic_credentials(user: str, password: str) -> bytes:
    return b"Basic " + base64.b64encode(f"{user}:{password}".encode())


def parse_auth(value: str) -> tuple[str, str]:
    """Parse ``USER:PASSWORD`` for HTTP Basic auth. The password may contain ``:``."""
    user, sep, password = value.partition(":")
    if not sep or not user or not password:
        raise MigrationError("--auth must be USER:PASSWORD, with a non-empty user and password")
    return user, password


MIN_TOKEN_LENGTH = 32
MIN_PASSWORD_LENGTH = 12


def resolve_token(explicit: str | None = None) -> str:
    """The bearer token: ``--token``, then ``MIZZLE_STUDIO_TOKEN``, then a random one."""
    if explicit is not None:  # ``--token ''`` is refused by the length check, not replaced
        return explicit
    return os.environ.get("MIZZLE_STUDIO_TOKEN") or secrets.token_urlsafe(32)


def resolve_auth(explicit: str | None = None) -> str | None:
    """``--auth``, then ``MIZZLE_STUDIO_AUTH``.

    The environment form exists so the password need not be in argv, where ``ps`` shows it.
    """
    return explicit or os.environ.get("MIZZLE_STUDIO_AUTH") or None


def check_token_length(token: str) -> None:
    """Refuse a guessable token. It is checked for every bind and alongside ``--auth``: the
    bearer token is accepted whenever it is set, and other users of this machine can reach a
    loopback bind too (B11)."""
    if _strength(token) < MIN_TOKEN_LENGTH:
        raise MigrationError(
            f"a bearer token needs at least {MIN_TOKEN_LENGTH} non-space characters "
            f"(got {_strength(token)}); omit --token / MIZZLE_STUDIO_TOKEN to have one generated"
        )


def _strength(secret: str) -> int:
    """The length that counts: whitespace adds nothing to guess (B75)."""
    return len("".join(secret.split()))


_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _writes_json(request: Request) -> bool:
    """A body must be sent as JSON. Form encodings (``text/plain``, urlencoded, multipart) are
    what a cross-site form can produce, so refusing them removes that surface entirely.

    A request with no body (``DELETE /api/...`` with the name in the path) needs no type.
    """
    if request.method in _SAFE_METHODS:
        return True
    length = request.headers.get("content-length", "")
    has_body = (length.isdigit() and int(length) > 0) or "transfer-encoding" in request.headers
    if not has_body:
        return True
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return content_type == "application/json"


class _Guard(BaseHTTPMiddleware):
    expected: bytes
    allowed_hosts: set[str] | None
    basic: bytes | None
    origins: set[str] | None
    # Recent failures per client address, oldest client first (B7): when, and a digest of
    # the wrong credential.
    _failures: dict[str, list[tuple[float, bytes]]]

    def __init__(
        self,
        app: ASGIApp,
        token: str,
        allowed_hosts: set[str] | None,
        basic_auth: tuple[str, str] | None = None,
        origins: set[str] | None = None,
    ) -> None:
        super().__init__(app)
        self.expected = f"Bearer {token}".encode()
        self.allowed_hosts = allowed_hosts
        self.basic = None if basic_auth is None else _basic_credentials(*basic_auth)
        # The origins a browser request may come from. Loopback serves the UI itself; a
        # remote bind is behind a reverse proxy, whose public origin is passed in. None means
        # "the origin of the Host the request was sent to" (a same-origin request).
        self.origins = origins
        self._failures = {}

    def _retry_after(self, client: str) -> int | None:
        """Seconds until ``client`` may try a wrong credential again, or None if it may now."""
        now = time.monotonic()
        recent = [t for t, _ in self._failures.get(client, ()) if now - t < LOGIN_WINDOW_SECONDS]
        if len(recent) < LOGIN_MAX_FAILURES:
            return None
        return max(1, math.ceil(recent[-LOGIN_MAX_FAILURES] + LOGIN_WINDOW_SECONDS - now))

    def _record_failure(self, client: str, given: bytes) -> None:
        """Count a wrong credential. Only a new guess counts: no credential at all, or the
        same wrong one again, is not guessing. A tab still holding the token of an earlier
        Studio run re-sends it on every reload, and on loopback that locked out the real
        user, who shares the address (B68)."""
        if given.strip() in (b"", b"Bearer", b"Basic"):  # no credential at all (C3)
            return
        now = time.monotonic()
        digest = hashlib.sha256(given).digest()
        # Popped and re-inserted, so the dict stays ordered by each client's latest failure.
        recent = [f for f in self._failures.pop(client, []) if now - f[0] < LOGIN_WINDOW_SECONDS]
        if all(d != digest for _, d in recent):
            recent.append((now, digest))
        self._failures[client] = recent[-LOGIN_MAX_FAILURES:]
        while len(self._failures) > LOGIN_MAX_CLIENTS:
            del self._failures[next(iter(self._failures))]

    def _authorized(self, request: Request) -> bool:
        given = request.headers.get("authorization", "").encode()
        if hmac.compare_digest(given, self.expected):
            return True
        return self.basic is not None and hmac.compare_digest(given, self.basic)

    def _cross_site(self, request: Request) -> bool:
        """Whether this looks like another site driving the browser's cached credentials.

        Browsers attach cached Basic credentials to a cross-site form post, and a
        ``text/plain`` form body parses as JSON, so neither the credentials nor
        ``request.json()`` is proof that our own UI sent the request. ``Origin`` and
        ``Sec-Fetch-Site`` are the signals a page cannot forge.

        Every method is checked, reads included: the UI is same-origin, and a page's
        no-credential requests must not count as failed logins (B35).
        """
        fetch_site = request.headers.get("sec-fetch-site", "")
        if fetch_site in ("cross-site", "same-site"):
            return True
        raw = request.headers.get("origin")
        if raw is None:  # not a browser request (curl, a test client): no CSRF surface
            return False
        if self.origins is None:
            host = request.headers.get("host", "")
            return raw not in (f"http://{host}", f"https://{host}")
        return raw not in self.origins

    @override
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        # The path the router matches. An older Starlette built request.url from the Host
        # header, so "Host: x/y?" gave it another path and skipped the login.
        # It holds the prefix too when the app is mounted below another one.
        api = "/api/" in cast(str, request.scope["path"])
        if (
            self.allowed_hosts is not None
            and request.headers.get("host", "") not in self.allowed_hosts
        ):
            return self._error("forbidden host", 403)
        if api and self._cross_site(request):
            # Before the throttle and the credential check, and not counted as a failure: on a
            # loopback bind every client is 127.0.0.1, so a web page driving the browser could
            # otherwise trip the throttle and lock the real user out (B35).
            return self._error("cross-site request refused", 403)
        if api:
            # The throttle comes before the credential check: if a throttled client's correct
            # guess still got through, the throttle would not slow guessing at all (B34). It
            # is per client address, so only the guessing client waits, not the real user.
            # The client address is the TCP peer. Behind a reverse proxy, FORWARDED_ALLOW_IPS
            # names the proxy and its X-Forwarded-For then gives the real client (B67).
            client = request.client.host if request.client else ""
            if (wait := self._retry_after(client)) is not None:
                return self._error(
                    "too many failed attempts; try again shortly", 429, {"Retry-After": str(wait)}
                )
        if api and not self._authorized(request):
            client = request.client.host if request.client else ""
            self._record_failure(client, request.headers.get("authorization", "").encode())
            headers = {"WWW-Authenticate": 'Basic realm="mizzle studio"'} if self.basic else None
            return self._error("missing or wrong credentials", 401, headers)
        if api and not _writes_json(request):
            return self._error("Content-Type must be application/json", 415)
        response = await call_next(request)
        response.headers.update(_SECURITY_HEADERS)
        return response

    @staticmethod
    def _error(message: str, status: int, headers: dict[str, str] | None = None) -> Response:
        # Error responses go through the same header set: a 401 without them is a hole a
        # browser will happily render.
        response = JSONResponse({"error": message}, status_code=status, headers=headers)
        response.headers.update(_SECURITY_HEADERS)
        return response


async def _not_built(_request: Request) -> Response:
    return HTMLResponse(_NOT_BUILT)


class _NamesConvertor(PathConvertor):
    """A path that may hold any character: ``:path`` has no DOTALL, so a table name with a
    newline was listed but never routed (S5-8)."""

    regex: ClassVar[str] = "(?s:.*)"


register_url_convertor("names", _NamesConvertor())


async def _exact_floats(conn: Connection) -> None:
    """Show all digits of a float, also where a database or role has fewer by default: saving
    the cell unchanged wrote back what the grid showed."""
    await conn.execute("SET extra_float_digits = 1", [])


def create_app(
    *,
    dialect: Dialect,
    url: str,
    schemas: list[str],
    token: str,
    allowed_hosts: set[str] | None,
    read_only: bool = False,
    static_dir: Path = STATIC_DIR,
    state_path: Path | None = None,
    basic_auth: tuple[str, str] | None = None,
    origins: set[str] | None = None,
) -> Starlette:
    if state_path and (state_path.parent.is_symlink() or state_path.parent.is_junction()):
        # As in write_state(): the folder of a project must not lead to files elsewhere.
        log.warning("%s is a link: Studio does not keep its queries there", state_path.parent)
        state_path = None
    studio = Studio(dialect, url, schemas, read_only, state_path=state_path)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncGenerator[None]:
        if read_only and studio.sqlite:
            from mizzle.dialects.sqlite import SQLiteDialect

            assert isinstance(dialect, SQLiteDialect)
            studio.driver = await dialect.connect(
                url, pool_size=1, statement_cache_size=0, readonly=True
            )
        else:
            studio.driver = await dialect.connect(
                url,
                pool_size=4,
                statement_cache_size=100,
                on_connect=None if studio.sqlite or studio.mysql else _exact_floats,
            )
        try:
            if studio.mysql:  # the database of the URL has one name
                async with studio.driver.acquire() as conn:
                    [(current,)] = await conn.fetch("SELECT DATABASE()", [])
                default = dialect.default_schema
                names = [default if s == current else s for s in studio.schemas]
                studio.schemas = list(dict.fromkeys(names))
            if read_only and not studio.sqlite:
                async with studio.driver.acquire() as conn:
                    _refuse_privileged(await _privileged(conn))
            studio.load_state()
            yield
        finally:
            await studio.driver.close()

    tables_path = "/api/tables/{names:names}/rows"
    routes: list[BaseRoute] = [
        Route("/api/meta", _api(studio, meta)),
        Route("/api/tables", _api(studio, tables)),
        Route("/api/schema/relationships", _api(studio, relationships)),
        Route(tables_path, _api(studio, list_rows), methods=["GET"]),
        Route(tables_path, _api(studio, insert_row), methods=["POST"]),
        Route(tables_path, _api(studio, update_row), methods=["PATCH"]),
        Route(tables_path, _api(studio, delete_rows), methods=["DELETE"]),
        Route(
            "/api/tables/{names:names}/export",
            _api(studio, export_rows),
            methods=["GET"],
        ),
        Route("/api/sql", _api(studio, run_sql), methods=["POST"]),
        Route("/api/ddl/preview", _api(studio, ddl_preview), methods=["POST"]),
        Route("/api/ddl/apply", _api(studio, ddl_apply), methods=["POST"]),
        Route("/api/queries/history", _api(studio, get_history), methods=["GET"]),
        Route("/api/queries/history", _api(studio, clear_history), methods=["DELETE"]),
        Route("/api/queries/saved", _api(studio, list_saved), methods=["GET"]),
        # ``:path`` so a saved-query name may contain "/" (it is a user-chosen label, not a
        # path segment); the default converter stopped at the slash and answered 405.
        Route("/api/queries/saved/{name:path}", _api(studio, put_saved), methods=["PUT"]),
        Route("/api/queries/saved/{name:path}", _api(studio, delete_saved), methods=["DELETE"]),
    ]
    if (static_dir / "index.html").exists():
        routes.append(Mount("/", StaticFiles(directory=static_dir, html=True)))
    else:
        routes.append(Route("/", _not_built))
    return Starlette(
        routes=routes,
        lifespan=lifespan,
        middleware=[
            Middleware(
                _Guard,
                token=token,
                allowed_hosts=allowed_hosts,
                basic_auth=basic_auth,
                origins=origins,
            )
        ],
    )


async def _privileged(conn: Connection) -> list[str]:
    """The roles and function grants that give the current user server-side abilities
    (empty when none)."""
    if isinstance(conn, MySQLConnection):
        return await mysql.server_access(conn)
    names: list[str] = []
    for name, superuser, replication in await conn.fetch(_PRIVILEGED_SQL, []):
        suffix = " (superuser)" if superuser else " (replication)" if replication else ""
        names.append(f"{name}{suffix}")
    for (name,) in await conn.fetch(_SERVER_FUNCTIONS_SQL, []):
        names.append(f"EXECUTE on {name}()")
    return names


def _refuse_privileged(names: Sequence[str]) -> None:
    if names:
        raise MigrationError(
            "refusing to start read-only Studio: the database role is, can become or has "
            f"{', '.join(names)}, which can act on the server from inside a read-only "
            "transaction (read files, run programs, signal backends). Connect as a role "
            "without these privileges."
        )


async def privileged_roles(dialect: Dialect, url: str) -> list[str]:
    """``_privileged`` over a short-lived connection, for the CLI's start-up check."""
    driver = await dialect.connect(url, pool_size=1, statement_cache_size=0)
    try:
        async with driver.acquire() as conn:
            return await _privileged(conn)
    finally:
        await driver.close()


def _loopback_hosts(port: int) -> set[str]:
    names = ("127.0.0.1", "localhost", "[::1]")
    # A browser leaves out the default port.
    return {f"{n}:{port}" for n in names} | ({*names} if port == 80 else set())


def _server_origins(host: str, port: int) -> set[str] | None:
    """The origins a same-site browser request can carry.

    Loopback is unambiguous: the UI is served from one of these three. A remote bind sits
    behind a TLS reverse proxy whose public origin the server cannot derive, so
    ``MIZZLE_STUDIO_ORIGIN`` (comma-separated) supplies it; without it a browser request
    carrying an ``Origin`` header must match the ``Host`` it was sent to. Guessing
    ``http://<bind address>`` broke every write behind ``--host 0.0.0.0`` (B72)."""
    if host in {"127.0.0.1", "localhost", "::1"}:
        return {f"http://{name}" for name in _loopback_hosts(port)}
    extra = os.environ.get("MIZZLE_STUDIO_ORIGIN", "")
    origins = {o.strip().rstrip("/") for o in extra.split(",") if o.strip()}
    return origins or None


def serve(
    config: Config,
    *,
    port: int,
    read_only: bool,
    open_browser: bool,
    ui_dir: str | None = None,
    host: str = "127.0.0.1",
    token: str | None = None,
    auth: str | None = None,
) -> None:
    import uvicorn

    from mizzle.studio.assets import ui_path

    auth = resolve_auth(auth)
    basic_auth = parse_auth(auth) if auth else None
    token_value = resolve_token(token)
    loopback = host in {"127.0.0.1", "localhost", "::1"}
    if (
        not loopback
        and token is None
        and not os.environ.get("MIZZLE_STUDIO_TOKEN")
        and not basic_auth
    ):
        raise MigrationError(
            f"refusing to listen on {host} without credentials; pass --auth USER:PASSWORD "
            "or --token (or set MIZZLE_STUDIO_TOKEN / MIZZLE_STUDIO_AUTH)"
        )
    check_token_length(token_value)
    if basic_auth is not None and _strength(basic_auth[1]) < MIN_PASSWORD_LENGTH:
        raise MigrationError(
            f"the --auth / MIZZLE_STUDIO_AUTH password needs at least {MIN_PASSWORD_LENGTH} "
            f"non-space characters (got {_strength(basic_auth[1])})"
        )
    if read_only and config.dialect_name != "sqlite":
        _refuse_privileged(asyncio.run(privileged_roles(config.dialect(), config.url())))
    static_dir = ui_path(ui_dir)  # downloads and verifies the UI on first run
    app = create_app(
        dialect=config.dialect(),
        url=config.url(),
        schemas=config.schema_filter,
        token=token_value,
        # A remote client reaches the server by an address it cannot know, so the Host check
        # only makes sense on loopback (Basic auth covers the difference).
        allowed_hosts=_loopback_hosts(port) if loopback else None,
        # The UI is served from the same origin, so the loopback URLs are the only origins a
        # browser request can legitimately carry. A remote bind is behind a proxy: its
        # origin is unknown here, so it is passed in (see MIZZLE_STUDIO_ORIGIN).
        origins=_server_origins(host, port),
        read_only=read_only,
        static_dir=static_dir,
        state_path=config.root / ".mizzle" / "studio.json",
        basic_auth=basic_auth,
    )
    mode = " (read-only)" if read_only else ""
    netloc = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"  # S12: IPv6 in brackets
    if loopback:
        link = f"http://{netloc if host == '::1' else f'127.0.0.1:{port}'}/#token={token_value}"
        print(f"mizzle studio{mode} running at {link}\nPress Ctrl+C to stop.")
        if open_browser:
            webbrowser.open(link)
    else:
        how = "HTTP Basic" if basic_auth else "the bearer token"
        print(
            f"mizzle studio{mode} listening on {netloc} (authenticate with {how}).\n"
            "Press Ctrl+C to stop."
        )
    # uvicorn trusts X-Forwarded-For from 127.0.0.1 by default, so any local process could
    # pick a fresh address per guess and never be throttled (B67). Only a proxy the user
    # names in FORWARDED_ALLOW_IPS is trusted.
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="warning",
        proxy_headers="FORWARDED_ALLOW_IPS" in os.environ,
    )
