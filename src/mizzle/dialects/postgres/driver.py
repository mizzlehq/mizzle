"""asyncpg-backed driver: pool, connections, transactions, and error mapping."""

from __future__ import annotations

import asyncio
import collections
import datetime as dt
import itertools
import json
import logging
import math
import os
import re
import time
import uuid
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
    Set,
    ValuesView,
)
from contextlib import asynccontextmanager, suppress
from decimal import Decimal
from functools import partial
from numbers import Integral, Real
from traceback import walk_tb
from typing import BinaryIO, NamedTuple, Self, cast, final, override
from urllib.parse import parse_qsl, unquote, unquote_plus, urlsplit

import asyncpg
from asyncpg import exceptions as pg
from asyncpg.prepared_stmt import PreparedStatement
from asyncpg.protocol import NO_TIMEOUT

from mizzle.core.errors import (
    CheckViolation,
    DatabaseError,
    ForeignKeyViolation,
    ListenerOverflow,
    MizzleError,
    NotNullViolation,
    QueryError,
    QueryTimeout,
    SerializationFailure,
    UniqueViolation,
)
from mizzle.core.errors import ConnectionError as DbConnectionError
from mizzle.core.query.base import Row
from mizzle.core.query.relational import TIME_24, UNREADABLE
from mizzle.dialects.base import (
    CopyFormat,
    CopyOutput,
    IsolationLevel,
    Notification,
    PoolStats,
    Reconnected,
    ResetMode,
)
from mizzle.dialects.pool import ANSWER_TIMEOUT, CANCEL_WAIT, MAX_QUERIES, Pool, PoolError
from mizzle.dialects.postgres.types import encode_json, timetz_seconds

log = logging.getLogger("mizzle")

# Also the check that a level is valid: it is written into the BEGIN statement.
_ISOLATION: dict[IsolationLevel, str] = {
    "read committed": "READ COMMITTED",
    "repeatable read": "REPEATABLE READ",
    "serializable": "SERIALIZABLE",
}


def map_error(exc: BaseException, sql: str, server: int | None = None) -> MizzleError | None:
    """Translate an asyncpg error. The message never includes ``exc.detail``, which can
    contain row values (e.g. "Key (email)=(a@b.c) already exists")."""
    error = _map_error(exc, sql, server)
    if isinstance(exc, asyncpg.PostgresError) and isinstance(error, DatabaseError):
        # Whatever the server names: an exclusion violation, a RAISE ... USING too.
        error.constraint = exc.constraint_name
        error.table = exc.table_name
        error.column = exc.column_name
    return error


def _map_error(exc: BaseException, sql: str, server: int | None) -> MizzleError | None:
    match exc:
        case pg.UniqueViolationError():
            return UniqueViolation(exc.message, sql=sql, original=exc)
        case pg.ForeignKeyViolationError() | pg.RestrictViolationError():
            return ForeignKeyViolation(exc.message, sql=sql, original=exc)
        case pg.NotNullViolationError():
            return NotNullViolation(exc.message, sql=sql, original=exc)
        case pg.CheckViolationError():
            return CheckViolation(exc.message, sql=sql, original=exc)
        case pg.SerializationError() | pg.DeadlockDetectedError():
            return SerializationFailure(exc.message, sql=sql, original=exc)
        case pg.QueryCanceledError() if "timeout" in exc.message:  # statement_timeout
            return QueryTimeout(exc.message, sql=sql, original=exc)
        case pg.QueryCanceledError():  # pg_cancel_backend or a client cancel: not a timeout
            return DatabaseError(exc.message, sql=sql, original=exc)
        case TimeoutError():  # client-side timeout; asyncpg cancels the statement
            return QueryTimeout("query timed out", sql=sql, original=exc)
        case pg.PostgresConnectionError() | pg.ConnectionDoesNotExistError() if any(
            reason in str(exc) for reason in _TIMEOUT_ENDED_SESSION
        ):
            # Not a lost connection: a retry is ended the same way, and the pool is fine (F32).
            return QueryTimeout(str(exc), sql=sql, original=exc)
        case pg.PostgresConnectionError() | pg.ConnectionDoesNotExistError() | OSError():
            return DbConnectionError(f"{type(exc).__name__}: {exc}", sql=sql, original=exc)
        case asyncpg.InterfaceError() | pg.InternalClientError() if _connection_broken(exc):
            # "connection is closed", or a connection the server closed mid-operation
            # ("cannot switch to state ...; another operation is in progress").
            return DbConnectionError(f"{type(exc).__name__}: {exc}", sql=sql, original=exc)
        case asyncpg.InterfaceError() | pg.InternalClientError():
            # Misuse such as a wrong number of arguments: not a lost connection, so the pool
            # is kept and reads are not retried. These messages hold no values.
            return DatabaseError(f"{type(exc).__name__}: {exc}", sql=sql, original=exc)
        case pg.PostgresSyntaxError() if needs := _needs_newer_server(exc.message, sql, server):
            return DatabaseError(f"{needs} ({exc.message})", sql=sql, original=exc)
        case asyncpg.PostgresError() if not exc.message:
            # Raised client-side by asyncpg while encoding params; its text includes the value.
            message = (
                f"{type(exc).__name__}: a query parameter has the wrong type or cannot be "
                "encoded (value hidden)"
            )
            cause = exc.__cause__
            # These name types, not values: "Object of type set is not JSON serializable" (Q6-6).
            if isinstance(cause, TypeError | FractionError):
                message += f": {cause}"
            return DatabaseError(message, sql=sql, original=exc)
        case asyncpg.PostgresError() if (exc.sqlstate or "").startswith("22"):
            # SQLSTATE class 22 (data exception) messages quote the bad value, e.g.
            # 'invalid input value for enum role: "x"'. The full text stays on .original.
            message = (
                f"{type(exc).__name__} (SQLSTATE {exc.sqlstate}): invalid value (value hidden)"
            )
            return DatabaseError(message, sql=sql, original=exc)
        case asyncpg.PostgresError():
            return DatabaseError(exc.message, sql=sql, original=exc)
        case ValueError() | OverflowError() if _decoding(exc):
            # A value PostgreSQL holds and Python cannot: 24:00:00, a BC date, a year past
            # 9999, a huge interval (G04, H37). Messages such as "year 10000 is out of
            # range" quote the value.
            time_24 = str(exc).startswith("hour must be in 0..23")
            return DatabaseError(TIME_24 if time_24 else UNREADABLE, sql=sql, original=exc)
        case _:
            return None


# transaction_timeout (PostgreSQL 17) and idle_in_transaction_session_timeout end the
# session. idle_session_timeout is not here: it ends an idle session, so a retry works.
_TIMEOUT_ENDED_SESSION = (
    "terminating connection due to transaction timeout",
    "terminating connection due to idle-in-transaction timeout",
)

_MERGE = r"^\s*(?:WITH\b.*?\b)?MERGE\s+INTO\b"
_BY_SOURCE = r"\bNOT\s+MATCHED\s+BY\s+SOURCE\b"
# SQL that older servers reject as a syntax error: (word they stop at, feature, version,
# the shape the SQL must have, so the word is not matched in an unrelated statement).
_NEWER_SYNTAX = tuple(
    (word, feature, version, re.compile(shape, re.IGNORECASE | re.DOTALL))
    for word, feature, version, shape in (
        ("EXPRESSION", "ALTER COLUMN ... SET EXPRESSION", 17, r"\bSET\s+EXPRESSION\b"),
        ("VIRTUAL", "VIRTUAL generated columns", 18, r"\bVIRTUAL\b"),
        ("MERGE", "MERGE", 15, _MERGE),
        ("RETURNING", "MERGE ... RETURNING", 17, _MERGE),
        ("SOURCE", "MERGE ... WHEN NOT MATCHED BY SOURCE", 17, _BY_SOURCE),
        # PG15/16 stop one word earlier, at BY (B12).
        ("BY", "MERGE ... WHEN NOT MATCHED BY SOURCE", 17, _BY_SOURCE),
        (
            "NULLS",
            "a unique constraint or index with NULLS NOT DISTINCT",
            15,
            r"\bNULLS\s+NOT\s+DISTINCT\b",
        ),
    )
)


def _needs_newer_server(message: str, sql: str, server: int | None = None) -> str | None:
    """Name the feature an older server lacks. Never on a server new enough for it: there
    the syntax error is a real one (B44)."""
    near = message.upper()  # the server quotes the word as it was written
    for word, feature, version, shape in _NEWER_SYNTAX:
        if server is not None and server >= version:
            continue
        if f'AT OR NEAR "{word}"' in near and shape.search(sql):
            return f"{feature} needs PostgreSQL {version} or later"
    return None


def _decoding(exc: BaseException) -> bool:
    """Raised by asyncpg while decoding a result row, not by the caller's own code (nor
    while encoding parameters: asyncpg raises those as DataError)."""
    return any(
        frame.f_code.co_name.endswith("_decode_row") for frame, _ in walk_tb(exc.__traceback__)
    )


_BROKEN_CONNECTION = ("closed", "another operation", "switch to state", "released back")


def _connection_broken(exc: BaseException) -> bool:
    text = str(exc)
    return any(marker in text for marker in _BROKEN_CONNECTION)


def _translate(exc: Exception, sql: str, server: int | None = None) -> Exception:
    """Map ``exc``; callers raise the result ``from None`` so tracebacks do not print the
    driver error, whose DETAIL can hold row values. It stays reachable as ``.original``."""
    mapped = map_error(exc, sql, server)
    if mapped is None:
        return exc
    return mapped


_HIDDEN = "(value hidden)"


def _texts(values: Iterable[object]) -> Iterator[str]:
    for value in values:
        if isinstance(value, str):
            yield value
        elif isinstance(value, list | tuple | set | frozenset):
            yield from _texts(cast(Iterable[object], value))


def _hide_values(message: str, sql: str, params: Iterable[object]) -> str:
    """``message`` without the text parameters the server quoted in it, whole or in pieces:
    'syntax error in tsquery: "..."', 'relation "..." does not exist' for a ``::regclass``.
    What the SQL text (shown anyway) also holds stays, such as a missing table's name.

    Not complete: a function's own RAISE can show a number, or a changed or short text."""
    texts = {text for text in _texts(params) if text and text not in sql}
    for text in sorted(texts, key=len, reverse=True):
        if len(text) > 3 and text in message:
            message = re.sub(rf"(?<!\w){re.escape(text)}(?!\w)", _HIDDEN, message)
    lowered = [text.lower() for text in texts]

    def quoted(match: re.Match[str]) -> str:
        piece = match[1]
        hide = piece not in sql and any(piece.lower() in text for text in lowered)
        return f'"{_HIDDEN}"' if hide else match[0]

    return re.sub(r'"([^"]+)"', quoted, message)


_LOST = "the connection was closed in the middle of the operation"


def _aborted(phase: str) -> DatabaseError:
    return DatabaseError(
        "a statement in this transaction failed and its error was caught, so PostgreSQL "
        "aborted the transaction and nothing was committed. Wrap a statement that may fail "
        "in a savepoint (tx.transaction())",
        sql=phase,
    )


_ENDED = (
    "the transaction was already ended by a COMMIT or ROLLBACK sent as raw SQL inside it, "
    "so statements after that ran outside it (autocommit). Leave COMMIT and ROLLBACK to "
    "the transaction block"
)


def _rowcount(status: str) -> int:
    # Command tags: "INSERT 0 3", "UPDATE 2", "DELETE 1", "SELECT 5"
    last = status.rsplit(" ", 1)[-1]
    return int(last) if last.isdigit() else 0


class FractionError(ValueError):
    """A fraction next to an integer parameter: asyncpg would cut it to a whole number."""


def _whole(value: float | Decimal, whole: int) -> int:
    if whole != value:
        kind = "float" if isinstance(value, float) else "Decimal"
        raise FractionError(
            f"PostgreSQL expects an integer here, and a {kind} with a fraction would be cut to "
            "a whole number. Cast it in the SQL: {}::numeric"
        )
    return whole


# asyncpg encodes an integer parameter with int(value), which cut Decimal("2.5") to 2. Sent
# as one of these, a fraction is refused by that int() and by nothing else: numeric, float
# and json parameters read them as the plain value. So the check costs nothing for ints, and
# needs no look at the parameter types (elements of arrays, ranges, composites, domains).
class _Float(float):
    __slots__: tuple[str, ...] = ()

    @override
    def __int__(self) -> int:
        return _whole(self, super().__int__())


class _Decimal(Decimal):
    __slots__: tuple[str, ...] = ()

    @override
    def __int__(self) -> int:
        return _whole(self, super().__int__())


class _Attributes(dict[object, object]):
    """A dict parameter: a composite's attributes, or a json document (left as it is)."""

    @override
    def __getitem__(self, key: object, /) -> object:  # how asyncpg reads a composite's
        return _checked(super().__getitem__(key))


# Types that cannot hold a fraction, by far the most common: checked at C speed.
_NO_FRACTION: frozenset[type] = frozenset(
    {int, str, bool, type(None), bytes, dt.date, dt.datetime, dt.time, dt.timedelta, uuid.UUID}
)
_FLOATS: frozenset[type] = frozenset({float})
_SCALARS = _NO_FRACTION | {float, Decimal}
_MAX_ATTRIBUTES = 1664  # of a composite type


def _checked_all(values: Sequence[object]) -> Sequence[object]:
    """``values`` with each float and Decimal, also inside containers, as one that is never
    cut to an integer. The same object if there is none."""
    if _NO_FRACTION.issuperset(map(type, values)):
        return values
    if _FLOATS.issuperset(map(type, values)):  # the same, 3 times faster
        return [*map(_Float, cast(Sequence[float], values))]
    return [_checked(value) for value in values]


def _checked(value: object) -> object:
    kind = type(value)
    if kind in _NO_FRACTION:
        return value
    match value:
        case float():
            return _Float(value)
        case Decimal():
            return _Decimal(value)
        case list():
            return _checked_list(cast(list[object], value))
        case tuple():
            fields = cast(tuple[object, ...], value)
            checked = _checked_all(fields)
            if checked is fields:
                return fields
            # A named tuple or a Point stays one, for a codec that reads its fields.
            return cast(object, tuple.__new__(cast(type[tuple[object, ...]], kind), checked))  # pyright: ignore[reportUnknownMemberType]
        case dict():
            return _Attributes(cast(dict[object, object], value))
        case asyncpg.Range():
            bounds = cast("asyncpg.Range[Decimal]", value)  # or of any other type
            if bounds.isempty:
                return bounds
            return asyncpg.Range(
                cast(Decimal, _checked(bounds.lower)),
                cast(Decimal, _checked(bounds.upper)),
                lower_inc=bounds.lower_inc,
                upper_inc=bounds.upper_inc,
            )
        case Set() | ValuesView() | collections.deque():
            elements = list(cast(Iterable[object], value))
            guarded = _checked_list(elements)
            return value if guarded is elements else guarded  # pyright: ignore[reportUnknownVariableType]
        case asyncpg.Record():
            return tuple(_checked_all(cast(tuple[object, ...], tuple(value.values()))))
        case Real() if not isinstance(value, Integral) and -(2**63) < value < 2**63:  # type: ignore[operator]  # pyright: ignore[reportOperatorIssue]
            return _Float(value)  # a Fraction, numpy's float32
        case _ if callable(tolist := getattr(value, "tolist", None)):  # a numpy array
            items: object = tolist()
            same = _checked(items)
            return value if same is items else same
        case _:
            return value


def _checked_list(values: list[object]) -> Sequence[object]:
    if len(values) <= _MAX_ATTRIBUTES or not _SCALARS.issuperset(map(type, values)):
        return _checked_all(values)
    if _NO_FRACTION.issuperset(map(type, values)):
        return values
    # Longer than any composite, so an array: its elements have one type, and the first
    # fraction is refused for all.
    for at, value in enumerate(values):
        if isinstance(value, float | Decimal) and value % 1 != 0:
            return [*values[:at], _checked(value), *values[at + 1 :]]
    return values


def _float_text(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    return str(Decimal(value))  # the exact binary value: float4 then rounds it correctly


def _float_literal(value: object, type_name: str) -> str | None:
    """An exact literal for a float4/float8 (or array) parameter; None for other types
    (and for ints too big for a float, which the server then rejects as usual)."""
    try:
        return _exact_float_literal(value, type_name)
    except OverflowError:
        return None


def _exact_float_literal(value: object, type_name: str) -> str | None:
    if type_name in ("float4", "float8") and isinstance(value, float | int):
        return f"'{_float_text(float(value))}'"
    if type_name in ("float4[]", "float8[]") and isinstance(value, list | tuple):
        items = cast(Sequence[object], value)
        if all(isinstance(v, float | int) for v in items):
            body = ",".join(_float_text(float(cast(float, v))) for v in items)
            return f"'{{{body}}}'"
    return None


# How copy_to() finds the "$n" to write values into: only in SQL whose quoting this reads
# exactly as PostgreSQL does. Without backslashes, '...' (also E'', U&''), "..." end only at
# a single quote; comments, dollar quotes and unclosed quotes are refused, since a scanner
# that read them differently would put a value where the server sees SQL. Unquoted
# identifiers are skipped first: "$" may follow their first character, as in x$1 (F33).
_PARAM_OR_QUOTED = re.compile(
    r"""[A-Za-z_\x80-\U0010ffff][\w$\x80-\U0010ffff]*"""
    r"""|\$(\d+)\b|'(?:[^']|'')*'|"(?:[^"]|"")*"|(?P<refused>--|/\*|\$|'|")"""
)


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _qualified(schema: str, name: str) -> str:
    return f"{_quoted(schema)}.{_quoted(name)}"


# asyncpg's error for a value in a later executemany() set: earlier ones may have been sent.
_SENT_SOME = re.compile(r"invalid input for query argument \$\d+ in element #[1-9]")

# What the server says of a parameter whose cached type no longer fits (text next to a
# column that became an enum), but also of a plain mistake in the SQL or a value.
_WRONG_TYPE = (
    asyncpg.DatatypeMismatchError,
    asyncpg.UndefinedFunctionError,
    asyncpg.CannotCoerceError,
)
_WRONG_VALUE = (
    asyncpg.InvalidTextRepresentationError,
    asyncpg.InvalidBinaryRepresentationError,
)


def _refused_type(exc: asyncpg.PostgresError) -> bool:
    """``_WRONG_TYPE`` or ``_WRONG_VALUE`` raised before the statement ran: with no context
    (a function's error has one), or while reading a parameter."""
    context = str(exc.context or "")
    if isinstance(exc, _WRONG_VALUE):
        return context.startswith("unnamed portal parameter $")
    return isinstance(exc, _WRONG_TYPE) and not context


def _outdated(exc: BaseException | None) -> bool:
    """Whether the server refused a cached statement that a schema change may have outdated."""
    return isinstance(exc, (pg.InvalidCachedStatementError, *_WRONG_TYPE, *_WRONG_VALUE)) or (
        isinstance(exc, asyncpg.InternalServerError)
        and str(exc).startswith("cache lookup failed for type")
    )


# FROM or TO, with STDIN, STDOUT or a comment next. Reading megabytes of SQL token by token
# blocks the event loop for most of a second, so only text with this is read so.
_MAYBE_CLIENT_COPY = re.compile(r"(?:from|to)\s*(?:stdin|stdout|--|/\*)")


def _refuse_client_copy(sql: str) -> None:
    """Refuse a COPY from or to the client, which only asyncpg's own COPY calls can speak:
    sent as a plain statement, FROM STDIN waited for rows for ever, with its table locked,
    and TO STDOUT dropped its rows."""
    lowered = sql.lower()
    if "copy" not in lowered or ("stdin" not in lowered and "stdout" not in lowered):
        return
    if _MAYBE_CLIENT_COPY.search(lowered) is None:
        return
    from mizzle.kit.sqltext import expression_tokens  # mizzle.kit imports the dialects

    copying, depth, way, before = False, 0, "", ";"
    for token in expression_tokens(sql):
        if before == ";":
            copying, depth, way = token == "copy", 0, ""
        elif copying and way:
            if token in ("stdin", "stdout"):
                use = "copy_into()" if way == "from" else "copy_to()"
                raise QueryError(
                    f"COPY {way.upper()} {token.upper()} cannot run as a plain statement: use "
                    f"db.{use}. A COPY with a server file or PROGRAM can"
                )
            copying = False  # a later FROM is of its WHERE: a IS DISTINCT FROM stdin
        elif copying and not depth and before != "." and token in ("from", "to"):
            way = token  # not a table's name: public.from
        depth += (token == "(") - (token == ")")
        before = token


async def _finish(conn: asyncpg.Connection, sql: str) -> None:
    """Run a statement that needs no work: a savepoint, a ROLLBACK, a reset. It has
    ``ANSWER_TIMEOUT`` whatever the query timeout is: without a limit, a frozen server kept
    the task and its connection for ever. Closing the connection rolls back too."""
    try:
        # Both: the first also covers the wait for a cancel in progress (not limited by
        # asyncpg 0.30), the second overrides the query timeout.
        async with asyncio.timeout(ANSWER_TIMEOUT):
            await conn.execute(sql, timeout=ANSWER_TIMEOUT)
    except TimeoutError:
        conn.terminate()
        raise pg.ConnectionDoesNotExistError(
            f"the server did not answer within {ANSWER_TIMEOUT:g}s; the connection was closed"
        ) from None


def _is_cancelling(conn: asyncpg.Connection) -> bool:
    """Whether asyncpg waits for the server to confirm a cancel."""
    return not conn.is_closed() and cast(bool, conn._protocol._is_cancelling())  # type: ignore[attr-defined]


def _answered(conn: asyncpg.Connection) -> bool:
    """Whether the statement being sent is over: the server refused it, or was lost. A
    cancel would then wait for an answer that never comes."""
    try:
        # Does nothing while asyncpg waits for an answer; there is no public way to ask.
        conn._protocol._on_timeout(None)  # type: ignore[attr-defined]
    except AttributeError:  # nothing is waited for
        return True
    return False


@asynccontextmanager
async def _closing(file: BinaryIO) -> AsyncGenerator[None]:
    """Close ``file`` at the end. Its error (a full disk) is raised, but never in place of a
    cancel or of an error that came first. In a thread: a write that hangs there (a dead
    network disk) holds the file's lock, and after an error it is not waited for."""
    try:
        yield
    except BaseException:
        closed = asyncio.ensure_future(asyncio.to_thread(file.close))
        closed.add_done_callback(lambda f: f.cancelled() or f.exception())
        await asyncio.wait([closed], timeout=0.5)
        raise
    await asyncio.to_thread(file.close)


@final
class _Feed:
    """The rows of a COPY FROM or an executemany(). To end one early, it is asyncpg's loop
    over the rows that has to fail: only then does asyncpg tell the server that no more
    rows come, so the connection (and a transaction around a savepoint) can go on."""

    def __init__(self, conn: asyncpg.Connection, rows: Iterable[object], *, copy: bool) -> None:
        self._conn = conn
        self._rows = rows
        self._copy = copy
        self.sending = False  # asyncpg is in its loop over the rows
        self.stopped = False  # set to end that loop at the next row
        self.error: Exception | None = None  # what the rows themselves raised

    def __iter__(self) -> Iterator[object]:
        self.sending = True
        try:
            for row in self._rows:
                if self.stopped:
                    break
                yield row
            else:
                return
        except Exception as exc:
            self.error = exc
        finally:
            self.sending = False
        if self._copy:
            if _answered(self._conn):
                return  # asyncpg goes on to raise the server's error
            if not _is_cancelling(self._conn):
                raise self.error or asyncio.CancelledError
        # What asyncpg's own limit raises: executemany() then ends what it sent, and COPY
        # does not ask for a second cancel.
        raise TimeoutError


class PostgresConnection:
    _conn: asyncpg.Connection
    dirty: bool  # ran a statement that may have changed session state
    _savepoint_ids: Iterator[int]

    def __init__(self, conn: asyncpg.Connection) -> None:
        self._conn = conn
        self.dirty = False
        self._savepoint_ids = itertools.count(1)

    def _translate(self, exc: Exception, sql: str, params: Iterable[object] = ()) -> Exception:
        try:
            server = self._conn.get_server_version().major
        except Exception:  # a detached pool proxy: the version is not needed then
            server = None
        if isinstance(exc, AttributeError) and _is_closed(self._conn):
            # asyncpg wrote to the transport of a connection that was closed meanwhile.
            exc = pg.ConnectionDoesNotExistError(_LOST)
        error = _translate(exc, sql, server)
        if isinstance(exc, asyncpg.PostgresError) and isinstance(error, DatabaseError):
            tail = f"\nSQL: {sql}"
            error.args = (_hide_values(str(error).removesuffix(tail), sql, params) + tail,)
        return error

    def has_on_connect(self) -> bool:
        return isinstance(self._conn, _PoolConnection) and self._conn.has_on_connect()

    async def run_on_connect(self) -> None:
        """The pool's ``on_connect`` hook again: a ``RESET ALL`` undid what it had set. Without
        the temp tables, as in ``reset_session``: the hook can make one."""
        if isinstance(self._conn, _PoolConnection) and self._conn.has_on_connect():
            await self.execute("DISCARD TEMP", [])
            await self._conn.run_on_connect()

    def _in_transaction(self) -> bool:
        try:
            return self._conn.is_in_transaction()
        except AttributeError:  # asyncpg's own, once the connection was terminated
            raise asyncpg.InterfaceError("the connection is closed") from None

    def _limit(self, timeout: float | None) -> float | None:
        """``timeout``, or the pool's ``query_timeout``."""
        if timeout is not None:
            return timeout
        return cast(_PoolConnection, self._conn)._config.command_timeout  # pyright: ignore[reportPrivateUsage]

    async def _sending[R](
        self, run: Coroutine[object, object, R], feed: _Feed, timeout: float | None
    ) -> R:
        """``run``, a statement that sends the rows of ``feed``. While the send buffer is
        full, asyncpg waits for room: for ever once the connection is lost or the server
        frozen, and its executemany() ignores a cancel there. So it runs in a task that a
        lost connection, the timeout and a cancel can end."""
        conn = self._conn
        protocol = cast(asyncio.Protocol | None, getattr(conn, "_protocol", None))
        lost: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        def on_lost(_: object) -> None:
            if not lost.done():
                lost.set_result(None)

        conn.add_termination_listener(on_lost)
        # The caller's own context, not a copy: the rows may come from a generator that sets a
        # ContextVar. Not eager, which could not enter that context a second time.
        caller = asyncio.current_task()
        context = None if caller is None else caller.get_context()
        task = asyncio.Task(run, context=context)
        cancel: asyncio.CancelledError | None = None
        try:
            await asyncio.wait(
                (task, lost), timeout=self._limit(timeout), return_when=asyncio.FIRST_COMPLETED
            )
        except asyncio.CancelledError as exc:
            cancel = exc
        timed_out = not lost.done()
        feed.stopped = True
        steps = 0
        while not task.done():
            if feed.sending and protocol is not None and steps < 10:
                protocol.resume_writing()  # to the next row, which ends it
            else:
                task.cancel()
            steps += 1
            try:
                await asyncio.sleep(0)
            except asyncio.CancelledError as exc:
                cancel = exc
        if not _is_closed(conn):
            conn.remove_termination_listener(on_lost)
        if cancel is not None:
            if not task.cancelled():
                task.exception()  # seen: asyncio would log it
            raise cancel
        if task.cancelled():
            if timed_out:
                raise TimeoutError
            conn.terminate()
            raise pg.ConnectionDoesNotExistError(_LOST)
        return task.result()

    async def _reload_if_stale(self, sql: str, timeout: float | None = None) -> bool:
        """Whether the connection's cached statement for ``sql`` has other types than the
        server gives it now (a column's type was changed); its caches are cleared then."""
        prepare = cast(
            Callable[..., Awaitable[PreparedStatement]],
            self._conn._prepare,  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
        )
        now = await prepare(sql, name="", timeout=timeout)
        if not self._conn._stmt_cache_enabled:  # type: ignore[attr-defined]
            return False  # prepared anew each time
        cached = await prepare(sql, use_cache=True, timeout=timeout)
        if (now.get_parameters(), now.get_attributes()) == (
            cached.get_parameters(),
            cached.get_attributes(),
        ):
            return False
        await self._conn.reload_schema_state()
        return True

    async def _fresh[R](self, sql: str, run: Callable[[], Awaitable[R]]) -> R:
        """``run()``, again once if the connection's cached plans were outdated by a schema
        change. It never runs a statement twice: the first try failed before it ran.

        A migration that creates a type again (an enum's values removed or reordered) leaves
        every open connection with prepared statements for the old type; before PostgreSQL
        17 each fails with "cache lookup failed for type" until the app restarts (H15-1).
        The caches are cleared and the statement runs again, unless in a transaction (it is
        aborted then: the next one works).

        A changed column type leaves statements whose parameters have the old one: a value
        the old type cannot hold fails here, before it is sent, so the statement can run
        again in a transaction too; or the server refuses the old type."""
        try:
            return await run()
        except asyncpg.PostgresError as exc:
            unsent = isinstance(exc, asyncpg.DataError) and not exc.message
            if not unsent and not _outdated(exc):
                raise
            if _SENT_SOME.match(str(exc)) if unsent else self._in_transaction():
                await self._conn.reload_schema_state()  # the next one works
                raise
            if unsent or isinstance(exc, (*_WRONG_TYPE, *_WRONG_VALUE)):
                try:
                    stale = await self._reload_if_stale(sql)
                except Exception:  # an aborted transaction, several statements, a mistake
                    stale = False
                if not stale or not (unsent or _refused_type(exc)):
                    raise
            else:
                await self._conn.reload_schema_state()
        return await run()

    async def fetch(
        self,
        sql: str,
        params: Sequence[object],
        timeout: float | None = None,
        *,
        session_safe: bool = False,
    ) -> list[Row]:
        if not session_safe:  # raw SQL
            _refuse_client_copy(sql)
            self.dirty = True
        values = _checked_all(params)
        try:
            return list(
                await self._fresh(sql, lambda: self._conn.fetch(sql, *values, timeout=timeout))
            )
        except Exception as exc:
            raise self._translate(exc, sql, params) from None

    async def fetch_dicts(
        self, sql: str, params: Sequence[object], timeout: float | None = None
    ) -> list[dict[str, object]]:
        _refuse_client_copy(sql)
        self.dirty = True
        values = _checked_all(params)
        try:
            rows = await self._fresh(sql, lambda: self._conn.fetch(sql, *values, timeout=timeout))
            return [dict(record) for record in rows]
        except Exception as exc:
            raise self._translate(exc, sql, params) from None

    async def execute(
        self,
        sql: str,
        params: Sequence[object],
        timeout: float | None = None,
        *,
        session_safe: bool = False,
    ) -> int:
        if not session_safe:  # raw SQL
            _refuse_client_copy(sql)
            self.dirty = True
        values = _checked_all(params)
        try:
            status = await self._fresh(
                sql, lambda: self._conn.execute(sql, *values, timeout=timeout)
            )
            return _rowcount(status)
        except Exception as exc:
            raise self._translate(exc, sql, params) from None

    async def executemany(
        self, sql: str, params: Sequence[Sequence[object]], timeout: float | None = None
    ) -> int:
        _refuse_client_copy(sql)
        self.dirty = True
        # A list, not a generator: asyncpg reads it again when it prepares anew. One that is
        # not a sequence is left to asyncpg, which names it in its error.
        sets = [_checked_all(p) if hasattr(p, "__len__") else p for p in params]

        def run() -> Coroutine[object, object, None]:
            feed = _Feed(self._conn, sets, copy=False)
            many = self._conn.executemany(
                sql, cast(list[Sequence[object]], cast(object, feed)), timeout=timeout
            )
            return self._sending(many, feed, timeout)

        try:
            # asyncpg pipelines these in as few round trips as it can.
            await self._fresh(sql, run)
        except Exception as exc:
            raise self._translate(exc, sql, params) from None
        return len(params)

    @asynccontextmanager
    async def transaction(
        self,
        isolation: IsolationLevel | None = None,
        readonly: bool = False,
        timeout: float | None = None,
    ) -> AsyncGenerator[None]:
        # BEGIN / COMMIT are sent here, not through asyncpg's Transaction, to read the
        # COMMIT tag: PostgreSQL answers COMMIT on an aborted transaction with the tag
        # ROLLBACK and no error. Counting failed statements missed some (COPY errors,
        # cancelled statements) and counted client-side errors that abort nothing (R2, R4).
        nested, phase = False, "BEGIN"  # the phase is named in the error (C13)
        body_error: BaseException | None = None
        try:
            nested = self._in_transaction()  # inside: a detached proxy raises
            if nested:
                name = f"mizzle_sp_{next(self._savepoint_ids)}"
                phase = "SAVEPOINT"
                await _finish(self._conn, f"SAVEPOINT {name}")
            else:
                name = ""
                begin = "BEGIN"
                if isolation is not None:
                    begin += f" ISOLATION LEVEL {_ISOLATION[isolation]}"
                begin += " READ ONLY" if readonly else ""
                await self._conn.execute(begin, timeout=cast(float, timeout))
            try:
                yield
            except BaseException as exc:
                body_error = exc
                phase = "ROLLBACK TO SAVEPOINT" if nested else "ROLLBACK"
                if not self._in_transaction():
                    exc.add_note(_ENDED)  # R4-4
                    raise
                if nested:
                    await _finish(
                        self._conn, f"ROLLBACK TO SAVEPOINT {name}; RELEASE SAVEPOINT {name}"
                    )
                else:
                    await _finish(self._conn, "ROLLBACK")
                raise
            phase = "RELEASE SAVEPOINT" if nested else "COMMIT"
            if not self._in_transaction():
                raise DatabaseError(_ENDED, sql=phase)  # a COMMIT here would report success (R4-4)
            if nested:
                try:
                    await _finish(self._conn, f"RELEASE SAVEPOINT {name}")
                except pg.InFailedSQLTransactionError:
                    # A statement inside the savepoint failed and its error was caught.
                    await _finish(
                        self._conn, f"ROLLBACK TO SAVEPOINT {name}; RELEASE SAVEPOINT {name}"
                    )
                    raise _aborted(phase) from None
            elif await self._conn.execute("COMMIT", timeout=cast(float, timeout)) != "COMMIT":
                raise _aborted(phase)
        # BEGIN / COMMIT failures (body errors are mapped), and a connection lost before
        # ROLLBACK (asyncpg's InterfaceError: "the underlying connection is closed").
        # InternalClientError: BEGIN on a connection the server closed under load.
        except (
            asyncpg.PostgresError,
            asyncpg.InterfaceError,
            pg.InternalClientError,
            OSError,
        ) as exc:
            if exc is body_error:
                raise  # the body's own error, and the rollback worked
            if body_error is not None:
                # The rollback after the body's error failed: the body's error is the one
                # that matters; the failed rollback is a note on it (C13).
                body_error.add_note(f"{phase} also failed: {type(exc).__name__}: {exc}")
            else:
                raise _translate(exc, phase) from None
        if body_error is not None:
            raise body_error  # out here, so that its own __cause__ and __context__ stay

    async def cursor(
        self,
        sql: str,
        params: Sequence[object],
        batch_size: int,
        timeout: float | None = None,
        *,
        session_safe: bool = False,
    ) -> AsyncGenerator[list[Row]]:
        # A protocol-level portal: it ends with the transaction, so it needs no reset.
        if not session_safe:  # raw SQL
            _refuse_client_copy(sql)
            self.dirty = True
        values = _checked_all(params)
        try:
            # Prepared anew, unnamed: a cached statement (asyncpg's, or PgBouncer's for a
            # named one) made every stream() fail once a column's type had changed.
            statement = await self._conn.prepare(sql, name="", timeout=timeout)
            cursor = await statement.cursor(*values, timeout=timeout)
            while batch := await cursor.fetch(batch_size, timeout=timeout):
                yield list(batch)
        except Exception as exc:
            raise self._translate(exc, sql, params) from None

    async def _inline(self, sql: str, params: Sequence[object]) -> str:
        """``sql`` with each ``$n`` replaced by its value as a quoted literal. Like asyncpg's
        own inlining (the server quotes each value), except floats: the server prints those
        per ``extra_float_digits`` (0 rounds to 15 digits), so they are written here exactly."""
        if "\\" in sql or any(m["refused"] for m in _PARAM_OR_QUOTED.finditer(sql)):
            raise QueryError(
                "copy_to() with values takes SQL without comments, dollar quotes, "
                "backslashes or unclosed quotes; pass the values in the query text instead"
            )
        statement = await self._conn.prepare(sql, name="")
        literals: list[str | None] = []
        casts: list[str] = []
        values: list[object] = []
        for value, param in zip(params, statement.get_parameters(), strict=True):
            exact = _float_literal(value, param.name)
            if exact is not None or value is None:
                literals.append(exact or "NULL")
                continue
            name = f"_{param.name[:-2]}" if param.name.endswith("[]") else param.name
            values.append(value)
            casts.append(
                f"pg_catalog.quote_literal(${len(values)}::{_qualified(param.schema, name)}"
                "::pg_catalog.text)"
            )
            literals.append(None)
        row = await self._conn.fetchrow(f"SELECT {', '.join(casts)}", *values) if casts else None
        quoted = iter(row or ())
        texts = [text if text is not None else cast(str, next(quoted)) for text in literals]
        # Quoted text and identifiers keep their "$n" as is.
        return _PARAM_OR_QUOTED.sub(
            lambda m: texts[int(m.group(1)) - 1] if m.group(1) else m.group(0), sql
        )

    async def copy_records(
        self,
        table: str,
        schema: str | None,
        columns: Sequence[str],
        records: Iterable[Sequence[object]],
        timeout: float | None = None,
    ) -> int:
        # In one transaction: preparing the lookup of the column types locks the table, so
        # they cannot change before the rows, encoded as those types, are stored.
        copy_error: BaseException | None = None
        try:
            if self._in_transaction():
                return await self._copy_records(table, schema, columns, records, timeout)
            await self._conn.execute("BEGIN", timeout=timeout)
            try:
                count = await self._copy_records(table, schema, columns, records, timeout)
            except BaseException as exc:
                copy_error = exc
                # Not after a cancel: Pool.release() ends that and closes the connection.
                if not self._conn.is_closed() and not _is_cancelling(self._conn):
                    with suppress(Exception):  # the COPY's error is the one that matters
                        await _finish(self._conn, "ROLLBACK")
                raise
            await self._conn.execute("COMMIT", timeout=timeout)
            return count
        except (
            asyncpg.PostgresError,
            asyncpg.InterfaceError,
            pg.InternalClientError,
            TimeoutError,
        ) as exc:
            if exc is copy_error:
                raise  # the rows' own TimeoutError
            # BEGIN or COMMIT: _copy_records() translates its own.
            raise self._translate(exc, f"COPY {table} FROM STDIN") from None

    async def _copy_records(
        self,
        table: str,
        schema: str | None,
        columns: Sequence[str],
        records: Iterable[Sequence[object]],
        timeout: float | None,
    ) -> int:
        sql = f"COPY {table} FROM STDIN"
        # Errors of the rows themselves (a file read that fails, a row the checks reject) are
        # raised as they are, as in copy_out (G01): mapped, an OSError looked like a lost
        # connection and a ValueError like a value asyncpg could not encode.
        feed = _Feed(self._conn, map(_checked_all, records), copy=True)
        rows = cast(Iterable[Sequence[object]], feed)

        # The lookup asyncpg caches, in its exact words. Its types were kept after an ALTER
        # TABLE, and COPY stored the bytes of the old type: 1500 became 7.4e-321.
        target = _quoted(table) if schema is None else _qualified(schema, table)
        lookup = f"SELECT {', '.join(map(_quoted, columns))} FROM {target} LIMIT 1"
        try:
            await self._reload_if_stale(lookup, timeout)
            status = await self._sending(
                self._conn.copy_records_to_table(
                    table, records=rows, columns=columns, schema_name=schema, timeout=timeout
                ),
                feed,
                timeout,
            )
            return _rowcount(status)
        except Exception as exc:
            failed = exc
        if feed.error is not None:
            raise feed.error
        if isinstance(failed, ValueError | TypeError | OverflowError):
            # asyncpg encodes COPY values in Python; its messages can quote the value.
            raise DatabaseError(
                f"{type(failed).__name__}: a COPY value has the wrong type or cannot be "
                "encoded (value hidden)",
                sql=sql,
                original=failed,
            )
        raise self._translate(failed, sql)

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
        if isinstance(output, str | os.PathLike):
            file = await asyncio.to_thread(open, output, "wb")
            async with _closing(file):
                return await self.copy_out(
                    sql, params, file, format, header, timeout, session_safe=session_safe
                )
        self.dirty |= not session_safe  # raw SQL may set session state (B06)
        sink = output

        # asyncpg reads the COPY in a task, so that a timeout or a cancel does not stop it: see
        # _stop_copy(). The output runs here, in the caller's task, where it may use the
        # caller's savepoint and context: asyncpg hands over one chunk and waits for it.
        chunk = b""
        ready = asyncio.Event()  # a chunk is there, or the COPY has ended
        taken = asyncio.Event()  # the output is done with it
        stopped = False

        async def hand_over(data: bytes) -> None:
            nonlocal chunk
            if stopped:
                return  # the rest is read and dropped
            chunk = data
            taken.clear()
            ready.set()
            await taken.wait()

        # An error of the output (disk full, a callback that raises) is raised as it is:
        # mapped like a socket error it would look like a lost connection.
        output_error: BaseException | None = None
        ended: BaseException | None = None  # that error, a timeout or a cancel
        try:
            # COPY takes no bind parameters, so their values are written into the SQL here
            # (asyncpg's own version also replaced "$1" inside quoted text).
            if params:
                async with asyncio.timeout(timeout):
                    values = _checked_all(params)
                    query = await self._fresh(sql, lambda: self._inline(sql, values))
            else:
                query = sql
            nested = self._in_transaction()
            copying = asyncio.ensure_future(
                self._conn.copy_from_query(
                    query,
                    output=hand_over,
                    format=format,
                    header=header or None,
                    timeout=cast(float, cast(object, NO_TIMEOUT)),
                )
            )
            copying.add_done_callback(lambda _: ready.set())
            try:
                caller = asyncio.current_task()
                cancels = caller.cancelling() if caller else 0
                async with asyncio.timeout(self._limit(timeout)):
                    while True:
                        await ready.wait()
                        ready.clear()
                        if copying.done():
                            break
                        try:
                            if callable(sink):
                                await sink(chunk)
                            else:
                                await asyncio.to_thread(_write_all, sink, chunk)
                        except BaseException as exc:
                            output_error = exc
                            raise
                        if caller and caller.cancelling() > cancels:
                            raise asyncio.CancelledError  # the output caught it
                        taken.set()
            except GeneratorExit:
                raise  # the event loop is gone: nothing more can be awaited
            except BaseException as exc:
                ended = exc
            if not copying.done():
                stopped = True
                taken.set()
                ended = await self._stop_copy(copying, nested) or ended
            if not copying.cancelled():
                copying.exception()  # seen: asyncio would log it, with its values
            if ended is not None:
                raise ended
            return _rowcount(copying.result())
        except MizzleError:
            raise  # SQL copy_to() will not write values into
        except Exception as exc:
            if exc is output_error:
                raise
            raise self._translate(exc, sql, params) from None

    async def _stop_copy(
        self, copying: asyncio.Task[str], nested: bool
    ) -> asyncio.CancelledError | None:
        """End a COPY TO whose output failed, or that timed out or was cancelled, and keep the
        connection. The server is asked to cancel it, while asyncpg reads on to its end.
        asyncpg's own cancel does nothing if the next chunk is already there, and waits for
        an answer that never comes if the server has sent everything. Returns a cancel of
        the caller meanwhile."""
        conn, loop = self._conn, asyncio.get_running_loop()
        cancel: asyncio.CancelledError | None = None
        ask = cast(
            Callable[[asyncio.Future[None]], None],
            conn._cancel_current_command,  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
        )
        sent: asyncio.Future[None] = loop.create_future()
        ask(sent)
        # In a transaction nothing else can end it, so the server gets all its time.
        end = loop.time() + (ANSWER_TIMEOUT if nested else CANCEL_WAIT)
        while waiting := [future for future in (copying, sent) if not future.done()]:
            if (left := end - loop.time()) <= 0:
                break
            if sent.done():  # it may have come before the COPY did
                sent = loop.create_future()
                ask(sent)
                waiting.append(sent)
            try:
                await asyncio.wait(waiting, timeout=min(left, CANCEL_WAIT))
            except asyncio.CancelledError as exc:
                cancel = exc
        # Until the request was sent, it could still hit the next statement.
        clean = copying.done() and sent.done()
        if nested and not clean:
            conn.terminate()
        while not copying.done():  # asyncpg's cancel: Pool.release() waits for its answer
            copying.cancel()
            try:
                await asyncio.sleep(0)
            except asyncio.CancelledError as exc:
                cancel = exc
        if not clean and not _is_closed(conn) and not _is_cancelling(conn):
            conn.terminate()
        return cancel


class _Config(NamedTuple):
    """What ``_cancel`` reads of asyncpg's own."""

    command_timeout: float | None


# For on_connect, on a new connection and after a reset. It is the user's code, and may be slow
# and right, so more than ANSWER_TIMEOUT and connect_timeout: the default acquire_timeout.
_HOOK_TIMEOUT = 30.0


async def _run_hook(
    hook: Callable[[PostgresConnection], Awaitable[None]], conn: asyncpg.Connection
) -> None:
    limit = asyncio.timeout(_HOOK_TIMEOUT)
    try:
        async with limit:
            try:
                await hook(PostgresConnection(conn))
            except BaseException:
                # The caller closes the connection, and asyncpg then drops a cancel it did not
                # send yet: the statement went on in the server.
                if _is_cancelling(conn):
                    sent = conn._protocol._wait_for_cancellation()  # type: ignore[attr-defined]
                    await asyncio.wait([asyncio.ensure_future(sent)], timeout=CANCEL_WAIT)
                raise
    except TimeoutError:
        if not limit.expired():
            raise  # the hook's own
        raise DbConnectionError(
            f"the on_connect hook did not finish within {_HOOK_TIMEOUT:g}s"
        ) from None


@final
class _PoolConnection(asyncpg.Connection):
    """Remembers whether it needs a reset before the next user gets it.

    asyncpg resets every released connection (``SELECT pg_advisory_unlock_all(); CLOSE ALL;
    UNLISTEN *; RESET ALL``): one extra round trip per query, ~40% of a primary key lookup.
    With ``reset_connections="auto"`` mizzle only pays it when a statement may have changed
    session state: raw SQL, or any direct use of the connection. Open transactions are
    always rolled back by asyncpg.
    """

    _config: _Config
    _mizzle_dirty: bool = False  # no __slots__ here, so instances can set it
    # The on_connect hook the pool was created with, so a reset can re-run it (R1).
    _mizzle_on_connect: Callable[[PostgresConnection], Awaitable[None]] | None = None
    # "auto": reset only after a statement that may have changed session state. "always":
    # reset (and re-run the hook) on every release, as asyncpg does by default.
    _mizzle_reset_mode: ResetMode = "auto"

    def mark_dirty(self) -> None:
        self._mizzle_dirty = True

    def take_dirty(self) -> bool:
        dirty, self._mizzle_dirty = self._mizzle_dirty, False
        return dirty

    def set_on_connect(self, hook: Callable[[PostgresConnection], Awaitable[None]] | None) -> None:
        """Remember the pool's ``on_connect``, so a reset can run it again."""
        self._mizzle_on_connect = hook

    def set_reset_mode(self, mode: ResetMode) -> None:
        self._mizzle_reset_mode = mode

    def worn_out(self) -> bool:
        protocol = self._protocol  # type: ignore[attr-defined]
        return cast(bool, protocol.queries_count >= MAX_QUERIES or protocol._is_cancelling())

    def ending(self) -> Awaitable[None] | None:
        if not _is_cancelling(self):
            return None
        return cast(Awaitable[None], self._protocol._wait_for_cancellation())  # type: ignore[attr-defined]

    async def _cancel(self, *waiters: object) -> None:  # pyright: ignore[reportUnusedFunction]
        """asyncpg's limit for the cancel request is the query timeout: with a short one it
        gave up before a distant server got the request, and the statement went on."""
        send = cast(
            Callable[..., Awaitable[None]],
            super()._cancel,  # type: ignore[misc]  # pyright: ignore[reportAttributeAccessIssue]
        )
        config = self._config
        if not config.command_timeout or config.command_timeout >= ANSWER_TIMEOUT:
            await send(*waiters)
            return
        self._config = config._replace(command_timeout=ANSWER_TIMEOUT)
        try:
            await send(*waiters)
        finally:
            self._config = config

    @override
    async def _reset(self) -> None:
        if not self.is_in_transaction():
            await super()._reset()
            return
        try:  # left open by raw SQL: asyncpg's ROLLBACK has no limit
            await asyncio.wait_for(super()._reset(), ANSWER_TIMEOUT)
        except TimeoutError:
            self.terminate()
            raise

    async def clean(self) -> None:
        """For the next user. First asyncpg's own cleanup, as its pool runs it: drops the
        listeners a user added (a log listener heard the next user's notices) and rolls back
        an open transaction."""
        await self._reset()
        await self.reset_session()

    async def reset_session(self) -> None:
        """Undo session state, then re-apply the ``on_connect`` hook.

        ``RESET ALL`` undoes the settings the hook (or a raw statement) set, such as a
        ``search_path``, but not the role: ``SET ROLE`` and ``SET SESSION AUTHORIZATION``
        are left alone by it, so they are reset on their own (S7-5). asyncpg only runs
        ``init`` on a new connection, so the hook has to run again here. Otherwise it works
        on the first query and is silently gone after any raw statement.

        The hook runs *only* when the connection was actually reset (B1): running it on
        every release made each query pay for it, and ran a non-idempotent hook once per
        query. In ``"always"`` mode every release resets, so the hook re-runs every time.
        """
        reset = self._mizzle_reset_mode == "always" or self.take_dirty()
        if reset:
            # The rest of asyncpg's reset() (the pool has called _reset() already), and more,
            # in one round trip.
            # RESET ALL skips the role, so a console's SET ROLE outlived the release and the
            # next user of the connection ran as that role (S7-5). Resetting the session
            # authorization back to the login role needs no privilege.
            # asyncpg's reset keeps temp tables, so their rows reached the next user of the
            # connection (C14). Not DEALLOCATE ALL: asyncpg's statement cache needs its own.
            more = "RESET SESSION AUTHORIZATION; RESET ROLE; DISCARD TEMP"
            await _finish(self, f"{self.get_reset_query()}\n{more}")
            await self.run_on_connect()

    def has_on_connect(self) -> bool:
        return self._mizzle_on_connect is not None

    async def run_on_connect(self) -> None:
        """The ``on_connect`` hook again, after a ``RESET ALL``."""
        if (hook := self._mizzle_on_connect) is not None:
            await _run_hook(hook, self)


# SQLSTATE classes and codes that a retry cannot fix: bad credentials, no such database, a
# rejected connection. Sleeping and retrying these only delays the error.
_PERMANENT_SQLSTATES = (
    "28",  # invalid authorization specification (28P01 bad password, 28000 no auth)
    "3D",  # invalid catalog name (3D000: database does not exist)
    "0A",  # feature not supported
    "42704",  # undefined object: a setting (in the URL, server_settings) it does not know
)


def _retryable(exc: BaseException) -> bool:
    """Whether connecting again could succeed. A superuser/failed-auth/unknown-database
    error is permanent; a refused or timed-out TCP connection is not."""
    code = str(getattr(exc, "sqlstate", "") or "")
    return not code.startswith(_PERMANENT_SQLSTATES)


def _json_loads(data: bytes) -> object:
    # Not orjson: its loads() can give a value to the wrong key when two keys' hashes collide
    # (CVE-2026-111182; no fixed release yet). json values often hold user input.
    return cast(object, json.loads(data))


def _jsonb_encode(value: object) -> bytes:
    return b"\x01" + encode_json(value).encode()  # binary jsonb: a version byte, then text


def _jsonb_decode(data: bytes) -> object:
    return _json_loads(data[1:])


def _json_encode(value: object) -> bytes:
    return encode_json(value).encode()


def _listener_closed() -> QueryError:
    return QueryError("the listener is closed: read its events inside its block")


def _timetz_encode(value: dt.time) -> tuple[int, int]:
    offset = value.utcoffset()
    if offset is None:
        raise TypeError("a timetz value needs a time zone")
    micros = ((value.hour * 60 + value.minute) * 60 + value.second) * 1_000_000
    # PostgreSQL counts the offset west of UTC: the sign is the opposite of Python's.
    return micros + value.microsecond, -timetz_seconds(offset)


def _timetz_decode(data: tuple[int, int]) -> dt.time:
    """asyncpg's own decoder keeps the offset in whole minutes: +05:53:28 (LMT) came back
    as +05:53 (F31)."""
    micros, west = data
    seconds, micro = divmod(micros, 1_000_000)
    minutes, second = divmod(seconds, 60)
    hour, minute = divmod(minutes, 60)
    zone = dt.timezone(dt.timedelta(seconds=-west))
    return dt.time(hour, minute, second, micro, tzinfo=zone)


async def _init_connection(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec(
        "json", encoder=_json_encode, decoder=_json_loads, schema="pg_catalog", format="binary"
    )
    await conn.set_type_codec(
        "jsonb", encoder=_jsonb_encode, decoder=_jsonb_decode, schema="pg_catalog", format="binary"
    )
    await conn.set_type_codec(
        "timetz",
        encoder=_timetz_encode,
        decoder=_timetz_decode,
        schema="pg_catalog",
        format="tuple",
    )


@final
class _Released:
    """Stands in for a connection given back to the pool: a ``PostgresConnection`` kept
    after its block (a leaked handle) must not run statements on a connection that the
    next user now has."""

    def __getattr__(self, name: str) -> object:
        raise asyncpg.InterfaceError(
            f"cannot call Connection.{name}(): connection has been released back to the pool"
        )


_RELEASED = cast(asyncpg.Connection, cast(object, _Released()))


@final
class _Acquire:
    """``async with driver.acquire() as conn``. A plain class: this runs for every query,
    and is cheaper than an ``@asynccontextmanager`` generator."""

    __slots__ = ("_conn", "_driver", "_generation", "_pool", "_wrapper")
    _pool: Pool[_PoolConnection]
    _driver: PostgresDriver
    _conn: _PoolConnection | None
    _generation: int
    _wrapper: PostgresConnection | None

    def __init__(self, pool: Pool[_PoolConnection], driver: PostgresDriver) -> None:
        self._pool = pool
        self._driver = driver
        self._conn = None
        self._generation = 0
        self._wrapper = None

    async def __aenter__(self) -> PostgresConnection:
        start = time.perf_counter()
        taken = self._pool.take()  # an idle connection: no waiting on the event loop
        if taken is None:
            limit = asyncio.timeout(self._driver.acquire_timeout)
            try:
                async with limit:
                    taken = await self._pool.acquire(None)
            except TimeoutError:
                if not limit.expired():
                    raise  # an on_connect hook's own
                # Every connection stayed busy (or a new one did not open) for that long (R9).
                error = DbConnectionError(
                    "could not get a connection in time: all "
                    f"{self._pool.max_size} pooled connections stayed busy, or the server "
                    "did not answer; raise pool_size, acquire_timeout or connect_timeout"
                )
                error.lost = False
                raise error from None
            except DbConnectionError as failed:  # a new connection could not be opened
                failed.lost = False  # the pooled connections are fine (C12)
                raise
            except (PoolError, asyncpg.InterfaceError) as exc:
                # PoolError: "pool is closed", for a view kept after Database.close() (C18).
                error = DbConnectionError(f"could not acquire a connection: {exc}")
                error.lost = False
                raise error from exc
        conn, self._generation = taken
        self._conn = conn
        self._driver.last_acquire_ms = (time.perf_counter() - start) * 1000
        self._wrapper = PostgresConnection(conn)
        return self._wrapper

    async def __aexit__(self, *exc_info: object) -> None:
        if self._conn is not None:
            conn, self._conn = self._conn, None
            wrapper, self._wrapper = self._wrapper, None
            if wrapper is None or wrapper.dirty:
                conn.mark_dirty()
            if wrapper is not None:
                wrapper._conn = _RELEASED  # pyright: ignore[reportPrivateUsage]
            # Checked before the release: a failed reset terminates the connection, so
            # afterwards it is always closed (B38).
            closed = _is_closed(conn)
            try:
                await self._pool.release(conn, self._generation)
            except Exception:
                # The connection was lost, or its reset after use failed; either way the
                # pool has terminated it. Not raised: the statement itself finished, and
                # raising here would make a completed write look failed. A connection the
                # server already closed (a killed backend, a restart) is expected to fail
                # here: not worth a warning. A reset or on_connect hook that fails on a live
                # connection is.
                level = logging.DEBUG if closed else logging.WARNING
                log.log(level, "mizzle: could not return a connection to the pool", exc_info=True)


def _bad_url(detail: str) -> DbConnectionError:
    error = DbConnectionError(f"the database URL is malformed: {detail}")
    error.retryable = False
    return error


def _malformed(url: str, exc: Exception) -> DbConnectionError:
    """A malformed database URL as a clean, permanent error (C18). The parser's message
    quotes pieces of the URL, so it is shown only for a URL with no user name or password
    in it: masking pieces of a password in it missed some (R5-1, R6-4). A bad query option
    (``?sslmode=bogus``) is named, without its value or the parser's message (R9-4)."""
    if missing := re.match(r"root certificate file .* does not exist", str(exc)):
        return _bad_tls(missing[0])
    if option := _bad_option(url, str(exc)):
        detail = f"invalid {option} option"
    elif str(exc).startswith("could not match"):  # "... 3 port numbers to 2 hosts"
        detail = str(exc)
    elif "@" in url or "password" in url.lower():
        detail = "percent-encode special characters in the user name and password"
    else:
        detail = str(exc)
    return _bad_url(detail)


# libpq options that asyncpg sends to the server as settings, which refuses them. These only
# tune the client; asyncpg has nothing like them.
_IGNORED_OPTIONS = frozenset(
    [
        "keepalives",
        "keepalives_idle",
        "keepalives_interval",
        "keepalives_count",
        "tcp_user_timeout",
        "sslcompression",
        "load_balance_hosts",
        "fallback_application_name",
    ]
)
# These can ask for protection asyncpg cannot give, so only values that ask for none are
# ignored: a connection must not be less safe than its URL says.
_SECURITY_OPTIONS: dict[str, tuple[str, ...]] = {
    "channel_binding": ("disable", "prefer"),
    "gssencmode": ("disable", "prefer"),
    "sslcertmode": ("allow",),
    "requirepeer": (),
    "require_auth": (),
}


def _port_ok(port: str) -> bool:
    return port.isascii() and port.isdigit() and len(port) <= 5 and 0 < int(port) < 65536


def _write_all(sink: BinaryIO, chunk: bytes) -> None:
    """An unbuffered file can write a part, for example when the disk is almost full."""
    while (written := cast("int | None", sink.write(chunk))) is not None and written < len(chunk):
        chunk = chunk[written:]


def _prepare_url(url: str, connect_timeout: float) -> tuple[str, float | None]:
    """The URL without the libpq options asyncpg does not know, and the time limit for
    connecting: the URL's own (0: none), else ``connect_timeout``. Raises for what asyncpg
    would misread or report with pieces of the URL."""
    rest, hash_, fragment = url.partition("#")
    base, _, query = rest.partition("?")
    scheme, slashes, authority = base.partition("://")
    netloc, slash, path = authority.partition("/")
    login, at, hosts = netloc.rpartition("@")
    if "@" in login:
        # asyncpg splits at the first '@' and quoted the rest in its error (R6-4).
        raise _bad_url("percent-encode special characters in the user name and password")
    # Without a login, or with an '@' further on, a "host" may be a password cut at a '/',
    # '?' or '#': it is not shown.
    sure = at and "@" not in f"{path}{query}{fragment}"
    names = hosts.split(",")
    for name in names if slashes else ():
        host = re.fullmatch(r"(?:\[[^\[\]]+\]|[^:\[\]]*)(?::(.*))?", name, re.DOTALL)
        if host and (not host[1] or _port_ok(host[1])):
            if name or len(names) == 1:
                continue
            raise _bad_url("an empty host in the list of hosts")
        if not sure:
            raise _bad_url(
                "invalid host or port, or a special character in the user name or password "
                "that is not percent-encoded"
            )
        raise _bad_url(
            f"invalid port {host[1]!r}" if host else "write an IPv6 host as [address]:port"
        )
    kept: list[str] = []
    limit: float | None = connect_timeout
    for option in query.split("&"):
        key, _, value = map(unquote_plus, option.partition("="))
        # Values are not shown: with an unencoded '&' in a password, one can be a piece of it.
        if key == "connect_timeout":
            if not value.strip().isdecimal():
                raise _bad_url("invalid connect_timeout option")
            limit = int(value) or None
        elif key == "port" and not all(map(_port_ok, value.split(","))):
            raise _bad_url("invalid port option")
        elif (
            key in ("host", "port")
            and hosts
            and value  # an empty one, or the port the URL has, changes nothing
            and not (key == "port" and all(name.endswith(f":{value}") for name in names))
            and not (key == "port" and "[" in hosts and len(names) > 1)  # host= below reads it
        ):  # asyncpg ignored it: a wrong server
            raise _bad_url(f"it has a {key} option next to a host: write one host:port")
        elif key in _SECURITY_OPTIONS:
            if value not in _SECURITY_OPTIONS[key]:
                raise _unsupported(key)
        elif key not in _IGNORED_OPTIONS:
            kept.append(option)
    if "[" in hosts and len(names) > 1:
        # Python's URL parser refuses most lists with an IPv6 address; asyncpg reads them here.
        kept = [option for option in [*kept, f"host={hosts}"] if option]
        hosts = ""
    query = "&".join(kept)
    base = f"{scheme}{slashes}{login}{at}{hosts}{slash}{path}"
    return base + (query and f"?{query}") + hash_ + fragment, limit


def _unsupported(option: str) -> DbConnectionError:
    error = DbConnectionError(
        f"the database URL asks for protection the asyncpg driver cannot give, with its {option} "
        "option. Remove the option; to be sure of the server, use sslmode=verify-full"
    )
    error.retryable = False
    return error


# Options asyncpg reads from the URL that hold no secret. Only these are named: with an
# unencoded '&' in a password, a piece of it can look like another option or its value.
_URL_OPTIONS = frozenset(
    [
        "host",
        "port",
        "dbname",
        "database",
        "user",
        "passfile",
        "options",
        "sslmode",
        "sslcert",
        "sslkey",
        "sslrootcert",
        "sslcrl",
        "ssl_min_protocol_version",
        "ssl_max_protocol_version",
        "sslnegotiation",
        "target_session_attrs",
        "krbsrvname",
        "gsslib",
        "service",
    ]
)


def _bad_option(url: str, message: str) -> str | None:
    """The known URL query option ``message`` names (R9-4)."""
    try:
        keys = [key for key, _ in parse_qsl(urlsplit(url).query)]
    except ValueError:
        return None
    for key in keys:
        if key in _URL_OPTIONS and re.search(rf"\b{key}\b", message):
            return key
    return None


def _is_closed(conn: asyncpg.Connection) -> bool:
    try:
        return conn.is_closed()
    except Exception:  # a detached pool proxy: its connection is gone
        return True


def _system_roots(url: str) -> bool:
    """Check the certificate files the URL names, and whether ``sslrootcert=system`` asks for
    the system's trust store. asyncpg's own errors blame the password or name no file."""
    try:
        options = dict(parse_qsl(urlsplit(url).query))
    except ValueError:
        return False  # asyncpg raises the error
    root = options.get("sslrootcert") or os.getenv("PGSSLROOTCERT")
    given = options.get("sslmode") or os.getenv("PGSSLMODE")
    # As in libpq: "system" is the default of no other mode, and refuses any weaker one.
    mode = (given or ("verify-full" if root == "system" else "prefer")).replace("_", "-")
    if root == "system":
        if mode != "verify-full":
            raise _bad_tls("sslrootcert=system needs sslmode=verify-full")
        for option in ("sslcert", "sslkey", "sslcrl"):
            if options.get(option):
                raise _bad_tls(f"sslrootcert=system cannot be used with {option}: give a file")
        for option in ("ssl_min_protocol_version", "ssl_max_protocol_version"):
            if options.get(option):
                raise _bad_tls(f"sslrootcert=system cannot be used with {option}")
        return True
    if mode not in ("require", "verify-ca", "verify-full"):
        return False
    files = {key: options.get(key) for key in ("sslcrl", "sslcert", "sslkey")}
    files["sslrootcert"] = root
    for option, path in files.items():
        if path and not (os.path.isfile(path) and os.access(path, os.R_OK)):
            raise _bad_tls(f"the {option} file {path!r} does not exist or cannot be read")
    # The service file may name the certificates (not PGSERVICE's: asyncpg does not read it).
    if not root and mode != "require" and not options.get("service"):
        default = os.path.expanduser("~/.postgresql/root.crt")
        if not os.path.isfile(default):
            raise _bad_tls(
                f"sslmode={mode} needs the certificate of the server's authority: add "
                "sslrootcert=/path/to/ca.crt, or sslrootcert=system with sslmode=verify-full "
                f"for a public one ({default!r} does not exist)"
            )
    return False


def _bad_tls(detail: str) -> DbConnectionError:
    error = DbConnectionError(f"could not connect: {detail}")
    error.retryable = False
    return error


def _host_list(url: str) -> list[tuple[str, int]]:
    """The hosts of a URL that names several, read as asyncpg does; else empty."""
    base, _, query = url.partition("#")[0].partition("?")
    options = dict(parse_qsl(query))
    names = base.partition("://")[2].partition("/")[0].rpartition("@")[2]
    ports: list[str] = []
    if names:
        names = unquote(names)
    else:
        names, ports = options.get("host", ""), options.get("port", "").split(",")
    hosts = names.split(",")
    if len(hosts) == 1:
        return []
    if not any(ports):
        ports = []
    defaults = ports or os.getenv("PGPORT", "5432").split(",")
    if len(defaults) == 1:
        defaults *= len(hosts)
    if len(defaults) != len(hosts):
        return []  # asyncpg raises the error
    found: list[tuple[str, int]] = []
    for name, default in zip(hosts, defaults, strict=True):
        split = re.fullmatch(r"(/.*|\[[^\]]+\]|[^:]*)(?::(\d*))?", name)
        port = default if ports or split is None or not split[2] else split[2]
        if split is None or not split[1] or not _port_ok(port):
            return []
        found.append((split[1].strip("[]"), int(port)))
    return found


async def _connect_any(
    url: str, connect: Callable[..., Awaitable[asyncpg.Connection]]
) -> asyncpg.Connection:
    """``connect(url)``, one host at a time if there are several: each has the whole
    connect_timeout, as in libpq. asyncpg has one limit for all, so a first host that did
    not answer used it up and the second was never tried."""
    hosts = _host_list(url)
    if not hosts:
        return await connect(url)
    wanted = dict(parse_qsl(urlsplit(url).query)).get("target_session_attrs") or os.getenv(
        "PGTARGETSESSIONATTRS"
    )
    # asyncpg takes any single host for "prefer-standby": a standby first, then any.
    rounds = ("standby", "any") if wanted == "prefer-standby" else (wanted,)
    failed: Exception | None = None
    for attrs in rounds:
        unfit: list[tuple[str, int]] = []
        for host, port in hosts:
            try:
                return await connect(url, host=[host], port=[port], target_session_attrs=attrs)
            except (OSError, pg.CannotConnectNowError, pg.TargetServerAttributeNotMatched) as exc:
                if isinstance(exc, pg.TargetServerAttributeNotMatched):
                    unfit.append((host, port))
                    failed = failed or exc
                else:
                    failed = exc
        hosts = unfit  # a dead host is not waited for again
    assert failed is not None
    raise failed


async def _connect(
    url: str,
    *,
    timeout: float | None,
    command_timeout: float | None = None,
    statement_cache_size: int,
    server_settings: Mapping[str, str] | None,
    connection_class: type[asyncpg.Connection] = asyncpg.Connection,
) -> asyncpg.Connection:
    """``asyncpg.connect()`` with its errors translated here, around nothing else: an
    ``on_connect`` hook can raise the same types, and its error must reach the user."""
    connect = partial(
        asyncpg.connect,
        # asyncpg's default waits 60 s on a hung server (R7). None: no limit.
        timeout=cast(float, timeout),
        command_timeout=command_timeout,
        statement_cache_size=statement_cache_size,
        # asyncpg refuses a number here: {"statement_timeout": 5000}
        server_settings={k: str(v) for k, v in (server_settings or {}).items()},
        connection_class=connection_class,
        ssl=_system_roots(url) or None,
    )
    try:
        return await _connect_any(url, connect)
    except (
        OSError,
        asyncpg.PostgresError,
        asyncpg.InterfaceError,
        pg.InternalClientError,  # no host fits target_session_attrs: one may, after a failover
        ValueError,
    ) as exc:
        # A refused certificate is a ValueError too, but no fault of the URL.
        if isinstance(exc, OSError) or not isinstance(exc, ValueError):
            # The URL is left out on purpose: it may contain a password.
            error = DbConnectionError(f"could not connect: {type(exc).__name__}: {exc}")
            # A wrong password or a missing database does not fix itself: the caller's
            # retry loop must not sleep and try again (R4).
            error.retryable = _retryable(exc)
            raise error from exc
        # A bad option (sslmode), or asyncpg's own URL parser ("bad query field") with
        # pieces of the URL in its message (R7-2): raised below, outside this block, so
        # the parser's error is not kept as __context__ either.
        malformed = _malformed(url, exc)
    raise malformed


# How long listen() waits for its test notification when connected through a pooler.
_PROBE_TIMEOUT = 2.0


async def _behind_pooler(conn: asyncpg.Connection) -> bool:
    """PgBouncer and other poolers report their own process ID at startup."""
    backend = cast(int, await conn.fetchval("SELECT pg_catalog.pg_backend_pid()"))
    return backend != conn.get_server_pid()


@final
class _Listener[T]:
    """The iterator ``db.listen()`` yields from. LISTENs on a connection of its own (never
    a pooled one: a pool resets it, and a pooler in transaction mode loses notifications).

    Notifications are queued by asyncpg's callback and decoded when read, so a ``decode``
    that raises fails that ``async for`` step only. A lost connection is noticed by
    asyncpg, or by a ``SELECT 1`` after ``keepalive`` quiet seconds (a dropped network sends
    no close); the queued notifications are read first, then the listener connects again,
    LISTENs again and yields ``Reconnected``."""

    def __init__(
        self,
        open_connection: Callable[[], Awaitable[tuple[asyncpg.Connection, float | None]]],
        channels: Sequence[str],
        decode: Callable[[str], T],
        max_queue: int,
        keepalive: float,
    ) -> None:
        self._open_connection = open_connection
        self._channels = tuple(channels)
        self._decode = decode
        self._max_queue = max_queue
        self._keepalive = keepalive
        self._queue: collections.deque[tuple[str, str, int]] = collections.deque()
        self._wake = asyncio.Event()
        self._conn: asyncpg.Connection | None = None
        # The connection _listen() is setting up: what it is sent after LISTEN is kept.
        self._starting: asyncpg.Connection | None = None
        self._lost = False
        self._overflow = False
        self._closed = False
        self._heard = 0.0  # when the server last gave a sign of life
        self._probing: asyncio.Task[None] | None = None
        self._reconnecting: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._conn = await self._listen()
        self._heard = time.monotonic()

    async def _listen(self) -> asyncpg.Connection:
        conn, limit = await self._open_connection()  # its connect_timeout holds here too
        self._starting = conn
        try:
            async with asyncio.timeout(limit):
                for channel in self._channels:  # asyncpg quotes the channel name
                    await conn.add_listener(channel, self._on_notify)
                conn.add_termination_listener(self._on_lost)
                pooled = await _behind_pooler(conn)
            if pooled:
                await self._check_delivery(conn, limit)
        except BaseException as exc:
            conn.terminate()
            # What it was sent goes with it: kept, it filled the queue of the next one, whose
            # Reconnected already says that notifications were missed.
            self._queue.clear()
            self._overflow = False
            if isinstance(exc, MizzleError) or not isinstance(exc, Exception):
                raise
            if isinstance(exc, TimeoutError):  # a lost connection: _reconnect() tries again
                raise DbConnectionError("the server did not answer LISTEN in time") from None
            raise _translate(exc, "LISTEN") from None
        finally:
            self._starting = None
        return conn

    async def _check_delivery(self, conn: asyncpg.Connection, limit: float | None) -> None:
        """Through a pooler, check that a notification sent from another connection
        arrives. PgBouncer in transaction mode drops them: the server session that ran
        LISTEN goes back to its pool, and notifications to an idle one are discarded."""
        channel = f"mizzle_probe_{uuid.uuid4().hex}"
        arrived = asyncio.Event()

        def on_probe(*_: object) -> None:
            arrived.set()

        sender, _ = await self._open_connection()
        try:
            async with asyncio.timeout(limit):
                await conn.add_listener(channel, on_probe)
                await sender.execute("SELECT pg_catalog.pg_notify($1, '')", channel)
        finally:
            sender.terminate()
        try:
            async with asyncio.timeout(_PROBE_TIMEOUT):
                await arrived.wait()
        except TimeoutError:
            raise DatabaseError(
                "listen() cannot receive notifications through this connection pooler: a "
                f"test notification did not arrive within {_PROBE_TIMEOUT:g}s (PgBouncer in "
                "transaction mode drops them). Pass listen(url=...) with a URL straight to "
                "PostgreSQL, or to the pooler in session mode"
            ) from None
        async with asyncio.timeout(limit):  # after an error, _listen() closes the connection
            await conn.remove_listener(channel, on_probe)

    def _on_notify(self, conn: object, pid: int, channel: str, payload: object, /) -> None:
        if conn is not self._conn and conn is not self._starting:
            return  # a connection given up on: its LISTENs are gone
        if self._overflow or len(self._queue) >= self._max_queue:
            # Nothing after a gap is kept: queued again, it hid the gap (G02).
            self._overflow = True
        else:
            self._queue.append((channel, str(payload), pid))
        self._heard = time.monotonic()
        self._wake.set()

    def _on_lost(self, conn: object, /) -> None:
        if conn is self._conn:
            self._lost = True
            self._wake.set()

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> Notification[T] | Reconnected:
        while True:
            if self._closed:  # read after the block: it would wait forever (H13-4)
                raise _listener_closed()
            if self._reconnecting is not None:
                # A task: it goes on while a caller reads with short timeouts.
                await asyncio.wait([self._reconnecting])  # close() may cancel it
                if self._closed:
                    continue
                done, self._reconnecting = self._reconnecting, None
                done.result()
                return Reconnected()
            if self._queue:
                channel, payload, pid = self._queue.popleft()
                return Notification(channel, payload, self._decode(payload), pid)
            if self._overflow:
                raise ListenerOverflow(
                    f"the listener fell {self._max_queue} notifications behind (max_queue); "
                    "later ones were not kept"
                )
            if self._lost:
                self._reconnecting = asyncio.create_task(self._reconnect())
                continue
            self._wake.clear()
            # The quiet time and the check go on while a caller reads with short timeouts.
            quiet = time.monotonic() - self._heard
            try:
                await asyncio.wait_for(self._wake.wait(), max(0.0, self._keepalive - quiet))
            except TimeoutError:
                if self._probing is None:
                    self._probing = asyncio.create_task(self._probe())
                await asyncio.wait([self._probing])  # close() may cancel it

    async def _probe(self) -> None:
        conn = self._conn
        try:
            if conn is not None:
                await conn.execute("SELECT 1", timeout=self._keepalive)
        except Exception:
            if conn is self._conn:
                self._lost = True
        finally:
            self._heard = time.monotonic()
            self._probing = None

    async def _reconnect(self) -> None:
        old, self._conn = self._conn, None
        if old is not None:
            old.terminate()
        delay = 0.2
        while True:
            # close() during a reconnect: its new connection was never closed (G03).
            if self._closed:
                raise _listener_closed()
            try:
                conn = await self._listen()
            except DbConnectionError as exc:
                if not exc.retryable:
                    raise  # a wrong password or a dropped database does not fix itself
                log.warning("mizzle: listen() could not reconnect (%s); retrying", exc)
            else:
                if self._closed:
                    conn.terminate()
                    raise _listener_closed()
                self._conn = conn
                self._lost = False
                self._heard = time.monotonic()
                return
            await asyncio.sleep(delay)
            delay = min(delay * 2, 10.0)

    async def close(self) -> None:
        self._closed = True
        self._wake.set()
        for task in (self._probing, self._reconnecting):
            if task is not None:
                task.cancel()
                if task.done() and not task.cancelled():
                    task.exception()  # seen: asyncio would log it
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            await asyncio.wait_for(conn.close(), 5.0)
        except Exception:
            conn.terminate()


class PostgresDriver:
    _pool: Pool[_PoolConnection]
    acquire_timeout: float | None
    last_acquire_ms: float
    _connect_one: Callable[[str | None], Awaitable[tuple[asyncpg.Connection, float | None]]] | None

    def __init__(
        self,
        pool: Pool[_PoolConnection],
        acquire_timeout: float | None = 30.0,
        connect_one: Callable[[str | None], Awaitable[tuple[asyncpg.Connection, float | None]]]
        | None = None,
    ) -> None:
        self._pool = pool
        self.acquire_timeout = acquire_timeout
        self.last_acquire_ms = 0.0
        self._connect_one = connect_one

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
        on_connect: Callable[[PostgresConnection], Awaitable[None]] | None = None,
        server_settings: Mapping[str, str] | None = None,
        connect_timeout: float = 10.0,
        acquire_timeout: float | None = 30.0,
    ) -> PostgresDriver:
        """``statement_cache_size=0`` is needed behind PgBouncer in transaction mode.
        ``max_idle`` closes connections unused for that many seconds (0 keeps them).
        ``on_connect`` runs on each new connection (session settings, ``search_path``);
        ``server_settings`` sets PostgreSQL GUCs for every connection."""

        async def init(conn: asyncpg.Connection) -> None:
            await _init_connection(conn)
            if isinstance(conn, _PoolConnection):
                conn.set_on_connect(on_connect)
                conn.set_reset_mode(reset_connections)
            if on_connect is not None:
                await _run_hook(on_connect, conn)

        async def open_pooled() -> _PoolConnection:
            conn = await _connect(
                url,
                timeout=open_timeout,
                command_timeout=query_timeout,
                statement_cache_size=statement_cache_size,
                server_settings=server_settings,
                connection_class=_PoolConnection,
            )
            try:
                await init(conn)
            except BaseException:
                conn.terminate()
                raise
            return cast(_PoolConnection, conn)

        url, open_timeout = _prepare_url(url, connect_timeout)
        # Ours, not asyncpg's: see pool.py. Its reset runs only when needed ("auto", after
        # a dirty statement) or every time ("always"), and re-runs on_connect.
        pool = Pool(
            open_pooled,
            _PoolConnection.clean,
            min_size=pool_min_size,
            max_size=pool_size,
            max_idle=max_idle,
        )
        await pool.start()

        async def connect_one(target: str | None) -> tuple[asyncpg.Connection, float | None]:
            """One connection outside the pool, set up as the pool's are, and its
            ``connect_timeout``."""
            link, limit = url, open_timeout
            if target:  # listen(url=...)
                link, limit = _prepare_url(target, connect_timeout)
            conn = await _connect(
                link,
                timeout=limit,
                statement_cache_size=statement_cache_size,
                server_settings=server_settings,
            )
            try:
                await _init_connection(conn)
                if on_connect is not None:
                    await _run_hook(on_connect, conn)
            except BaseException:
                conn.terminate()
                raise
            return conn, limit

        return cls(pool, acquire_timeout, connect_one)

    def acquire(self) -> _Acquire:
        return _Acquire(self._pool, self)

    def stats(self) -> PoolStats:
        size = self._pool.size()
        idle = self._pool.idle_size()
        return PoolStats(
            size=size,
            idle=idle,
            in_use=size - idle,
            max_size=self._pool.max_size,
            min_size=self._pool.min_size,
            wait_ms=self.last_acquire_ms,
        )

    def check_loop(self) -> None:
        """Raise the error of ``close()`` in the wrong event loop, before anything changes."""
        try:
            self._pool.check_loop()
        except PoolError as exc:
            raise DbConnectionError(f"could not close the pool: {exc}") from exc

    async def close(self) -> None:
        try:
            await self._pool.close()
        except PoolError as exc:  # called in another event loop
            raise DbConnectionError(f"could not close the pool: {exc}") from exc

    async def expire_connections(self) -> None:
        self._pool.expire()

    @asynccontextmanager
    async def listen[T](
        self,
        channels: Sequence[str],
        decode: Callable[[str], T],
        *,
        url: str | None = None,
        max_queue: int = 10_000,
        keepalive: float = 30.0,
    ) -> AsyncGenerator[_Listener[T]]:
        connect_one = self._connect_one
        if connect_one is None:
            raise QueryError("listen() needs a driver made with PostgresDriver.connect()")
        listener = _Listener(lambda: connect_one(url), channels, decode, max_queue, keepalive)
        await listener.start()
        try:
            yield listener
        finally:
            await listener.close()
