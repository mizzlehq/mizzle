"""MySQL connections, over asyncmy's prepared statements: values never enter SQL text."""

from __future__ import annotations

import asyncio
import datetime as dt
import itertools
import logging
import re
import ssl
import time
from collections import OrderedDict
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Protocol, cast, final
from urllib.parse import parse_qsl, unquote, urlsplit

from mizzle.core.errors import (
    CheckViolation,
    DatabaseError,
    ForeignKeyViolation,
    MizzleError,
    NotNullViolation,
    QueryError,
    QueryTimeout,
    SerializationFailure,
    UniqueViolation,
)
from mizzle.core.errors import ConnectionError as DbConnectionError
from mizzle.core.query.base import Row
from mizzle.dialects.base import (
    Connection,
    CopyFormat,
    CopyOutput,
    IsolationLevel,
    Notification,
    PoolStats,
    Reconnected,
    ResetMode,
)
from mizzle.dialects.pool import ANSWER_TIMEOUT, MAX_QUERIES, Pool, PoolError

log = logging.getLogger("mizzle")

MIN_VERSION: Final = (8, 4)

# What mizzle's SQL is written for, whatever the server's own default is. Without strict mode
# MySQL cuts a value that is too long, and stores 0 for text in a number column.
SQL_MODE: Final = (
    "ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,"
    "ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION,NO_AUTO_VALUE_ON_ZERO"
)
# Text is compared by the rules of the database's tables, also between two parameters.
_SETUP: Final = (
    # A reset connection has the server's character set, which can be another one.
    f"SET NAMES utf8mb4, SESSION sql_mode = '{SQL_MODE}', time_zone = '+00:00', autocommit = 1, "
    # CHAIN starts a transaction after each COMMIT: later writes were rolled back unseen.
    "completion_type = 'NO_CHAIN', "
    "collation_connection = IF(@@character_set_database = 'utf8mb4', "
    "@@collation_database, 'utf8mb4_0900_ai_ci'), "
    # 1.0 / 3 had 5 digits, and GROUP_CONCAT() cut its text after 1024 bytes.
    "div_precision_increment = 20, group_concat_max_len = 4294967295"
)

# With another value, writes were lost (autocommit), or texts and moments were stored wrong.
_OWN_SETTINGS = frozenset(
    (
        *("autocommit", "completion_type", "time_zone"),
        *("character_set_client", "character_set_connection", "character_set_results"),
    )
)

_ISOLATION: dict[IsolationLevel, str] = {
    "read committed": "READ COMMITTED",
    "repeatable read": "REPEATABLE READ",
    "serializable": "SERIALIZABLE",
}

_IN_TRANSACTION = 1  # SERVER_STATUS_IN_TRANS
_RESET_CONNECTION = 0x1F  # COM_RESET_CONNECTION
_UNPREPARABLE = 1295  # "not supported in the prepared statement protocol yet"
_REPREPARE = 1615  # a table changed too often while the statement was prepared again

_CONNECTION_ERRORS = frozenset(
    [
        0,  # asyncmy: not connected
        1040,  # too many connections
        1053,  # server shutdown in progress
        1152,  # aborted connection
        1203,  # too many connections of this user
        1226,  # max_user_connections, or another limit of this user
        1927,  # connection was killed
        2003,  # cannot connect
        2006,  # server has gone away
        2013,  # lost connection during query
        4031,  # disconnected because of inactivity
    ]
)
# Connecting again cannot help: bad credentials, no such database, no usable login method.
_PERMANENT_ERRORS = frozenset([1044, 1045, 1049, 1130, 1251, 1698, 2026, 2059, 2061, 3118])
_VIOLATIONS: dict[int, type[DatabaseError]] = {
    1062: UniqueViolation,
    1586: UniqueViolation,
    1859: UniqueViolation,
    1216: ForeignKeyViolation,
    1217: ForeignKeyViolation,
    1451: ForeignKeyViolation,
    1452: ForeignKeyViolation,
    1048: NotNullViolation,
    1364: NotNullViolation,  # no value for a column without a default
    3819: CheckViolation,
    1205: SerializationFailure,  # a lock wait that took too long
    1213: SerializationFailure,  # a deadlock
}
_NAMED = re.compile(r"(?:for key|for column|Column|Field|CONSTRAINT|constraint) ['`]([^'`]+)['`]")
_FK_TABLE = re.compile(r"fails \(`[^`]*`\.`([^`]+)`")
_QUOTED = re.compile(r"'(?:[^']|'')*'")

_ENDED = (
    "the transaction was already ended inside its block: by a COMMIT or ROLLBACK sent as raw "
    "SQL, by CREATE, ALTER or DROP (MySQL commits before each of them), or by MySQL after a "
    "deadlock"
)
_STREAMING = (
    "a stream() reads from this connection, and MySQL can run nothing else on it until the "
    "stream ends: run the statement outside the transaction, or read the rows first"
)
_STREAM_ENDED = "the stream() ended with its transaction: read its rows inside the block"
_RELEASED = "the connection has been released back to the pool"
# Seconds for the user's on_connect, and for a connection whose caller has gone to open: asyncio
# ends a TLS handshake after 60.
_ON_CONNECT_TIMEOUT = 30.0
_LATE_TIMEOUT = 150.0

# asyncmy sends any other type as its str().
_SENT_AS_IS = (str, bytes, bytearray, int, float, Decimal, dt.date, dt.time, dt.timedelta)


class _Result(Protocol):
    rows: tuple[Row, ...] | None
    affected_rows: int
    insert_id: int | None
    description: tuple[tuple[object, ...], ...] | None


class _Statement(Protocol):
    @property
    def parameter_count(self) -> int: ...
    async def execute(self, args: Sequence[object] = ()) -> _Result: ...
    async def close(self) -> None: ...


class _Cursor(Protocol):
    description: tuple[tuple[object, ...], ...] | None
    rowcount: int

    async def execute(self, query: str) -> int: ...
    async def fetchall(self) -> Sequence[Row]: ...
    async def fetchmany(self, size: int) -> list[Row]: ...
    async def nextset(self) -> object: ...
    async def close(self) -> None: ...


class _Raw(Protocol):
    """What is used of ``asyncmy.Connection``."""

    server_status: int
    _next_seq_id: int
    _client_flag: int
    write_packet: Callable[[bytes], None]

    async def connect(self) -> None: ...
    def _write_bytes(self, data: bytes) -> None: ...
    @property
    def connected(self) -> bool: ...
    @property
    def _stream_broken(self) -> bool: ...
    def thread_id(self) -> int: ...
    def get_server_info(self) -> str: ...
    def close(self) -> None: ...
    async def ensure_closed(self) -> None: ...
    async def query(self, sql: str) -> object: ...
    async def prepare(self, query: str) -> _Statement: ...
    def cursor(self, cursor: object = None) -> _Cursor: ...
    async def _execute_command(self, command: int, sql: bytes) -> None: ...
    async def _read_ok_packet(self) -> object: ...


@dataclass(frozen=True)
class Answer:
    """What one statement gave."""

    rows: Sequence[Row]
    columns: tuple[str, ...]  # empty: it returns no rows
    affected: int
    insert_id: int


def _hidden(message: str) -> str:
    """``message`` without the values the server quotes: "Incorrect integer value: 'x' for
    column 'n' at row 1". A column's or a key's name stays."""

    def quoted(match: re.Match[str]) -> str:
        before = message[: match.start()].rstrip().lower()
        return (
            match[0]
            if before.endswith(("column", "constraint", "key", "field", "variable"))
            else "(value hidden)"
        )

    return _QUOTED.sub(quoted, message)


def _size(values: Sequence[object]) -> int:
    """The bytes of the texts and binary values."""
    return sum(
        [
            len(v) if not isinstance(v, str) or v.isascii() else len(v.encode(errors="replace"))
            for v in values
            if isinstance(v, str | bytes | bytearray)
        ]
    )


def _write_whole_messages(raw: _Raw) -> None:
    """asyncmy ends a message after each full packet, so one with two or more of them (32 MB)
    broke. Its caller passes one packet at a time, and an empty one when the last is full."""

    def write_packet(payload: bytes) -> None:
        number = raw._next_seq_id  # pyright: ignore[reportPrivateUsage]
        raw._write_bytes(len(payload).to_bytes(3, "little") + bytes((number,)))  # pyright: ignore[reportPrivateUsage]
        raw._write_bytes(payload)  # pyright: ignore[reportPrivateUsage]
        raw._next_seq_id = (number + 1) & 0xFF  # pyright: ignore[reportPrivateUsage]

    raw.write_packet = write_packet


def _from_server(exc: Exception) -> bool:
    """The server's own error ends its answer. One that asyncmy raises itself does not."""
    return getattr(exc, "sqlstate", None) is not None


def map_error(exc: Exception, sql: str | None) -> Exception:
    """An asyncmy error as mizzle's own. The message holds no values."""
    from asyncmy import errors

    if isinstance(exc, OSError):
        return DbConnectionError(f"{type(exc).__name__}: {exc}", sql=sql, original=exc)
    if not isinstance(exc, errors.Error):
        return exc
    args = cast(tuple[object, ...], exc.args)
    if isinstance(exc.__cause__, ssl.SSLError):
        refused = DbConnectionError(f"TLS failed: {exc.__cause__}", original=exc)
        refused.retryable = False
        return refused
    code = args[0] if args and isinstance(args[0], int) else -1
    text = str(args[1]) if len(args) > 1 else str(exc)
    if code in _CONNECTION_ERRORS or code in _PERMANENT_ERRORS:
        lost = DbConnectionError(f"MySQL error {code}: {text}", sql=sql, original=exc)
        lost.retryable = code not in _PERMANENT_ERRORS
        return lost
    if code == 3024:  # max_execution_time
        return QueryTimeout(text, sql=sql, original=exc)
    kind = _VIOLATIONS.get(code, DatabaseError)
    state = str(getattr(exc, "sqlstate", "") or "")
    # 23000 for a duplicate key; 22xxx, and HY000 for most wrong values. A SIGNAL (45000) is
    # the user's own text.
    shown = (
        text
        if kind is ForeignKeyViolation or state in ("42000", "42S02", "42S22", "45000")
        else _hidden(text)
    )
    error = kind(f"{shown} (MySQL error {code})", sql=sql, original=exc)
    if named := _NAMED.search(text):
        if kind is UniqueViolation:  # 'users.email', or without the table
            error.table, _, error.constraint = named[1].rpartition(".")
            error.table = error.table or None
        elif kind is NotNullViolation:
            error.column = named[1]
        elif kind in (ForeignKeyViolation, CheckViolation):
            error.constraint = named[1]
    if kind is ForeignKeyViolation and (table := _FK_TABLE.search(text)):
        error.table = table[1]
    return error


def _sent(value: object) -> object:
    """``value`` as asyncmy sends it; a type it does not know was sent as its str()."""
    if value is None or type(value) in (int, str, float, bool, bytes):
        return value
    if isinstance(value, dt.datetime) and value.tzinfo is not None:
        return value.astimezone(dt.UTC).replace(tzinfo=None)  # the session's time zone
    if isinstance(value, memoryview):
        return value.tobytes()
    if isinstance(value, dt.time) and value.tzinfo is not None:
        raise QueryError("MySQL has no time with a time zone")
    if not isinstance(value, _SENT_AS_IS):
        raise QueryError(f"MySQL cannot take a {type(value).__name__} as a parameter")
    return value


def _kind(value: object) -> type | None:
    """The type MySQL gives a parameter; None fits any."""
    if value is None:
        return None
    return next((t for t in _KINDS if isinstance(value, t)), type(value))


# A bool is an int, and a datetime a date: the first that matches counts.
_KINDS: tuple[type, ...] = (str, int, float, Decimal, dt.datetime, dt.date)


@final
class _Prepared:
    """A prepared statement and the types of its values. MySQL keeps the types of the first
    run: with a float first, a later Decimal lost digits, and after a date text was NULL."""

    __slots__ = ("_kinds", "statement")

    def __init__(self, statement: _Statement, values: Sequence[object]) -> None:
        self.statement = statement
        self._kinds = [_kind(v) for v in values]

    def fits(self, values: Sequence[object]) -> bool:
        kinds = self._kinds
        for i, value in enumerate(values):
            kind = _kind(value)
            if kind is not None and kind is not kinds[i]:
                if kinds[i] is not None:
                    return False
                kinds[i] = kind  # it was NULL until now
        return True


@final
class PooledConnection:
    """One connection to the server, for as long as it is open."""

    def __init__(self, raw: _Raw, target: Target, cache: int, timeout: float | None) -> None:
        self.raw = raw
        self.target = target
        self.timeout = timeout
        self.dirty = False
        self.reset_mode: ResetMode = "auto"
        self.on_connect: Callable[[Connection], Awaitable[None]] | None = None
        self.settings: Mapping[str, str] = {}
        self._cache = cache
        self._statements: OrderedDict[str, _Prepared] = OrderedDict()
        self._queries = 0
        self._thread = raw.thread_id()
        self._largest = 2**30  # max_allowed_packet, once the session is prepared
        # A statement was cancelled while the server still ran it.
        self.cancelled = False
        # The rows of an open stream(), and who reads from them or ends them.
        self.stream: _Cursor | None = None
        self.reading = asyncio.Lock()

    # -- for the pool ---------------------------------------------------------------------

    def is_closed(self) -> bool:
        if self.cancelled:
            return False
        # asyncmy says "connected" until it uses a connection that the server has closed.
        return not self.raw.connected or self.raw._stream_broken  # pyright: ignore[reportPrivateUsage]

    def terminate(self) -> None:
        self.cancelled = False
        self.raw.close()

    async def close(self) -> None:
        await self.raw.ensure_closed()

    def worn_out(self) -> bool:
        return self.cancelled or self._queries >= MAX_QUERIES

    def ending(self) -> Awaitable[None] | None:
        return self.target.kill(self._thread) if self.cancelled else None

    async def clean(self) -> None:
        """For the next user."""
        await self.end_stream()
        if self.cancelled:
            raise DbConnectionError("a stream() did not end; its connection was closed")
        if self.in_transaction():
            async with asyncio.timeout(ANSWER_TIMEOUT):
                await self.raw.query("ROLLBACK")
        if self.dirty or self.reset_mode == "always":
            async with asyncio.timeout(ANSWER_TIMEOUT):
                # Drops variables, temporary tables, locks and prepared statements.
                await self.raw._execute_command(_RESET_CONNECTION, b"")  # pyright: ignore[reportPrivateUsage]
                await self.raw._read_ok_packet()  # pyright: ignore[reportPrivateUsage]
                # It keeps the database of a USE.
                database = self.target.place[1].replace("`", "``")
                await self.raw.query(f"USE `{database}`")
            self._statements.clear()
            async with asyncio.timeout(_ON_CONNECT_TIMEOUT):
                await self.prepare_session()
            self.dirty = False

    async def check_version(self) -> None:
        try:
            check_server(self.raw.get_server_info())
        except DbConnectionError:  # ProxySQL greets with a version of its own
            [[version]] = (await self._send_text("SELECT VERSION()")).rows
            check_server(str(version))

    async def prepare_session(self) -> None:
        await self.send(_SETUP, ())
        answer = await self._send_text("SELECT @@max_allowed_packet, CONNECTION_ID()")
        [[largest, thread]] = answer.rows
        self._largest = cast(int, largest)
        self.target.proxied |= thread != self._thread
        for name, value in self.settings.items():
            number = re.fullmatch(r"-?\d{1,18}", value)
            await self.send(f"SET SESSION `{name}` = ?", (int(value) if number else value,))
        if self.on_connect is not None:
            conn = MySQLConnection(self)
            await self.on_connect(conn)
            conn.release()
            self.dirty = False

    # -- statements -----------------------------------------------------------------------

    async def end_stream(self) -> None:
        """The caller left a stream early. MySQL would send all the other rows first, so ask it
        to stop; the transaction goes on. The generator of the stream does this when Python
        closes it, which can be after the end of the transaction."""
        rows = self.stream
        if rows is None:
            return
        try:
            async with asyncio.timeout(ANSWER_TIMEOUT), self.reading:
                if self.stream is not rows:  # another task ended it
                    return
                await self.target.kill(self._thread, "QUERY")
                with suppress(Exception):  # "Query execution was interrupted"
                    await rows.close()
                await self.refresh_status()
                self.stream = None
        except BaseException as exc:
            self.stream = None
            self.cancelled = True
            self.raw.close()
            if not isinstance(exc, Exception):
                raise

    async def free(self, sql: str | None) -> None:
        """Raise if a stream() is open. One that was left early (``break``) is closed by the
        event loop some turns later."""
        for _ in range(10):
            if self.stream is None:
                return
            await asyncio.sleep(0)
            async with self.reading:
                pass
        raise DatabaseError(_STREAMING, sql=sql)

    def in_transaction(self) -> bool:
        return bool(self.raw.server_status & _IN_TRANSACTION)

    async def refresh_status(self) -> None:
        """An error does not tell whether the transaction is still open; this does."""
        if self.raw.connected:
            await self.raw.query("DO 0")

    async def send(self, sql: str, params: Sequence[object]) -> Answer:
        """Run one statement. Whatever stops it halfway closes the connection: the rest of
        the server's answer would be read as the next statement's."""
        from asyncmy import errors

        values = tuple([_sent(v) for v in params])
        # The server would close the connection while the values are still on their way. Each
        # value also has its length and its type in the message, and the statement a header.
        for what, size in (
            ("text", _size((sql,)) + 32),
            ("values", _size(values) + 5 * len(values) + 32),
        ):
            if size <= self._largest:
                continue
            raise DatabaseError(
                f"the {what} of the statement: {size:,} bytes, more than max_allowed_packet "
                f"of the server ({self._largest:,}): send fewer rows at a time, or raise it",
                sql=sql,
            )
        self._queries += 1
        try:
            return await self._send(sql, values)
        except MizzleError:
            raise
        except errors.Error as exc:
            if not _from_server(exc):  # asyncmy lost its place in the answer
                self.raw.close()
            raise
        except asyncio.CancelledError:
            self.cancelled = True
            self.raw.close()
            raise
        except OSError:
            self.raw.close()
            raise
        except Exception as exc:
            self.raw.close()
            raise DatabaseError(
                f"a value could not be sent to MySQL or read from it ({type(exc).__name__}); "
                "the connection was closed",
                sql=sql,
                original=exc,
            ) from None

    async def _send(self, sql: str, values: tuple[object, ...]) -> Answer:
        from asyncmy import errors

        if values and self.target.proxied:
            # ProxySQL gives all its clients one prepared statement for one text, with the types
            # of the first client's values (see _Prepared).
            sql = f"/* {' '.join(k.__name__ if (k := _kind(v)) else '-' for v in values)} */ {sql}"
        again = True
        while True:
            prepared = self._statements.pop(sql, None)
            if prepared is not None and (
                prepared.statement.parameter_count != len(values) or not prepared.fits(values)
            ):
                await prepared.statement.close()
                prepared = None
            if prepared is None:
                try:
                    statement = await self.raw.prepare(sql)
                except errors.Error as exc:
                    if exc.args[0] != _UNPREPARABLE or values:
                        raise
                    return await self._send_text(sql)  # SAVEPOINT, LOCK TABLES, ...
                if statement.parameter_count != len(values):
                    await statement.close()
                    raise DatabaseError(
                        f"the statement has {statement.parameter_count} parameters, and "
                        f"{len(values)} values were given",
                        sql=sql,
                    )
                prepared = _Prepared(statement, values)
            statement = prepared.statement
            try:
                result = await statement.execute(values)
            except errors.Error as exc:
                if self.raw.connected and _from_server(exc):
                    await statement.close()
                if exc.args[0] == _REPREPARE and again:  # it did not run
                    again = False
                    continue
                raise
            if self._cache:
                self._statements[sql] = prepared
                if len(self._statements) > self._cache:
                    await self._statements.popitem(last=False)[1].statement.close()
            else:
                await statement.close()
            columns = tuple(str(c[0]) for c in result.description or ())
            rows = result.rows or ()
            affected = len(rows) if columns else result.affected_rows
            return Answer(rows, columns, affected, result.insert_id or 0)

    async def _send_text(self, sql: str) -> Answer:
        cursor = self.raw.cursor()
        affected = await cursor.execute(sql)
        if not cursor.description:
            return Answer((), (), affected, 0)
        rows = await cursor.fetchall()
        return Answer(rows, tuple(str(c[0]) for c in cursor.description), len(rows), 0)

    async def command(self, sql: str) -> None:
        """A statement that needs no work (SAVEPOINT, ROLLBACK): it has ``ANSWER_TIMEOUT``.
        Closing the connection rolls back too."""
        try:
            async with asyncio.timeout(ANSWER_TIMEOUT):
                await self.raw.query(sql)
        except BaseException as exc:
            from asyncmy import errors

            if not isinstance(exc, errors.Error):
                self.raw.close()
            if isinstance(exc, TimeoutError):
                raise DbConnectionError(
                    f"the server did not answer within {ANSWER_TIMEOUT:g}s; the connection "
                    "was closed",
                    sql=sql,
                ) from None
            raise


@final
class MySQLConnection:
    """A connection for as long as one user has it."""

    def __init__(self, conn: PooledConnection) -> None:
        self._pooled: PooledConnection | None = conn
        self._depth = 0
        self._savepoints: Iterator[int] = itertools.count(1)

    def release(self) -> None:
        """A handle kept after its block must not reach the next user's connection."""
        self._pooled = None

    @property
    def _conn(self) -> PooledConnection:
        if self._pooled is None:
            raise DatabaseError(_RELEASED)
        return self._pooled

    async def run(
        self, sql: str, params: Sequence[object], timeout: float | None, session_safe: bool
    ) -> Answer:
        conn = self._conn
        if conn.stream is not None:
            await conn.free(sql)
        if conn.cancelled:
            raise self._closed(sql)
        if self._depth and conn.raw.connected and not conn.in_transaction():
            raise DatabaseError(_ENDED, sql=sql)
        if not session_safe:
            conn.dirty = True
        return await self._timed(sql, params, timeout)

    async def _timed(self, sql: str, params: Sequence[object], timeout: float | None) -> Answer:
        conn = self._conn
        limit = asyncio.timeout(conn.timeout if timeout is None else timeout)
        try:
            async with limit:
                return await conn.send(sql, params)
        except TimeoutError as exc:
            if not limit.expired():
                raise map_error(exc, sql) from None
            raise QueryTimeout("query timed out", sql=sql, original=exc) from None
        except (MizzleError, asyncio.CancelledError):
            raise
        except Exception as exc:
            if self._depth:
                with suppress(Exception):
                    await conn.refresh_status()
            raise map_error(exc, sql) from None

    @staticmethod
    def _closed(sql: str | None) -> DbConnectionError:
        error = DbConnectionError(
            "a statement on this connection was cancelled or timed out, so the connection was "
            "closed and its transaction rolled back",
            sql=sql,
        )
        error.lost = False  # the pool's other connections are fine
        return error

    async def fetch(
        self,
        sql: str,
        params: Sequence[object],
        timeout: float | None = None,
        *,
        session_safe: bool = False,
    ) -> list[Row]:
        return list((await self.run(sql, params, timeout, session_safe)).rows)

    async def fetch_dicts(
        self, sql: str, params: Sequence[object], timeout: float | None = None
    ) -> list[dict[str, object]]:
        answer = await self.run(sql, params, timeout, False)
        return [dict(zip(answer.columns, row, strict=True)) for row in answer.rows]

    async def execute(
        self,
        sql: str,
        params: Sequence[object],
        timeout: float | None = None,
        *,
        session_safe: bool = False,
    ) -> int:
        return (await self.run(sql, params, timeout, session_safe)).affected

    async def executemany(
        self, sql: str, params: Sequence[Sequence[object]], timeout: float | None = None
    ) -> int:
        async with self.transaction():
            for values in params:
                await self.run(sql, values, timeout, False)
        return len(params)

    @asynccontextmanager
    async def transaction(
        self,
        isolation: IsolationLevel | None = None,
        readonly: bool = False,
        timeout: float | None = None,
    ) -> AsyncGenerator[None]:
        conn = self._conn
        await conn.free(None)
        nested = self._depth > 0
        name = f"mizzle_sp_{next(self._savepoints)}"
        if nested:
            if not conn.in_transaction():
                raise self._closed("SAVEPOINT") if conn.cancelled else DatabaseError(_ENDED)
            await self._command(f"SAVEPOINT {name}")
        else:
            before = conn.dirty
            if isolation is not None:  # until it starts, the next transaction would have it
                conn.dirty = True
                await self._command(f"SET TRANSACTION ISOLATION LEVEL {_ISOLATION[isolation]}")
            await self._command("START TRANSACTION" + (" READ ONLY" if readonly else ""))
            conn.dirty = before
        self._depth += 1
        try:
            yield
        except BaseException as exc:
            self._depth -= 1
            await self._undo(name if nested else None, exc)
            raise
        self._depth -= 1
        await conn.end_stream()
        end = f"RELEASE SAVEPOINT {name}" if nested else "COMMIT"
        if conn.cancelled:
            raise self._closed(end)
        if conn.raw.connected and not conn.in_transaction():
            raise DatabaseError(_ENDED, sql=end)  # a COMMIT here would report success
        if nested:
            await self._command(end)
        else:  # it writes, so it may take as long as a statement
            await self._timed(end, (), timeout)

    async def _undo(self, savepoint: str | None, exc: BaseException) -> None:
        """Roll back after ``exc``, which is what the caller sees: a problem here is a note."""
        conn = self._conn
        await conn.end_stream()
        if not conn.raw.connected:
            return  # the server rolls back
        if not conn.in_transaction():
            exc.add_note(_ENDED)
            return
        try:
            if savepoint is None:
                await self._command("ROLLBACK")
            else:
                await self._command(f"ROLLBACK TO SAVEPOINT {savepoint}")
                await self._command(f"RELEASE SAVEPOINT {savepoint}")
        except Exception as failed:
            conn.raw.close()
            exc.add_note(f"the rollback also failed: {failed}")

    async def _command(self, sql: str) -> None:
        try:
            await self._conn.command(sql)
        except MizzleError:
            raise
        except Exception as exc:
            raise map_error(exc, sql) from None

    async def cursor(
        self,
        sql: str,
        params: Sequence[object],
        batch_size: int,
        timeout: float | None = None,
        *,
        session_safe: bool = False,
        names: list[str] | None = None,
    ) -> AsyncGenerator[list[Row]]:
        """Rows as they arrive; the names of their columns go into ``names``. asyncmy can only
        do so for a statement sent as text, so the values go into session variables first, as
        parameters of a SET."""
        from asyncmy.cursors import SSCursor

        text = sql
        if params:
            variables = [f"@mizzle_{i}" for i in range(1, len(params) + 1)]
            pairs = ", ".join(f"{name} = ?" for name in variables)
            # Not session_safe, whatever the query is: the pool must reset the connection, or
            # the next user could read these values.
            await self.run(f"SET @mizzle_sql = ?, {pairs}", (sql, *params), timeout, False)
            await self._command("PREPARE mizzle_stream FROM @mizzle_sql")
            text = f"EXECUTE mizzle_stream USING {', '.join(variables)}"
        conn = self._conn
        await conn.free(sql)
        if self._depth and conn.raw.connected and not conn.in_transaction():
            raise DatabaseError(_ENDED, sql=sql)
        if not session_safe:
            conn.dirty = True
        seconds = conn.timeout if timeout is None else timeout
        rows = conn.raw.cursor(SSCursor)
        conn.stream, done = rows, False
        try:
            async with conn.reading, asyncio.timeout(seconds):
                await rows.execute(text)
            if names is not None:
                names += [str(c[0]) for c in rows.description or ()]
            while True:
                async with conn.reading:
                    if conn.stream is not rows:
                        raise DatabaseError(_STREAM_ENDED, sql=sql)
                    async with asyncio.timeout(seconds):
                        batch = await rows.fetchmany(batch_size) if rows.description else []
                if not batch:
                    break
                yield batch
            # A CALL has more results. An error in one was reported for the next statement.
            async with conn.reading, asyncio.timeout(seconds):
                while conn.stream is rows and await rows.nextset():
                    pass
            done = True
        except TimeoutError as exc:
            conn.cancelled = True
            raise QueryTimeout("query timed out", sql=sql, original=exc) from None
        except asyncio.CancelledError:
            if conn.stream is rows:  # else the connection has another user
                conn.cancelled = True
            raise
        except MizzleError:
            raise
        except Exception as exc:
            done = True  # the server's error ends the rows
            from asyncmy import errors

            if not isinstance(exc, errors.Error):
                conn.raw.close()
            raise map_error(exc, sql) from None
        finally:
            if conn.stream is rows:
                if conn.cancelled:
                    conn.raw.close()
                if conn.cancelled or done:
                    conn.stream = None
                else:
                    await conn.end_stream()

    async def copy_records(
        self,
        table: str,
        schema: str | None,
        columns: Sequence[str],
        records: Iterable[Sequence[object]],
        timeout: float | None = None,
    ) -> int:
        del table, schema, columns, records, timeout
        raise QueryError("MySQL does not support COPY; use insert_many()")

    async def copy_out(
        self,
        sql: str,
        params: Sequence[object],
        output: CopyOutput,
        format: CopyFormat,
        header: bool,
        timeout: float | None = None,
        *,
        session_safe: bool = False,
    ) -> int:
        del sql, params, output, format, header, timeout, session_safe
        raise QueryError("MySQL does not support COPY; use stream()")


_TLS_MODES = ("DISABLED", "PREFERRED", "REQUIRED", "VERIFY_CA", "VERIFY_IDENTITY")
_OPTIONS = ("ssl-mode", "ssl-ca", "ssl-cert", "ssl-key", "socket")


def _bad_url(detail: str) -> DbConnectionError:
    error = DbConnectionError(f"the database URL is malformed: {detail}")
    error.retryable = False
    return error


@final
class Target:
    """Where to connect, read from a URL. No error shows the URL: it may hold a password."""

    def __init__(self, url: str, connect_timeout: float) -> None:
        try:
            parts = urlsplit(url)
            host, port = parts.hostname, parts.port
            options = (
                dict(parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True))
                if parts.query
                else {}
            )
        except ValueError:
            raise _bad_url(
                "use mysql://user:password@host:port/database, and percent-encode special "
                "characters in the user name and password"
            ) from None
        if parts.fragment:
            raise _bad_url("percent-encode # in the user name and password")
        for option in options:
            if option not in _OPTIONS:
                raise _bad_url(f"unknown option {option!r}; mizzle knows {', '.join(_OPTIONS)}")
        database = unquote(parts.path[1:])
        if not database or "/" in database:
            raise _bad_url("it needs one database name: mysql://user:password@host/database")
        self.mode = options.get("ssl-mode", "PREFERRED").upper().replace("-", "_")
        if self.mode not in _TLS_MODES:
            raise _bad_url(f"ssl-mode is one of {', '.join(_TLS_MODES)}")
        if options.get("ssl-ca") and "ssl-mode" not in options:
            self.mode = "VERIFY_CA"  # as the mysql client does
        self.timeout = connect_timeout
        where = options.get("socket") or f"{host or 'localhost'}:{port or 3306}"
        self.place: tuple[str, str] = where, database  # without the user and password
        self._arguments: dict[str, object] = {
            "host": host or "localhost",
            "port": port or 3306,
            "user": unquote(parts.username or "") or None,
            "password": unquote(parts.password or "").encode(),
            "db": database,
            "unix_socket": options.get("socket"),
            "connect_timeout": _LATE_TIMEOUT,
            "autocommit": None,
            "charset": "utf8mb4",
        }
        self.proxied = False  # the server knows a connection under another number
        self._opening: set[asyncio.Task[_Raw]] = set()
        self._tls = None if options.get("socket") else self._context(options)

    def _context(self, options: Mapping[str, str]) -> ssl.SSLContext | None:
        if self.mode == "DISABLED":
            return None
        try:
            context = ssl.create_default_context(cafile=options.get("ssl-ca") or None)
            if cert := options.get("ssl-cert"):
                context.load_cert_chain(cert, options.get("ssl-key") or None)
        except OSError as exc:  # also ssl.SSLError
            raise _bad_url(f"cannot read a TLS certificate ({type(exc).__name__})") from None
        context.check_hostname = self.mode == "VERIFY_IDENTITY"
        if not self.mode.startswith("VERIFY"):
            context.verify_mode = ssl.CERT_NONE
        return context

    async def open(self) -> _Raw:
        """A new connection, without its session settings."""
        try:
            from asyncmy import errors
            from asyncmy.connection import Connection as Link
            from asyncmy.constants import CLIENT
        except ImportError:
            raise MizzleError('MySQL needs a driver: pip install "mizzle[mysql]"') from None

        async def start(tls: ssl.SSLContext | None) -> _Raw:
            # FOUND_ROWS: an UPDATE counts the rows it matched, not only those it changed.
            link = Link(  # type: ignore[no-untyped-call]
                **self._arguments,  # pyright: ignore[reportArgumentType]
                ssl=tls,
                client_flag=CLIENT.FOUND_ROWS,
            )
            raw = cast(_Raw, cast(object, link))
            # asyncmy lets one text hold many statements. Studio's read-only console sees one
            # SELECT in "SELECT /*!80000 '*/ ' */ ; COMMIT; DELETE ...; SELECT ' '".
            raw._client_flag &= ~CLIENT.MULTI_STATEMENTS  # pyright: ignore[reportPrivateUsage]
            await raw.connect()
            _write_whole_messages(raw)
            return raw

        async def connect() -> _Raw:
            try:
                return await start(self._tls)
            except errors.OperationalError as exc:
                if exc.args[0] != 2026 or self.mode != "PREFERRED":
                    raise
                return await start(None)  # the server has no TLS

        # In a task of its own: asyncmy closes a socket that asyncio still uses when it is
        # cancelled in a TLS handshake, and later connections with the same number then fail.
        opening = asyncio.create_task(connect())
        self._opening.add(opening)
        opening.add_done_callback(self._opening.discard)
        try:
            async with asyncio.timeout(self.timeout):
                return await asyncio.shield(opening)
        except (TimeoutError, asyncio.CancelledError) as exc:
            late = asyncio.get_running_loop().call_later(_LATE_TIMEOUT, opening.cancel)

            def close(task: asyncio.Task[_Raw]) -> None:
                late.cancel()
                if not task.cancelled() and task.exception() is None:
                    task.result().close()

            opening.add_done_callback(close)
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise DbConnectionError(
                f"could not connect within {self.timeout:g}s (connect_timeout)"
            ) from None
        except Exception as exc:
            raise map_error(exc, None) from None

    async def kill(self, thread: int, what: str = "CONNECTION") -> None:
        """End what the server still runs for a client that has gone: it would run on, and
        commit."""
        raw = await self.open()
        try:
            await raw.query(f"KILL {what} {thread}")
        finally:
            raw.close()


def check_server(version: str) -> None:
    number = re.match(r"(\d+)\.(\d+)", version)
    mariadb = "mariadb" in version.lower()
    if number and not mariadb and (int(number[1]), int(number[2])) >= MIN_VERSION:
        return
    needs = f"mizzle needs MySQL {MIN_VERSION[0]}.{MIN_VERSION[1]} or newer"
    error = DbConnectionError(
        "mizzle does not support MariaDB yet" if mariadb else f"{needs}; the server is {version}"
    )
    error.retryable = False
    raise error


@final
class _Acquire:
    """``async with driver.acquire() as conn``."""

    __slots__ = ("_conn", "_driver", "_generation", "_wrapper")

    def __init__(self, driver: MySQLDriver) -> None:
        self._driver = driver
        self._conn: PooledConnection | None = None
        self._generation = 0
        self._wrapper: MySQLConnection | None = None

    async def __aenter__(self) -> MySQLConnection:
        start = time.perf_counter()
        pool = self._driver.pool
        taken = pool.take()
        if taken is None:
            limit = asyncio.timeout(self._driver.acquire_timeout)
            try:
                async with limit:
                    taken = await pool.acquire(None)
            except TimeoutError:
                if not limit.expired():
                    raise
                error = DbConnectionError(
                    f"could not get a connection in time: all {pool.max_size} pooled "
                    "connections stayed busy, or the server did not answer; raise pool_size, "
                    "acquire_timeout or connect_timeout"
                )
                error.lost = False
                raise error from None
            except DbConnectionError as failed:
                failed.lost = False  # the pooled connections are fine
                raise
            except PoolError as exc:
                error = DbConnectionError(f"could not acquire a connection: {exc}")
                error.lost = False
                raise error from exc
        self._conn, self._generation = taken
        self._driver.last_acquire_ms = (time.perf_counter() - start) * 1000
        self._wrapper = MySQLConnection(self._conn)
        return self._wrapper

    async def __aexit__(self, *exc_info: object) -> None:
        if self._conn is None or self._wrapper is None:
            return
        conn, self._conn = self._conn, None
        self._wrapper.release()
        closed = conn.is_closed()
        try:
            await self._driver.pool.release(conn, self._generation)
        except Exception:
            # The statement itself finished: raising here would make it look failed.
            level = logging.DEBUG if closed else logging.WARNING
            log.log(level, "mizzle: could not return a connection to the pool", exc_info=True)


@final
class MySQLDriver:
    def __init__(self, pool: Pool[PooledConnection], acquire_timeout: float | None) -> None:
        self.pool = pool
        self.acquire_timeout = acquire_timeout
        self.last_acquire_ms = 0.0

    @classmethod
    async def connect(
        cls,
        url: str,
        *,
        pool_size: int = 10,
        statement_cache_size: int = 100,
        pool_min_size: int = 1,
        max_idle: float = 300.0,
        query_timeout: float | None = None,
        reset_connections: ResetMode = "auto",
        on_connect: Callable[[Connection], Awaitable[None]] | None = None,
        server_settings: Mapping[str, str] | None = None,
        connect_timeout: float = 10.0,
        acquire_timeout: float | None = 30.0,
    ) -> MySQLDriver:
        target = Target(url, connect_timeout)
        settings = dict(server_settings or {})
        for name, value in settings.items():
            if not re.fullmatch(r"\w+", name):
                raise QueryError(f"server_settings: {name!r} is not the name of a variable")
            if name.lower() in _OWN_SETTINGS:
                raise QueryError(f"server_settings: mizzle sets {name} itself")
            number = name.lower() == "sql_mode" and value.strip().isdecimal()
            if number or "NO_BACKSLASH_ESCAPES" in value.upper():
                raise QueryError(
                    "server_settings: mizzle's SQL needs a sql_mode in words and without "
                    "NO_BACKSLASH_ESCAPES: like() and texts with a backslash would mean "
                    "something else"
                )

        async def open_pooled() -> PooledConnection:
            conn = PooledConnection(
                await target.open(), target, statement_cache_size, query_timeout
            )
            try:
                conn.reset_mode = reset_connections
                conn.on_connect = on_connect
                conn.settings = settings
                async with asyncio.timeout(_ON_CONNECT_TIMEOUT):
                    await conn.check_version()
                    await conn.prepare_session()
            except TimeoutError:
                conn.terminate()
                raise DbConnectionError("the on_connect hook did not finish within 30s") from None
            except BaseException as exc:
                conn.terminate()
                if isinstance(exc, Exception):
                    raise map_error(exc, None) from None
                raise
            return conn

        pool = Pool(
            open_pooled,
            PooledConnection.clean,
            min_size=pool_min_size,
            max_size=pool_size,
            max_idle=max_idle,
        )
        await pool.start()
        return cls(pool, acquire_timeout)

    def acquire(self) -> _Acquire:
        return _Acquire(self)

    def stats(self) -> PoolStats:
        size, idle = self.pool.size(), self.pool.idle_size()
        return PoolStats(
            size=size,
            idle=idle,
            in_use=size - idle,
            max_size=self.pool.max_size,
            min_size=self.pool.min_size,
            wait_ms=self.last_acquire_ms,
        )

    def check_loop(self) -> None:
        try:
            self.pool.check_loop()
        except PoolError as exc:
            raise DbConnectionError(f"could not close the pool: {exc}") from exc

    async def close(self) -> None:
        try:
            await self.pool.close()
        except PoolError as exc:
            raise DbConnectionError(f"could not close the pool: {exc}") from exc

    async def expire_connections(self) -> None:
        self.pool.expire()

    def listen[T](
        self,
        channels: Sequence[str],
        decode: Callable[[str], T],
        *,
        url: str | None = None,
        max_queue: int = 10_000,
        keepalive: float = 30.0,
    ) -> AbstractAsyncContextManager[AsyncIterator[Notification[T] | Reconnected]]:
        del channels, decode, url, max_queue, keepalive
        raise QueryError("MySQL does not support LISTEN")
