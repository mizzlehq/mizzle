"""Database and Session: the query API bound to a connection pool or one connection."""

from __future__ import annotations

import asyncio
import itertools
import logging
import math
import random
import time
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Generator,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    AsyncExitStack,
    aclosing,
    asynccontextmanager,
    contextmanager,
    nullcontext,
)
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Literal, Self, final, overload

from mizzle.core.compiler import CompiledQuery, Compiler
from mizzle.core.errors import (
    AfterCommitError,
    AfterRollbackError,
    DatabaseError,
    MizzleError,
    QueryError,
    QueryTimeout,
    SerializationFailure,
)
from mizzle.core.errors import ConnectionError as DbConnectionError
from mizzle.core.naming import Casing
from mizzle.core.query.base import Row, evolve
from mizzle.core.query.builder import QueryBuilder
from mizzle.core.query.insert import Insert, RowLike, as_mapping, prepare_row
from mizzle.core.query.relational import RelationalStatement
from mizzle.core.query.select import SelectBase
from mizzle.core.schema.column import ColumnBase
from mizzle.core.schema.table import Table, validate_tables
from mizzle.core.schema.view import View
from mizzle.core.sql.alias import real_table
from mizzle.core.sql.nodes import Identifier, Node, Raw
from mizzle.core.sql.raw import sql as sql_raw
from mizzle.dialects.base import (
    Connection,
    CopyFormat,
    CopyOutput,
    Dialect,
    Driver,
    IsolationLevel,
    Notification,
    PoolStats,
    Reconnected,
    ResetMode,
)
from mizzle.dialects.mysql.driver import MySQLDriver
from mizzle.dialects.postgres import PostgresDialect
from mizzle.dialects.postgres.driver import PostgresDriver
from mizzle.dialects.postgres.types import CustomColumn
from mizzle.tracing import OpenTelemetryTracer, Tracer

log = logging.getLogger("mizzle")
# Seconds a replica that failed to give a connection is skipped.
_REPLICA_PAUSE = 30.0

_ENDED = (
    "this transaction has ended; run the statement inside its "
    "`async with db.transaction()` block, or on db"
)
_BROKEN = (
    "a savepoint of this transaction was cancelled during its ROLLBACK TO / RELEASE, so "
    "its state is unknown; the transaction must roll back"
)
_OUT_OF_ORDER = (
    "a savepoint ended while one opened inside it was still open, so the state of the "
    "transaction is unknown; it must roll back"
)
_OPEN_SAVEPOINT = (
    "a savepoint opened by a task this block started is still open, so the block was "
    "rolled back; await such tasks inside the block"
)
_OTHER_TASK = (
    "another task has a savepoint open on this transaction; while it is open, only the "
    "task that opened it may use the transaction. Await the savepoint first, or give "
    "each task its own transaction"
)
_IN_OUTPUT = (
    "copy_to() is still running on this transaction, so its output cannot run statements "
    "there: they would wait for each other. Use another transaction, or run them after it"
)
_ISOLATION_LEVELS: tuple[IsolationLevel, ...] = (
    "read committed",
    "repeatable read",
    "serializable",
)


type _Hook = Callable[[], Awaitable[None]]


@final
class _Frame:
    """A transaction (the first frame) or a savepoint in it: the task that opened it (None:
    any task may use it) and the hooks of savepoints released inside it, which run when
    it commits or rolls back."""

    __slots__ = ("commits", "owner", "rollbacks")

    def __init__(self, owner: asyncio.Task[object] | None) -> None:
        self.owner = owner
        self.commits: list[_Hook] = []
        self.rollbacks: list[_Hook] = []


# The copy_to() calls (see _Tx.copying) whose output runs here, or in a task it started.
_COPYING: ContextVar[tuple[object, ...]] = ContextVar("mizzle_copying", default=())


@final
class _Tx:
    """The state a transaction's sessions (its views) share."""

    __slots__ = ("closed", "copying", "frames")

    def __init__(self) -> None:
        self.frames = [_Frame(None)]  # the transaction, then its open savepoints
        self.closed: str | None = None  # why statements are refused
        self.copying: object = None  # the copy_to() that runs


def _count_ok(value: object, minimum: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


def _duration_ok(value: object, *, allow_zero: bool = False) -> bool:
    if not isinstance(value, int | float) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value) and (value >= 0 if allow_zero else value > 0)
    except OverflowError:  # an integer too large to express in seconds
        return False


def _timeout_ok(seconds: float | None) -> bool:
    return seconds is None or _duration_ok(seconds)


def _busy(driver: Driver) -> bool:
    """Every pooled connection is handed out: the server is fine, just loaded (R4-7)."""
    stats = driver.stats()
    return stats.in_use >= stats.max_size


def _commit_unknown(error: BaseException) -> bool:
    """Whether ``error``, raised while COMMIT was in flight, leaves its outcome unknown."""
    return isinstance(error, asyncio.CancelledError | DbConnectionError | QueryTimeout)


@dataclass(frozen=True)
class QueryEvent:
    """Passed to the ``logger`` hook after every statement. ``params`` is None unless
    ``log_params=True``: parameter values may hold passwords or personal data. ``tags``
    are the key/values set with ``Session.tag()``."""

    sql: str
    params: tuple[object, ...] | None
    duration_ms: float
    error: BaseException | None
    tags: Mapping[str, object] = field(default_factory=lambda: {})


type QueryLogger = Callable[[QueryEvent], None]
type _CallKind = Literal["fetch", "execute", "dicts"]


async def _run_commit_hooks(hooks: Sequence[Callable[[], Awaitable[None]]]) -> None:
    """Run every after-commit hook; a failure is reported without suggesting the write failed.

    One failing hook must not hide the others (B6): all of them run, and the first error is
    the cause of the ``AfterCommitError``; later errors are only logged.
    """
    error: BaseException | None = None
    cancel: asyncio.CancelledError | None = None
    for hook in hooks:
        try:
            await hook()
        except asyncio.CancelledError as exc:
            cancel = cancel or exc
        except Exception as exc:
            log.error("mizzle: an after_commit hook failed", exc_info=exc)
            if error is None:
                error = exc
    if cancel is not None:
        cancel.add_note("the transaction was committed before this error")
        raise cancel
    if error is not None:
        raise AfterCommitError(
            "an after_commit hook failed after the transaction committed; the data is saved. "
            "Do not retry the transaction."
        ) from error


async def _run_rollback_hooks(
    hooks: Sequence[Callable[[], Awaitable[None]]], original: BaseException
) -> None:
    """Run after-rollback hooks without replacing the error that caused the rollback.

    The hook error is chained with its traceback (``AfterRollbackError.__cause__``) and
    attached to the original as context. When the original already has a context, or hides
    it (``raise X from Y`` sets ``__suppress_context__``, B40), a note is added instead.
    """
    error: BaseException | None = None
    cancel: asyncio.CancelledError | None = None
    for hook in hooks:
        try:
            await hook()
        except asyncio.CancelledError as exc:
            cancel = cancel or exc
        except Exception as exc:
            log.error("mizzle: an after_rollback hook failed", exc_info=exc)
            if error is None:
                error = exc
    if cancel is not None:
        raise cancel
    if error is None:
        return
    if error.__context__ is original:
        # The hook ran while ``original`` was being handled; keeping that link would make the
        # chain a cycle (original -> AfterRollbackError -> hook error -> original).
        error.__context__ = None
    hook_error = AfterRollbackError(f"an after_rollback hook failed: {error}")
    hook_error.__cause__ = error  # keep the hook's traceback reachable
    if original.__context__ is None and not original.__suppress_context__:
        original.__context__ = hook_error
    else:
        original.add_note(f"an after_rollback hook also failed: {error!r}")


class Session(QueryBuilder):
    """Query API. ``Database`` runs each statement on a pooled connection; inside
    ``transaction()`` a Session is bound to one connection.

    With read replicas, lock-free selects and relational queries outside a transaction go
    to a replica (in turn); everything else goes to the primary."""

    _dialect: Dialect
    _driver: Driver | None
    _replicas: tuple[Driver, ...]
    _next_replica: itertools.count[int]
    # A replica that failed to give a connection, and when it may be tried again (R7).
    _replica_down: dict[Driver, float]
    _use_primary: bool
    _timeout: float | None
    _casing: Casing | None
    _logger: QueryLogger | None
    _log_params: bool
    _slow_query_ms: float | None
    _tracer: Tracer | None
    _tags: Mapping[str, object]
    _conn: Connection | None
    _lock: asyncio.Lock
    # Open savepoints and their hooks. A savepoint belongs to the task that opened it:
    # while it is open, another task's statement would be undone with it, so
    # it is refused (B39, C11).
    _tx: _Tx
    # False on insert_many's private view: its hidden savepoint holds the statement lock
    # throughout, so a sibling task's statement waits instead of being refused (R5-2).
    _owns_savepoints: bool = True

    def __init__(
        self,
        *,
        dialect: Dialect,
        driver: Driver | None,
        casing: Casing | None = None,
        logger: QueryLogger | None = None,
        log_params: bool = False,
        slow_query_ms: float | None = None,
        tracer: Tracer | None = None,
        tags: Mapping[str, object] | None = None,
        connection: Connection | None = None,
        replicas: Sequence[Driver] = (),
    ) -> None:
        super().__init__(self)
        self._dialect = dialect
        self._driver = driver
        self._replicas = tuple(replicas)
        self._next_replica = itertools.count()
        self._replica_down = {}
        self._use_primary = False
        self._timeout = None
        self._casing = casing
        self._logger = logger
        self._log_params = log_params
        self._slow_query_ms = slow_query_ms
        self._tracer = tracer
        self._tags = dict(tags) if tags else {}
        self._conn = connection
        # One connection runs one statement at a time; the lock lets asyncio.gather()
        # inside a transaction queue up instead of failing.
        self._lock = asyncio.Lock()
        self._tx = _Tx()

    # -- Runner protocol --------------------------------------------------------------

    @property
    def casing(self) -> Casing | None:
        return self._casing

    def compile(self, node: Node) -> CompiledQuery:
        return self._dialect.compiler(self._casing).compile(node)

    def fetch(self, query: CompiledQuery, *, read_only: bool = False) -> Awaitable[list[Row]]:
        # A write anywhere in the query (FOR UPDATE, or a data-modifying CTE) needs the
        # primary and must never be retried.
        return self._call(query, "fetch", read_only and query.pure_read)

    def run(self, query: CompiledQuery) -> Awaitable[int]:
        return self._call(query, "execute")

    async def stream(
        self, query: CompiledQuery, batch_size: int, *, read_only: bool = False
    ) -> AsyncGenerator[list[Row]]:
        if not _count_ok(batch_size, 1):
            raise QueryError("stream() needs batch_size >= 1")
        safe = query.session_safe
        # Traced per batch, not around the loop: a span made current here stayed current in
        # the caller between batches and after a break, and its token was reset from
        # another context when the generator was finalized (C16).
        paused = [0.0]
        with self._logged(query, trace=False, paused=paused):
            if self._conn is not None:
                # Locked per batch, not for the whole loop: its body may run other
                # statements in the same transaction.
                cursor = self._conn.cursor(
                    query.sql, query.params, batch_size, self._timeout, session_safe=safe
                )
                async with aclosing(cursor) as batches:
                    while True:
                        self._check_savepoint_owner()  # at once, not once the lock is free
                        async with self._lock:
                            self._check_savepoint_owner()
                            with self._span(query):
                                batch = await anext(batches, None)
                        if batch is None:
                            return
                        handed = time.perf_counter()
                        try:
                            yield batch
                        finally:
                            paused[0] += time.perf_counter() - handed
            try:
                # Cursors only live inside a transaction; it ends (and closes the cursor)
                # when the loop ends, breaks or is cancelled.
                async with (
                    self._connection(read_only and query.pure_read) as conn,
                    conn.transaction(timeout=self._timeout),
                ):
                    cursor = conn.cursor(
                        query.sql, query.params, batch_size, self._timeout, session_safe=safe
                    )
                    async with aclosing(cursor) as batches:
                        while True:
                            with self._span(query):
                                batch = await anext(batches, None)
                            if batch is None:
                                return
                            handed = time.perf_counter()
                            try:
                                yield batch
                            finally:
                                paused[0] += time.perf_counter() - handed
            except DbConnectionError as lost:
                await self._after_lost_connection(query, False, lost)  # never resumed mid-stream
                raise

    # -- public API -------------------------------------------------------------------

    async def execute(self, statement: Raw) -> list[dict[str, object]]:
        """Run raw SQL built with ``sql(...)``; rows come back as dicts."""
        compiled = self.compile(statement)
        if compiled.has_placeholders:
            raise QueryError("execute() does not take placeholders")
        return await self._call(compiled, "dicts")

    async def executemany(self, statement: Raw, params: Sequence[Sequence[object]]) -> int:
        """Run one statement (with ``$1``, ``$2``, ... placeholders) for each parameter set,
        pipelined in as few round trips as there can be. Returns how many sets ran. For
        inserting many rows prefer ``insert_many()``."""
        compiled = self.compile(statement)
        if compiled.params or compiled.has_placeholders:
            raise QueryError(
                "executemany() takes plain SQL with $1, $2, ... placeholders and their values"
            )
        with self._logged(compiled):
            try:
                async with self._connection() as conn:
                    return await conn.executemany(compiled.sql, params, self._timeout)
            except DbConnectionError as lost:
                await self._after_lost_connection(compiled, False, lost)
                raise

    async def explain(self, statement: Node, *, analyze: bool = False) -> list[dict[str, object]]:
        """The query plan (``EXPLAIN``) as rows of dicts, one per plan line.

        ``analyze=True`` adds real row counts and timings but runs ``statement``, so only
        selects are allowed."""
        compiled = self.compile(statement)
        if compiled.has_placeholders:
            raise QueryError("explain() does not take placeholders; inline the values instead")
        is_read = isinstance(statement, SelectBase | RelationalStatement)
        if analyze and (not is_read or compiled.writes):
            # Plain selects only: analyze runs the statement, and a data-modifying CTE writes.
            raise QueryError("explain(analyze=True) runs the statement; only selects are allowed")
        options = "ANALYZE, " if analyze else ""
        prefix = f"EXPLAIN ({options}FORMAT TEXT)"
        if self._dialect.name == "sqlite":
            if analyze:
                raise QueryError("SQLite does not support EXPLAIN ANALYZE")
            prefix = "EXPLAIN QUERY PLAN"
        elif self._dialect.name == "mysql":
            prefix = "EXPLAIN ANALYZE" if analyze else "EXPLAIN FORMAT=TREE"
        explained = CompiledQuery(
            f"{prefix} {compiled.sql}",
            compiled.params,
            compiled.placeholders,
            compiled.raw,
            compiled.locking,
            compiled.dynamic,
            compiled.opaque,
            compiled.writes,
        )
        return await self._call(explained, "dicts", is_read and compiled.pure_read)

    def _need_postgres(self, what: str) -> None:
        if (name := self._dialect.name) != "postgresql":
            raise QueryError(f"{_NAMES.get(name, name)} does not support {what}")

    async def refresh(self, view: type[View], *, concurrently: bool = False) -> None:
        """``REFRESH MATERIALIZED VIEW``. ``concurrently=True`` keeps the view readable
        meanwhile; it needs a unique index on the view."""
        self._need_postgres("materialized views")
        if not view.__materialized__:
            raise QueryError(f"{view.__name__} is not a materialized view")
        info = view.__table__
        name: list[str | Node] = [Identifier(info.name)]
        if info.schema is not None:
            name[:0] = [Identifier(info.schema), "."]
        how = "CONCURRENTLY " if concurrently else ""
        await self.execute(Raw((f"REFRESH MATERIALIZED VIEW {how}", *name)))

    async def notify(self, channel: str, payload: object = "") -> None:
        """``NOTIFY channel``: a ``str`` payload is sent as it is, anything else as JSON. In
        a transaction it is delivered when the transaction commits, and not at all if it
        rolls back."""
        self._need_postgres("NOTIFY")
        _check_channel(channel)
        if payload is None:  # as a parameter it is NULL, and pg_notify() sends '' for it
            payload = "null"
        if isinstance(payload, str):
            if len(payload.encode()) >= _MAX_PAYLOAD:
                raise QueryError(f"a NOTIFY payload must be under {_MAX_PAYLOAD} bytes")
            await self.execute(sql_raw("SELECT pg_catalog.pg_notify({}, {})", channel, payload))
        else:  # the jsonb codec writes it (exact Decimals); jsonb prints it compactly
            await self.execute(
                sql_raw(
                    "SELECT pg_catalog.pg_notify({}, {}::pg_catalog.jsonb::pg_catalog.text)",
                    channel,
                    payload,
                )
            )

    async def copy_into(
        self,
        table: type[Table],
        rows: Iterable[RowLike],
        *,
        columns: Sequence[ColumnBase] | None = None,
    ) -> int:
        """Bulk load ``rows`` with ``COPY``, much faster than INSERT for many rows; returns
        the row count. Rows are dicts or models, checked like ``insert().values()``. Every
        row sets the same columns: ``columns`` (default: those the first row sets); the
        others get their ``default_fn``, else their database default. All rows or none
        are stored. A table with a ``custom()``, vector or MAC address column is loaded with
        ``insert_many()`` instead (COPY sends binary values, which those types may not
        have)."""
        it = iter(rows)
        try:
            first = next(it)
        except StopIteration:
            return 0
        # COPY has no AS clause. Keep the alias for column validation only (B27).
        info = real_table(table).__table__
        # Each row becomes a dict once: a model's serializers run once, and one that
        # drains an iterator gave [] the second time (B16).
        first_values = as_mapping(first, table)
        rest = (as_mapping(row, table) for row in it)
        if self._dialect.name != "postgresql" or any(_text_only(c) for c in info.columns.values()):
            # columns= is checked first, and holds for every row, as with COPY (B13, B14).
            # A default_fn column may be left out: insert_many() runs it, as COPY does (B15).
            made = {a for a, c in info.columns.items() if c.default_factory is not None}
            if columns is None:
                attrs = (*first_values, *(a for a in made if a not in first_values))
                needed = tuple(a for a in first_values if a not in made)
            else:
                attrs = _copy_attrs(table, columns)
                needed = tuple(c.attr for c in columns if c.attr not in made)
            rows = _same_columns(itertools.chain((first_values,), rest), attrs, needed)
            return await self.insert_many(table, rows)
        # The first row is prepared once: its Python defaults ran twice when it was
        # prepared again to be sent (B08).
        prepared = prepare_row(table, first_values)
        attrs = _copy_attrs(table, columns) if columns is not None else tuple(prepared)
        if not attrs:
            raise QueryError("copy_into() needs at least one column")
        names = [info.columns[a].db_name(self._casing) for a in attrs]
        compiled = CompiledQuery(f"COPY {info.name} ({', '.join(names)}) FROM STDIN", (), ())
        records = _copy_records(table, first_values, prepared, rest, attrs)
        with self._logged(compiled):
            try:
                async with self._connection() as conn:
                    return await conn.copy_records(
                        info.name, info.schema, names, records, self._timeout
                    )
            except DbConnectionError as lost:
                await self._after_lost_connection(compiled, False, lost)
                raise

    async def copy_to(
        self,
        query: Node,
        output: CopyOutput,
        *,
        format: CopyFormat = "csv",
        header: bool = False,
    ) -> int:
        """Export the rows of ``query`` (a select, a relational query or ``sql(...)``) with
        ``COPY (query) TO STDOUT`` into ``output``: a file path, a binary file, or
        ``async def write(chunk: bytes)``. Returns the row count. Plain selects read from a
        replica, like other reads. COPY takes no bind parameters, so the query's values are
        written into its text: they show in ``pg_stat_activity`` and server logs."""
        compiled = self.compile(query)
        if compiled.has_placeholders:
            raise QueryError("copy_to() does not take placeholders")
        read_only = isinstance(query, SelectBase | RelationalStatement) and compiled.pure_read
        with self._logged(compiled):
            try:
                async with self._connection(read_only) as conn:
                    this = object()
                    if self._conn is not None:
                        self._tx.copying = this
                    copying = _COPYING.set((*_COPYING.get(), this))
                    try:
                        return await conn.copy_out(
                            compiled.sql,
                            compiled.params,
                            output,
                            format,
                            header,
                            self._timeout,
                            session_safe=compiled.session_safe,
                        )
                    finally:
                        _COPYING.reset(copying)
                        self._tx.copying = None
            except DbConnectionError as lost:
                await self._after_lost_connection(compiled, False, lost)
                raise

    @overload
    async def insert_many[T: Table](
        self,
        table: type[T],
        rows: Iterable[RowLike],
        *,
        batch_size: int | None = None,
        returning: Literal[False] = False,
        on_conflict: Insert[T] | None = None,
    ) -> int: ...
    @overload
    async def insert_many[T: Table](
        self,
        table: type[T],
        rows: Iterable[RowLike],
        *,
        batch_size: int | None = None,
        returning: Literal[True],
        on_conflict: Insert[T] | None = None,
    ) -> list[T]: ...
    async def insert_many[T: Table](
        self,
        table: type[T],
        rows: Iterable[RowLike],
        *,
        batch_size: int | None = None,
        returning: bool = False,
        on_conflict: Insert[T] | None = None,
    ) -> int | list[T]:
        """INSERT any number of rows, in as few statements as the bind parameter limit
        (32767) allows, inside one transaction: all rows or none. ``batch_size`` caps the
        rows per statement. Returns the row count, or the rows with ``returning=True``.

        ``on_conflict`` is an insert without values whose conflict clause every statement
        gets: ``on_conflict=db.insert(Users).on_conflict_do_nothing(Users.email)`` or
        ``.on_conflict_do_update(...)``. Rows skipped by DO NOTHING are not counted or
        returned. Two rows with the same key in one batch fail with DO UPDATE (PostgreSQL
        cannot update a row twice in one statement)."""
        if batch_size is not None and not _count_ok(batch_size, 1):
            raise QueryError("insert_many() needs batch_size >= 1")
        template = Insert[T](self, table) if on_conflict is None else on_conflict
        if template.table is not table:
            raise QueryError(f"on_conflict must be an insert into {table.__name__}")
        if template.rows:
            raise QueryError("on_conflict must not have values(); pass the rows to insert_many()")
        if template.source is not None:
            # Its query's rows were inserted instead of the given ones (B07).
            raise QueryError(
                "on_conflict must not use from_select(); pass the rows to insert_many()"
            )
        if self._conn is None:
            return await self._insert_rows(template, table, rows, batch_size, returning)
        # In a transaction, its hidden savepoint holds the statement lock from SAVEPOINT to
        # RELEASE: a sibling task's statement (asyncio.gather) waits for it (R5-2).
        self._check_savepoint_owner()
        async with self._lock:
            self._check_savepoint_owner()
            session = self._view()
            session._lock = asyncio.Lock()
            session._owns_savepoints = False
            return await session._insert_rows(template, table, rows, batch_size, returning)

    async def _insert_rows[T: Table](
        self,
        template: Insert[T],
        table: type[T],
        rows: Iterable[RowLike],
        batch_size: int | None,
        returning: bool,
    ) -> int | list[T]:
        count = 0
        inserted: list[T] = []
        async with self.transaction() as tx:
            template = evolve(template, runner=tx)
            # Bind parameters the conflict clause takes (DO UPDATE SET values, WHERE).
            no_values: dict[str, object] = {}
            sizing = evolve(template, rows=(no_values,))
            conflict = template.conflict
            if conflict is not None and conflict.action != "nothing":
                # Each Python hook binds one value. Reserve its slot without
                # running it for the dummy row (even on empty input, B23).
                values = dict(conflict.set_)
                for attr, column in table.__table__.columns.items():
                    if callable(column.on_update_value):
                        values.setdefault(attr, None)
                sizing = evolve(sizing, conflict=replace(conflict, set_=values))
            reserved = len(tx.compile(sizing).params)
            compiler = self._dialect.compiler(self._casing)
            if returning and compiler.returning_rows is not None:
                batch_size = min(batch_size or compiler.returning_rows, compiler.returning_rows)
            allow_identity = template.overriding is not None
            batches = _insert_batches(
                table,
                rows,
                batch_size,
                reserved,
                allow_identity,
                compiler=compiler,
                params_of=lambda node: len(tx.compile(node).params),
            )
            for batch in batches:
                insert = evolve(template, rows=batch)
                if returning:
                    inserted += await insert.returning()
                else:
                    count += await insert
        return inserted if returning else count

    async def ping(self, timeout: float = 5.0) -> bool:
        """``True`` when the database answers a trivial query, ``False`` when it cannot be
        reached or does not answer within ``timeout`` seconds. For readiness probes; runs
        ``SELECT 1`` on the primary. A hung server returns False instead of raising or
        waiting forever (C17)."""
        try:
            async with asyncio.timeout(timeout):
                await self._call(CompiledQuery("SELECT 1", (), ()), "execute")
        except (DbConnectionError, QueryTimeout, TimeoutError):
            return False
        return True

    def pool_stats(self) -> PoolStats:
        """Connection-pool counters for the primary pool (see ``PoolStats``)."""
        return self._require_driver().stats()

    @property
    def primary(self) -> Session:
        """This session with every query sent to the primary, e.g. to read your own
        writes when replicas may lag: ``await db.primary.select().from_(Users)``."""
        view = self._view()
        view._use_primary = True
        return view

    def with_timeout(self, seconds: float | None) -> Session:
        """This session with a different statement timeout (None: the pool default).
        A statement that runs longer is cancelled and raises ``QueryTimeout``."""
        if not _timeout_ok(seconds):
            raise QueryError("with_timeout() needs seconds > 0 or None")  # R4-6
        view = self._view()
        view._timeout = seconds
        return view

    def tag(self, **tags: object) -> Session:
        """This session with key/values attached to every statement it runs (a request id,
        a route, a user): they arrive on the ``logger`` QueryEvent and on tracer spans. The
        original session is unchanged, and tags merge with any already set::

            db.tag(request_id=rid).insert(Users).values(...)
        """
        view = self._view()
        view._tags = {**self._tags, **tags}
        return view

    async def retry[R](
        self, fn: Callable[[], Awaitable[R]], *, attempts: int = 3, backoff: float = 0.05
    ) -> R:
        """Call ``fn`` again when it raises ``SerializationFailure`` (a serialization
        conflict, a deadlock or a locked SQLite database), waiting a little longer each time.
        ``fn`` should run its own whole transaction, so each attempt starts fresh::

            async def transfer() -> None:
                async with db.transaction("serializable") as tx: ...

            await db.retry(transfer)
        """
        if self._conn is not None:
            raise QueryError("retry() inside a transaction cannot work: the transaction is aborted")
        if not _count_ok(attempts, 1):
            raise QueryError("retry() needs attempts >= 1")
        if not _duration_ok(backoff, allow_zero=True):
            raise QueryError("retry() needs a finite backoff >= 0")
        for attempt in itertools.count(1):
            try:
                return await fn()
            except SerializationFailure:
                if attempt >= attempts:
                    raise
                # Exponential backoff with jitter so conflicting callers spread out.
                await asyncio.sleep(backoff * 2.0 ** (attempt - 1) * random.uniform(0.5, 1.5))
        raise AssertionError("unreachable")

    @asynccontextmanager
    async def transaction(
        self,
        isolation: IsolationLevel | None = None,
        *,
        readonly: bool = False,
        after_commit: Callable[[], Awaitable[None]] | None = None,
        after_rollback: Callable[[], Awaitable[None]] | None = None,
    ) -> AsyncGenerator[Session]:
        """Commit on success, roll back on error. Nested calls create savepoints.

        ``after_commit`` runs only once the data is committed, and ``after_rollback`` after
        a rollback, both outside the transaction: use them for side effects (send an email,
        enqueue a job) that must not happen when the transaction did not commit.

        Hook errors do not change what happened to the data:

        - an ``after_commit`` hook that raises is re-raised as
          :class:`AfterCommitError` naming it, because the write *did* commit and a caller
          must not treat the failure as "nothing was saved" and retry;
        - an ``after_rollback`` hook that raises does not replace the original error: the
          original is re-raised, and the hook's error is attached as its context (or, when
          the original already has a context, as a note on it).
        """
        if isolation is not None and isolation not in _ISOLATION_LEVELS:
            raise QueryError(  # not a bare KeyError from the driver (R4-5)
                f"unknown isolation level {isolation!r}; use one of {', '.join(_ISOLATION_LEVELS)}"
            )
        if self._conn is not None:
            if isolation is not None or readonly:
                raise QueryError("isolation and readonly apply to the outermost transaction only")
            frame = _Frame(asyncio.current_task() if self._owns_savepoints else None)
            savepoint = self._conn.transaction()
            with self._transaction_span(isolation):
                # SAVEPOINT, RELEASE and ROLLBACK TO run under the statement lock, so they
                # never overlap another task's statement (C11).
                self._check_savepoint_owner()
                async with self._lock:
                    self._check_savepoint_owner()
                    await savepoint.__aenter__()
                    self._tx.frames.append(frame)
                error: BaseException | None = None
                try:
                    yield self
                except BaseException as exc:
                    error = exc
                try:
                    cancel = await self._end_savepoint(savepoint, frame, error)
                except BaseException as original:
                    # Savepoints released inside this one are undone with it: their
                    # after_rollback hooks run now (B37); no after_commit hook ever does.
                    hooks = [*frame.rollbacks, *([after_rollback] if after_rollback else [])]
                    await _run_rollback_hooks(hooks, original)
                    raise
            # Released, not committed: its hooks run when the enclosing one ends (R2, B6).
            parent = self._tx.frames[-1]
            parent.commits += [*frame.commits, *([after_commit] if after_commit else [])]
            parent.rollbacks += [*frame.rollbacks, *([after_rollback] if after_rollback else [])]
            if cancel is not None:
                raise cancel
            return
        driver = self._require_driver()
        deferred: list[_Hook] = []
        rollbacks: list[_Hook] = []
        started = committing = done = False
        with self._transaction_span(isolation):
            try:
                async with driver.acquire() as conn:
                    tx = Session(
                        dialect=self._dialect,
                        driver=driver,
                        casing=self._casing,
                        logger=self._logger,
                        log_params=self._log_params,
                        slow_query_ms=self._slow_query_ms,
                        tracer=self._tracer,
                        tags=self._tags,
                        connection=conn,
                    )
                    tx._timeout = self._timeout
                    deferred = tx._tx.frames[0].commits
                    rollbacks = tx._tx.frames[0].rollbacks
                    block = conn.transaction(isolation, readonly, self._timeout)
                    await block.__aenter__()
                    started = True
                    error = None
                    try:
                        yield tx
                    except BaseException as exc:
                        error = exc
                    # Wait for any sibling statement to finish. Cancellation before
                    # COMMIT means roll back, even if it arrived waiting for the lock.
                    cancel = await tx._acquire_end_lock()
                    try:
                        end_error = cancel if cancel is not None else error
                        # A task's savepoint is still open (or one was interrupted):
                        # committing would keep rows it may yet undo (R4-1, R4-2).
                        refused = tx._tx.closed or (
                            _OPEN_SAVEPOINT if len(tx._tx.frames) > 1 else None
                        )
                        # No statement may run on a released or autocommitting connection.
                        tx._tx.closed = _ENDED
                        if end_error is None and refused is not None:
                            end_error = QueryError(refused)
                        if end_error is not None:
                            if not await block.__aexit__(
                                type(end_error), end_error, end_error.__traceback__
                            ):
                                raise end_error
                        else:
                            committing = True
                            await block.__aexit__(None, None, None)
                    finally:
                        tx._lock.release()
                    done = True
            except BaseException as original:
                if committing and not done and _commit_unknown(original):
                    # Cancelled or disconnected while COMMIT was in flight: the server may
                    # have committed or not, so neither hook list runs (R5).
                    original.add_note(
                        "COMMIT was interrupted: the transaction may or may not have been "
                        "committed, so no after_commit or after_rollback hook ran"
                    )
                    raise
                if done:
                    # COMMIT succeeded; the error (a cancel, a timeout) came while the
                    # connection was being released. The data is saved, so the commit hooks
                    # run and the rollback hooks do not (B36). The error still propagates.
                    if after_commit is not None:
                        deferred.append(after_commit)
                    try:
                        await _run_commit_hooks(deferred)
                    except AfterCommitError as hook_error:
                        original.add_note(f"an after_commit hook also failed: {hook_error}")
                    original.add_note("the transaction was committed before this error")
                    raise
                hooks = [*rollbacks, *([after_rollback] if after_rollback is not None else [])]
                deferred.clear()
                rollbacks.clear()
                if started:  # BEGIN never ran (no connection): nothing was rolled back (C15)
                    await _run_rollback_hooks(hooks, original)
                raise
        if after_commit is not None:
            deferred.append(after_commit)
        await _run_commit_hooks(deferred)

    @property
    def dialect(self) -> Dialect:
        return self._dialect

    @property
    def driver(self) -> Driver:
        """The connection pool (raises if not connected)."""
        return self._require_driver()

    # -- internals --------------------------------------------------------------------

    def _swap_drivers(self, driver: Driver | None, replicas: Sequence[Driver] = ()) -> list[Driver]:
        old = [*([self._driver] if self._driver else []), *self._replicas]
        self._driver, self._replicas = driver, tuple(replicas)
        return old

    def _view(self) -> Session:
        view = Session(
            dialect=self._dialect,
            driver=self._driver,
            casing=self._casing,
            logger=self._logger,
            log_params=self._log_params,
            slow_query_ms=self._slow_query_ms,
            tracer=self._tracer,
            tags=self._tags,
            connection=self._conn,
            replicas=self._replicas,
        )
        # Shared, so a view of a transaction still runs one statement at a time, and so
        # hooks registered through a view land in the transaction's queues (B3).
        view._lock = self._lock
        view._tx = self._tx
        view._next_replica = self._next_replica
        view._replica_down = self._replica_down
        view._use_primary = self._use_primary
        view._timeout = self._timeout
        return view

    def _require_driver(self) -> Driver:
        if self._driver is None:
            raise MizzleError("database is not connected; use await Database.connect(url)")
        return self._driver

    def _connection(self, read_only: bool = False) -> AbstractAsyncContextManager[Connection]:
        if self._conn is not None:
            return self._locked(self._conn)
        primary = self._require_driver()
        if not read_only or self._use_primary or not self._replicas:
            return primary.acquire()  # the common case: no extra wrapper
        now = time.monotonic()
        for _ in self._replicas:
            replica = self._replicas[next(self._next_replica) % len(self._replicas)]
            if self._replica_down.get(replica, 0.0) <= now:
                return self._replica_connection(replica, primary)
        return primary.acquire()  # every replica is down

    @asynccontextmanager
    async def _locked(self, conn: Connection) -> AsyncGenerator[Connection]:
        self._check_savepoint_owner()  # at once, not once the lock is free
        async with self._lock:
            self._check_savepoint_owner()
            yield conn

    async def _acquire_end_lock(self) -> asyncio.CancelledError | None:
        """Finish transaction cleanup before propagating cancellation to the caller."""
        cancel: asyncio.CancelledError | None = None
        while True:
            try:
                await self._lock.acquire()
                break
            except asyncio.CancelledError as exc:
                cancel = exc
        return cancel

    async def _end_savepoint(
        self,
        savepoint: AbstractAsyncContextManager[None],
        frame: _Frame,
        error: BaseException | None,
    ) -> asyncio.CancelledError | None:
        """ROLLBACK TO (after ``error``, which is raised again) or RELEASE ``savepoint``,
        under the statement lock. This runs even when the task is cancelled while waiting
        for the lock, never left to the garbage collector (R6-2); that cancel is returned,
        to raise once done."""
        tx = self._tx
        cancel = await self._acquire_end_lock()
        try:
            if tx.frames[-1] is not frame:  # e.g. an async generator left one open inside
                tx.closed = _OUT_OF_ORDER
                error = error or QueryError(_OUT_OF_ORDER)
            try:
                if error is None:
                    await savepoint.__aexit__(None, None, None)
                elif not await savepoint.__aexit__(type(error), error, error.__traceback__):
                    raise error
            except asyncio.CancelledError as exc:
                if exc is not error:  # it may or may not have ended (R4-1)
                    tx.closed = _BROKEN
                raise
            finally:
                # Removed only now: a task queued for the lock must not run in the
                # enclosing transaction while this savepoint is still open.
                if frame in tx.frames:
                    del tx.frames[tx.frames.index(frame) :]
        except BaseException:
            if cancel is not None:
                raise cancel  # noqa: B904 - the cancel wins; the error is its context
            raise
        finally:
            self._lock.release()
        return cancel

    def _check_savepoint_owner(self) -> None:
        """Refuse a statement that would land in another task's savepoint: a rollback of
        that savepoint would undo it silently (C11). Refuse any statement once the
        transaction has ended (R3)."""
        tx = self._tx
        if tx.closed is not None:
            raise QueryError(tx.closed)
        if tx.copying is not None and tx.copying in _COPYING.get():
            raise QueryError(_IN_OUTPUT)
        owner = tx.frames[-1].owner
        if owner is not None and owner is not asyncio.current_task():
            raise QueryError(_OTHER_TASK)

    @asynccontextmanager
    async def _replica_connection(
        self, replica: Driver, primary: Driver
    ) -> AsyncGenerator[Connection]:
        async with AsyncExitStack() as stack:
            # A replica whose pool is all busy is healthy: this read goes to the primary
            # without waiting acquire_timeout, and the replica is not marked down (R4-7).
            conn: Connection | None = None
            if not _busy(replica):
                try:
                    conn = await stack.enter_async_context(replica.acquire())
                except DbConnectionError:
                    if not _busy(replica):  # it filled up while we waited (R4-7)
                        # No statement ran yet, so the primary can take the read. Reads
                        # skip the replica for a while: a hung one made every read wait (R7).
                        self._replica_down[replica] = time.monotonic() + _REPLICA_PAUSE
                        log.warning(
                            "mizzle: read replica unavailable; reading from the primary for %.0f s",
                            _REPLICA_PAUSE,
                        )
            on_replica = conn is not None
            if conn is None:
                conn = await stack.enter_async_context(primary.acquire())
            try:
                yield conn
            except DbConnectionError as lost:
                lost.on_replica = on_replica
                raise

    @overload
    async def _call(
        self, query: CompiledQuery, kind: Literal["fetch"], read_only: bool = ...
    ) -> list[Row]: ...
    @overload
    async def _call(self, query: CompiledQuery, kind: Literal["execute"]) -> int: ...
    @overload
    async def _call(
        self, query: CompiledQuery, kind: Literal["dicts"], read_only: bool = ...
    ) -> list[dict[str, object]]: ...
    async def _call(
        self, query: CompiledQuery, kind: _CallKind, read_only: bool = False
    ) -> list[Row] | int | list[dict[str, object]]:
        if self._logger is None and self._slow_query_ms is None and self._tracer is None:
            try:
                async with self._connection(read_only) as conn:
                    return await self._send(conn, query, kind)
            except DbConnectionError as lost:
                if not await self._after_lost_connection(query, read_only, lost):
                    raise
            return await self._retry_read(query, kind, read_only)
        with self._logged(query):
            try:
                async with self._connection(read_only) as conn:
                    return await self._send(conn, query, kind)
            except DbConnectionError as lost:
                if not await self._after_lost_connection(query, read_only, lost):
                    raise
            return await self._retry_read(query, kind, read_only)

    def _span(self, query: CompiledQuery) -> AbstractContextManager[object]:
        if self._tracer is None:
            return nullcontext()
        if isinstance(self._tracer, OpenTelemetryTracer):  # databases can share one
            self._tracer.system = self._dialect.name
        return self._tracer.statement(
            query.sql, query.params if self._log_params else None, self._tags
        )

    @contextmanager
    def _transaction_span(self, isolation: IsolationLevel | None) -> Generator[None]:
        if self._tracer is None:
            yield
            return
        with self._tracer.transaction(isolation):
            yield

    @contextmanager
    def _logged(
        self, query: CompiledQuery, *, trace: bool = True, paused: list[float] | None = None
    ) -> Generator[None]:
        """Time the block; trace it, log slow queries and pass a QueryEvent to the logger.
        ``paused`` holds seconds the block spent outside the database (a stream's caller)
        that do not count (R10)."""
        if self._logger is None and self._slow_query_ms is None and self._tracer is None:
            yield
            return
        with self._span(query) if trace else nullcontext():
            start = time.perf_counter()
            error: BaseException | None = None
            try:
                yield
            except GeneratorExit:  # a stream the caller stopped early: not an error
                raise
            except BaseException as exc:
                error = exc
                raise
            finally:
                duration_ms = (time.perf_counter() - start - sum(paused or ())) * 1000
                if self._slow_query_ms is not None and duration_ms >= self._slow_query_ms:
                    log.warning("mizzle: slow query (%.1f ms): %s", duration_ms, query.sql)
                if self._logger is not None:
                    event = QueryEvent(
                        query.sql,
                        query.params if self._log_params else None,
                        duration_ms,
                        error,
                        self._tags,
                    )
                    try:
                        self._logger(event)
                    except Exception:
                        log.exception("mizzle query logger raised")

    async def _after_lost_connection(
        self, query: CompiledQuery, read_only: bool, error: DbConnectionError
    ) -> bool:
        """Handle a lost connection; return whether the statement may run again.

        The usual cause is a server restart, failover or idle timeout, which kills every
        pooled connection, so all of them are replaced. A plain read outside a transaction
        can safely run again; writes, raw SQL and func() calls never do, as they may have
        taken effect.
        A connection that could not be opened (too many connections) leaves the pool alone:
        replacing healthy connections then only made it worse (C12).
        """
        if self._conn is not None or not error.lost:
            return False  # in a transaction the caller must retry the whole transaction
        for driver in (self._driver, *self._replicas):
            if driver is not None:
                await driver.expire_connections()
        # A func() call may write, so it runs again only when it ran on a replica, which
        # cannot write (R6).
        return read_only and not query.raw and (not query.opaque or error.on_replica)

    async def _retry_read(
        self, query: CompiledQuery, kind: _CallKind, read_only: bool
    ) -> list[Row] | int | list[dict[str, object]]:
        log.warning("mizzle: connection lost during a read; retrying once on a new connection")
        async with self._connection(read_only) as conn:
            return await self._send(conn, query, kind)

    def _send(
        self, conn: Connection, query: CompiledQuery, kind: _CallKind
    ) -> Awaitable[list[Row] | int | list[dict[str, object]]]:
        # A plain function returning the driver's coroutine: no extra await layer.
        safe = query.session_safe
        if query.then is not None:
            return self._read_back(conn, query, query.then)
        if kind == "fetch":
            return conn.fetch(query.sql, query.params, self._timeout, session_safe=safe)
        if kind == "execute":
            return conn.execute(query.sql, query.params, self._timeout, session_safe=safe)
        return conn.fetch_dicts(query.sql, query.params, self._timeout)

    async def _read_back(
        self, conn: Connection, query: CompiledQuery, then: CompiledQuery
    ) -> list[Row]:
        """An INSERT, and the SELECT that reads its rows back."""
        async with nullcontext() if self._conn is not None else conn.transaction():
            safe = query.session_safe and then.session_safe
            made = await conn.execute(query.sql, query.params, self._timeout, session_safe=safe)
            rows = await conn.fetch(then.sql, then.params, self._timeout, session_safe=safe)
            if len(rows) != made:  # a trigger changed the key, or MySQL stored another value
                raise DatabaseError(
                    f"returning() found {len(rows)} of the {made} new rows by their primary key",
                    sql=then.sql,
                )
            return rows


_NAMES = {"sqlite": "SQLite", "mysql": "MySQL"}


def _insert_batches(
    table: type[Table],
    rows: Iterable[RowLike],
    batch_size: int | None,
    reserved: int = 0,
    allow_identity: bool = False,
    *,
    compiler: Compiler,
    params_of: Callable[[Node], int],
) -> Iterator[tuple[dict[str, object], ...]]:
    """Checked rows in batches that fit one INSERT's bind parameters (less ``reserved``
    ones the rest of the statement uses). ``params_of`` counts an SQL value's own
    parameters: sql("{}::int", i) takes one (B09)."""
    batch: list[dict[str, object]] = []
    params = 0
    limit = compiler.batch_params - reserved
    for row in rows:
        values = prepare_row(table, as_mapping(row, table), allow_identity=allow_identity)
        size = sum(params_of(v) if isinstance(v, Node) else 1 for v in values.values())
        # SQLite has no DEFAULT inside a VALUES list. Start a new statement
        # when omitted fields change, keeping input and RETURNING order.
        split = (
            not compiler.default_in_values
            and bool(batch)
            and (not values or values.keys() != batch[0].keys())
        )
        if batch and (split or params + size > limit or len(batch) == batch_size):
            yield tuple(batch)
            batch, params = [], 0
        batch.append(values)
        params += size
    if batch:
        yield tuple(batch)


# pgvector types and MAC addresses: asyncpg has no binary codec for them, and a custom() type
# may have none either, so COPY (binary) cannot send them; copy_into() uses insert_many().
_TEXT_ONLY_TYPES = frozenset({"vector", "halfvec", "sparsevec", "macaddr", "macaddr8"})


def _text_only(column: ColumnBase) -> bool:
    while column.item is not None:
        column = column.item
    base = column.sql_type.split("(", 1)[0].strip()
    return isinstance(column, CustomColumn) or base in _TEXT_ONLY_TYPES


def _copy_attrs(table: type[Table], columns: Sequence[ColumnBase]) -> tuple[str, ...]:
    for column in columns:
        if column.table is not table:
            raise QueryError(f"{column.qualified_name} is not a column of {table.__name__}")
    wanted = {column.attr for column in columns}
    for attr, column in table.__table__.columns.items():
        if column.required_on_insert and attr not in wanted:
            raise QueryError(f"{column.qualified_name} is required")
        if column.default_factory is not None:
            wanted.add(attr)  # its default_fn runs for each row, as in insert()
    return tuple(attr for attr in table.__table__.columns if attr in wanted)


def _same_columns(
    rows: Iterable[Mapping[str, object]], attrs: tuple[str, ...], needed: tuple[str, ...]
) -> Iterator[Mapping[str, object]]:
    """``rows``, refused as COPY refuses them: one that sets a column outside ``attrs``, or
    lacks one of ``needed`` (the columns given, or those the first row sets)."""
    for number, given in enumerate(rows):
        if missing := [a for a in needed if a not in given]:
            raise QueryError(
                f"copy_into() row {number} has no value for {', '.join(missing)}; "
                "every row must set the same columns"
            )
        if extra := [a for a in given if a not in attrs]:
            raise QueryError(
                f"copy_into() row {number} sets {', '.join(extra)}, which the first row "
                "(or columns=) does not"
            )
        yield given


def _copy_records(
    table: type[Table],
    first: RowLike,
    first_values: Mapping[str, object],
    rest: Iterable[RowLike],
    attrs: tuple[str, ...],
) -> Iterator[tuple[object, ...]]:
    """Check and encode each row while COPY sends them (rows are never all in memory).
    ``first_values`` is the first row already prepared."""
    columns = table.__table__.columns
    for number, row in enumerate(itertools.chain((first,), rest)):
        given = as_mapping(row, table)
        # Unknown columns, types, NOT NULL, defaults.
        values = first_values if number == 0 else prepare_row(table, given)
        if missing := [a for a in attrs if a not in values]:
            raise QueryError(
                f"copy_into() row {number} has no value for {', '.join(missing)}; "
                "every row must set the same columns"
            )
        if extra := [a for a in given if a not in attrs]:
            raise QueryError(
                f"copy_into() row {number} sets {', '.join(extra)}, which the first row "
                "(or columns=) does not"
            )
        record: list[object] = []
        for attr in attrs:
            value = values[attr]
            if isinstance(value, Node):
                raise QueryError("copy_into() cannot send SQL expressions; use insert()")
            record.append(columns[attr].encode(value))
        yield tuple(record)


# PostgreSQL's limits: a channel is an identifier (63 bytes, longer ones were cut short by
# LISTEN but refused by pg_notify), and a payload is under 8000 bytes.
_MAX_CHANNEL = 63
_MAX_PAYLOAD = 8000


def _check_channel(channel: str) -> None:
    if not channel or len(channel.encode()) > _MAX_CHANNEL:
        raise QueryError(f"a channel name must be 1 to {_MAX_CHANNEL} bytes, got {channel!r}")


def _payload(text: str) -> str:
    return text


def dialect_for_url(url: str) -> Dialect:
    scheme, sep, _ = url.partition("://")
    if sep and scheme.lower() in ("postgresql", "postgres"):  # case-insensitive (RFC 3986)
        return PostgresDialect()
    if sep and scheme.lower() == "sqlite":
        from mizzle.dialects.sqlite import SQLiteDialect

        return SQLiteDialect()
    if sep and scheme.lower() == "mysql":
        from mizzle.dialects.mysql import MySQLDialect

        return MySQLDialect()
    # Never echo the URL: anything after the scheme may hold a password (R7-1).
    shown = f" {scheme!r}" if sep and scheme.isalnum() and len(scheme) <= 20 else ""
    raise MizzleError(
        f"unsupported database URL{shown}: use postgresql://user:password@host:port/database, "
        "mysql://user:password@host:port/database or sqlite:///path"
    )


class Database(Session):
    """Entry point.

    ``db = await Database.connect(url, schema=[Users, Posts])``. Without ``connect`` a
    Database can still build SQL (``to_sql()``) but cannot run it.
    """

    tables: tuple[type[Table], ...]

    def __init__(
        self,
        *,
        dialect: Dialect | None = None,
        schema: Sequence[type[Table]] = (),
        casing: Casing | None = None,
        logger: QueryLogger | None = None,
        log_params: bool = False,
        slow_query_ms: float | None = None,
        tracer: Tracer | None = None,
        driver: Driver | None = None,
    ) -> None:
        dialect = dialect or PostgresDialect()
        validate_tables(schema, casing, default_schema=dialect.default_schema)
        self.tables = tuple(schema)
        self._shutdown: asyncio.Future[list[None]] | None = None
        super().__init__(
            dialect=dialect,
            driver=driver,
            casing=casing,
            logger=logger,
            log_params=log_params,
            slow_query_ms=slow_query_ms,
            tracer=tracer,
        )

    @classmethod
    async def connect(
        cls,
        url: str,
        *,
        schema: Sequence[type[Table]] = (),
        replicas: Sequence[str] = (),
        pool_size: int = 10,
        pool_min_size: int = 1,
        max_idle: float = 300.0,
        query_timeout: float | None = None,
        statement_cache_size: int = 100,
        reset_connections: ResetMode = "auto",
        casing: Casing | None = None,
        logger: QueryLogger | None = None,
        log_params: bool = False,
        slow_query_ms: float | None = None,
        tracer: Tracer | None = None,
        on_connect: Callable[[Connection], Awaitable[None]] | None = None,
        server_settings: Mapping[str, str] | None = None,
        connect_retries: int = 0,
        connect_backoff: float = 0.5,
        connect_timeout: float = 10.0,
        acquire_timeout: float | None = 30.0,
    ) -> Self:
        """Connect to a PostgreSQL or SQLite database.

        SQLite uses one persistent connection. Pool sizes and max_idle have no effect.
        Use ``sqlite:///:memory:`` or ``sqlite:///file.db``. For SQLite, connect_timeout
        sets the lock wait in seconds. PRAGMAs persist until the database is closed.

        PostgreSQL opens a pool to ``url`` and one to each read replica URL.

        ``max_idle`` closes connections unused for that many seconds. ``query_timeout``
        cancels statements that run longer (seconds; None: no limit).
        ``statement_cache_size=0`` is needed behind PgBouncer in transaction mode.

        ``slow_query_ms`` logs a warning for statements that take at least that long.
        ``tracer`` (see ``mizzle.tracing``) opens a span around each statement and
        transaction. ``on_connect`` runs on each new connection (e.g. ``SET search_path`` or
        session settings), and again after a connection is reset (see ``reset_connections``),
        because a reset undoes what the hook set; it has 30 seconds each time.
        ``server_settings`` sets PostgreSQL GUCs for every connection. ``connect_retries`` (with
        ``connect_backoff`` seconds, doubling each time) retries a failed connection, to survive a
        database that is not up yet. ``connect_timeout`` limits how long opening one connection may
        take (for each host, if the URL has several; without the ``on_connect`` hook), and
        ``acquire_timeout`` how long a query waits for a free pooled connection (None: no limit);
        both raise ``ConnectionError``.

        ``reset_connections="auto"`` (the default) resets a connection's session state when
        it goes back to the pool only after a statement that may have changed it: raw
        ``sql(...)``, a function named with ``func()``, direct connection use.
        Skipping the reset after mizzle-built statements saves a round trip per query (2x on
        a real network). Use ``"always"`` if triggers or database functions change session
        settings themselves (``SET`` or ``set_config(..., false)`` without LOCAL, session
        advisory locks, ``LISTEN``), because mizzle cannot see inside them; the reset then
        (and the ``on_connect`` hook with it) runs on every release. The reset is ``RESET ALL``,
        advisory unlock, ``UNLISTEN *``, ``CLOSE ALL`` and ``DISCARD TEMP``; ``PREPARE``d
        statements survive it."""
        # Checked here: asyncpg raises a bare ValueError, or hangs (R11).
        rules = {
            "pool_size >= 1": _count_ok(pool_size, 1),
            "0 <= pool_min_size <= pool_size": _count_ok(pool_min_size, 0)
            and _count_ok(pool_size, 1)
            and pool_min_size <= pool_size,
            "max_idle >= 0": _duration_ok(max_idle, allow_zero=True),
            "query_timeout > 0 or None": _timeout_ok(query_timeout),
            "statement_cache_size >= 0": _count_ok(statement_cache_size, 0),
            "connect_retries >= 0": _count_ok(connect_retries, 0),
            "connect_backoff >= 0": _duration_ok(connect_backoff, allow_zero=True),
            "connect_timeout > 0": _duration_ok(connect_timeout),
            "acquire_timeout > 0 or None": _timeout_ok(acquire_timeout),
            # A typo fell back to "auto" and leaked session state to the next user (R1).
            'reset_connections "auto" or "always"': reset_connections in ("auto", "always"),
        }
        for rule, ok in rules.items():
            if not ok:
                raise QueryError(f"Database.connect() needs {rule}")
        dialect = dialect_for_url(url)
        if dialect.name == "sqlite" and replicas:
            raise QueryError("SQLite does not support read replicas")
        for replica in replicas:
            if dialect_for_url(replica).name != dialect.name:
                raise MizzleError("replica URLs must use the same database as the primary")
        db = cls(
            dialect=dialect,
            schema=schema,
            casing=casing,
            logger=logger,
            log_params=log_params,
            slow_query_ms=slow_query_ms,
            tracer=tracer,
        )
        drivers: list[Driver] = []
        try:
            for attempt in itertools.count():
                try:
                    for target in (url, *replicas):
                        drivers.append(
                            await dialect.connect(
                                target,
                                pool_size=pool_size,
                                pool_min_size=pool_min_size,
                                max_idle=max_idle,
                                query_timeout=query_timeout,
                                statement_cache_size=statement_cache_size,
                                reset_connections=reset_connections,
                                on_connect=on_connect,
                                server_settings=server_settings,
                                connect_timeout=connect_timeout,
                                acquire_timeout=acquire_timeout,
                            )
                        )
                except DbConnectionError as exc:
                    for driver in drivers:
                        await driver.close()
                    drivers.clear()
                    if attempt >= connect_retries or not exc.retryable:
                        raise
                    delay = connect_backoff * 2.0**attempt
                    log.warning("mizzle: could not connect; retrying in %.1fs", delay)
                    await asyncio.sleep(delay)
                else:
                    break
        except BaseException:
            for driver in drivers:
                await driver.close()
            raise
        db._swap_drivers(drivers[0], drivers[1:])
        return db

    @overload
    def listen(
        self,
        *channels: str,
        url: str | None = None,
        max_queue: int = 10_000,
        keepalive: float = 30.0,
    ) -> AbstractAsyncContextManager[AsyncIterator[Notification[str] | Reconnected]]: ...
    @overload
    def listen[T](
        self,
        *channels: str,
        decode: Callable[[str], T],
        url: str | None = None,
        max_queue: int = 10_000,
        keepalive: float = 30.0,
    ) -> AbstractAsyncContextManager[AsyncIterator[Notification[T] | Reconnected]]: ...
    def listen(
        self,
        *channels: str,
        decode: Callable[[str], object] = _payload,
        url: str | None = None,
        max_queue: int = 10_000,
        keepalive: float = 30.0,
    ) -> AbstractAsyncContextManager[AsyncIterator[object]]:
        """Receive ``NOTIFY`` messages sent to ``channels``, until the block exits::

            async with db.listen("orders", decode=json.loads) as events:
                async for event in events:
                    if isinstance(event, Reconnected):
                        reload()  # notifications sent while it was down were missed
                    else:
                        handle(event.data)

        It uses a connection of its own, outside the pool. A lost connection is opened
        again (retrying until the database is back), and ``Reconnected`` is yielded.
        ``decode`` turns each payload into ``Notification.data`` (``json.loads``,
        ``Order.model_validate_json``); without it ``data`` is the payload. More than
        ``max_queue`` unread notifications raise ``ListenerOverflow``. ``keepalive``
        seconds without a notification check the connection. ``url`` connects elsewhere:
        a pooler in transaction mode (PgBouncer) drops notifications, so point it past
        the pooler."""
        if not channels:
            raise QueryError("listen() needs at least one channel")
        for channel in channels:
            _check_channel(channel)
        if not _count_ok(max_queue, 1) or not _duration_ok(keepalive):
            raise QueryError("listen() needs max_queue >= 1 and keepalive > 0")
        return self._require_driver().listen(
            channels, decode, url=url, max_queue=max_queue, keepalive=keepalive
        )

    async def close(self) -> None:
        # Start every pool's shutdown before waiting. A cancelled caller can
        # then rejoin the same shutdown even after the drivers are detached (P04).
        if self._shutdown is None:
            for driver in (self._driver, *self._replicas):
                if isinstance(driver, PostgresDriver | MySQLDriver):
                    driver.check_loop()  # raises while the pools can still be closed
            drivers = self._swap_drivers(None)
            self._shutdown = asyncio.gather(*(driver.close() for driver in drivers))
        await asyncio.shield(self._shutdown)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()
