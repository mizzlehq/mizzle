"""One SQLite connection per Database, owned by a dedicated worker thread."""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, suppress
from pathlib import Path
from typing import Never, cast, final
from urllib.parse import unquote

from mizzle.core.errors import (
    CheckViolation,
    ConnectionError,
    DatabaseError,
    ForeignKeyViolation,
    NotNullViolation,
    QueryError,
    QueryTimeout,
    SerializationFailure,
    UniqueViolation,
)
from mizzle.core.query.base import Row
from mizzle.dialects.base import Connection, IsolationLevel, PoolStats
from mizzle.dialects.sqlite.functions import register

_ERRORS: dict[int, type[DatabaseError]] = {
    sqlite3.SQLITE_CONSTRAINT_UNIQUE: UniqueViolation,
    sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY: UniqueViolation,
    sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY: ForeignKeyViolation,
    sqlite3.SQLITE_CONSTRAINT_NOTNULL: NotNullViolation,
    sqlite3.SQLITE_CONSTRAINT_CHECK: CheckViolation,
}


def pragma(sql: str) -> tuple[str, bool]:
    """Return the pragma name and whether it has an argument."""
    from mizzle.dialects.sqlite.introspect import tokens, unquote

    words = [w for w in tokens(sql) if w != ";"]
    key = 3 if len(words) > 2 and words[2] == "." else 1
    return (unquote(words[key]).lower(), len(words) > key + 1) if len(words) > key else ("", False)


def _check_managed_statement(sql: str) -> None:
    from mizzle.dialects.sqlite.introspect import TRANSACTION_COMMANDS, statement_command

    command = statement_command(sql)
    if command in TRANSACTION_COMMANDS:
        raise DatabaseError(f"cannot run {command} as raw SQL in a managed SQLite transaction")
    if command == "PRAGMA" and pragma(sql) == ("query_only", True):
        raise DatabaseError("cannot change query_only in a managed SQLite transaction")


def _busy_pragma(sql: str) -> bool:
    # A temporary deadline must neither mask a timeout read nor undo an explicit write.
    from mizzle.dialects.sqlite.introspect import statement_command

    return statement_command(sql) == "PRAGMA" and pragma(sql)[0] == "busy_timeout"


def _like_glob(pattern: object) -> str | None:
    from mizzle.dialects.sqlite.compiler import like_glob

    return None if pattern is None else like_glob(str(pattern))


type _Value = str | bytes | int | float | None


def _like_pattern(pattern: _Value) -> _Value:
    # ILIKE runs SQLite's LIKE, which accepts a trailing escape that PostgreSQL rejects.
    _like_glob(pattern)
    return pattern


def _list_scalar(text: str) -> _Value:
    # A prepared list item, written by SQLiteCompiler: a blob arrives as ["blob", hex].
    value = cast(_Value | list[str], json.loads(text))
    return bytes.fromhex(value[1]) if isinstance(value, list) else value


def database_path(url: str) -> str:
    # Three slashes for a relative path, four for an absolute path.
    if url.partition("://")[0].lower() != "sqlite":
        raise QueryError("SQLite requires a sqlite:/// database URL")
    suffix = url.partition("://")[2]
    if suffix == ":memory:":
        return suffix
    if not suffix.startswith("/") or "?" in suffix or "#" in suffix:
        raise QueryError("use sqlite:///:memory:, sqlite:///relative.db or sqlite:////absolute.db")
    try:
        path = unquote(suffix[1:], errors="strict")
    except UnicodeError:
        raise QueryError("invalid SQLite database path") from None
    if not path or "\x00" in path:
        raise QueryError("invalid SQLite database path")
    return path


def _database_error(exc: sqlite3.Error, sql: str) -> DatabaseError:
    code = getattr(exc, "sqlite_errorcode", 0)
    # Another connection holds the lock, or wrote since this transaction first read
    # (SQLITE_BUSY_SNAPSHOT): running the whole transaction again can work.
    busy = code & 0xFF == sqlite3.SQLITE_BUSY
    kind = SerializationFailure if busy else _ERRORS.get(code, DatabaseError)
    # Errors (including user-defined trigger messages) may contain bound data.
    name = getattr(exc, "sqlite_errorname", "SQLite error")
    hint = ""
    if code == sqlite3.SQLITE_TOOBIG:
        hint = ": a text or blob is too long, or a result is a number of more than 64 bits or a "
        hint += "date outside the years 1 to 9999"
    if str(exc).startswith(("recursive reference", "circular reference", "multiple reference")):
        # These hold the name of a WITH query only.
        hint = f": {exc} (SQLite lets a recursive query read itself once, in FROM or a join)"
    error = kind(f"SQLite statement failed ({name}){hint}", sql=sql, original=exc)
    if kind in (UniqueViolation, NotNullViolation, CheckViolation):
        _name_constraint(error, str(exc).partition(" constraint failed: ")[2])
    return error


def _name_constraint(error: DatabaseError, failed: str) -> None:
    """Read SQLite's "u.email", "u.a, u.b", "index 'name'" or the name of a CHECK."""
    if isinstance(error, CheckViolation):
        error.constraint = failed or None
    elif failed.startswith("index '"):
        error.constraint = failed[7:-1].replace("''", "'")
    elif failed:
        if isinstance(error, UniqueViolation):
            error.constraint = failed
        error.table, _, column = failed.partition(", ")[0].rpartition(".")
        error.column = column if ", " not in failed else None


async def _settle[T](future: asyncio.Future[T]) -> asyncio.CancelledError | None:
    """Wait for the worker thread, however often this task is cancelled meanwhile: nobody
    may use the connection before that. Return the last cancel, for the caller to raise."""
    cancel: asyncio.CancelledError | None = None
    while not future.done():
        try:
            await asyncio.wait((future,))
        except asyncio.CancelledError as exc:
            cancel = exc
    return cancel


@final
class SQLiteConnection:
    def __init__(
        self, db: sqlite3.Connection, worker: ThreadPoolExecutor, timeout: float | None
    ) -> None:
        self._db = db
        self._worker = worker
        self._timeout = timeout
        self._depth = 0
        self._streams = 0
        self._broken = False  # a rollback failed, so uncommitted changes may remain

    def _check_transaction(self) -> None:
        if self._broken:
            raise DatabaseError("SQLite could not roll back, exit the transaction block")
        if self._depth and not self._db.in_transaction:
            raise DatabaseError("SQLite rolled back this transaction, exit the transaction block")

    async def _run[T](
        self,
        sql: str,
        action: Callable[[], T],
        timeout: float | None = None,
        *,
        internal: bool = False,
    ) -> T:
        if self._depth and not internal:
            _check_managed_statement(sql)
        # Interrupt the running statement before giving this connection to another task.
        # The progress callback also handles cancellation before the worker starts.
        cancelled = threading.Event()
        # An interrupt sent once the action is over would hit the busy_timeout restore.
        guard = threading.Lock()
        running = False
        seconds = self._timeout if timeout is None else timeout

        def run() -> T:
            nonlocal running
            if cancelled.is_set():
                raise QueryTimeout("SQLite statement cancelled", sql=sql)
            self._check_transaction()
            # interrupt() alone cannot wake SQLite's busy handler during a lock wait.
            previous_busy_ms: int | None = None
            start = time.monotonic()
            self._db.set_progress_handler(lambda: int(cancelled.is_set()), 1000)
            try:
                if seconds is not None and math.isfinite(seconds) and not _busy_pragma(sql):
                    with closing(self._db.execute("PRAGMA busy_timeout")) as cur:
                        busy_ms = cast(int, cur.fetchone()[0])
                    if busy_ms > seconds * 1000:
                        previous_busy_ms = busy_ms
                        self._db.execute(
                            f"PRAGMA busy_timeout = {max(0, int(seconds * 1000))}"
                        ).close()
                running = True
                try:
                    return action()
                finally:
                    with guard:
                        running = False
            except sqlite3.Error as exc:
                code = getattr(exc, "sqlite_errorcode", 0)
                # SQLite does not wait where waiting would be a deadlock: no timeout then.
                waited = (
                    seconds is not None and time.monotonic() - start >= int(seconds * 1000) / 1000
                )
                if previous_busy_ms is not None and code == sqlite3.SQLITE_BUSY and waited:
                    raise QueryTimeout("SQLite lock wait timed out", sql=sql) from None
                raise _database_error(exc, sql) from None
            except (OverflowError, UnicodeError) as exc:
                raise DatabaseError("invalid SQLite value", sql=sql, original=exc) from None
            finally:
                self._db.set_progress_handler(None, 0)
                if previous_busy_ms is not None:
                    self._db.execute(f"PRAGMA busy_timeout = {previous_busy_ms}").close()

        future = asyncio.get_running_loop().run_in_executor(self._worker, run)
        try:
            async with asyncio.timeout(seconds):
                return await asyncio.shield(future)
        except (asyncio.CancelledError, TimeoutError) as exc:
            cancelled.set()
            # interrupt() fails every statement until none is active, so with an open
            # stream only the progress callback can stop this one.
            with guard:
                if running and not self._streams:
                    self._db.interrupt()
            cancel = await _settle(future)
            future.exception()  # retrieved: the cancel or the timeout is what the caller sees
            if cancel is not None:
                raise cancel  # noqa: B904 - it came last, and wins over a timeout
            if isinstance(exc, TimeoutError):
                raise QueryTimeout("SQLite statement timed out", sql=sql) from None
            raise

    async def _finish[T](self, sql: str, action: Callable[[], T]) -> T:
        """Run a step that must not be skipped (it closes, undoes or restores something).
        It always runs to its end; a cancel is raised after that."""

        def run() -> T:
            try:
                return action()
            except sqlite3.Error as exc:
                raise _database_error(exc, sql) from None

        future = asyncio.get_running_loop().run_in_executor(self._worker, run)
        cancel = await _settle(future)
        if cancel is not None:
            future.exception()
            raise cancel
        return future.result()

    async def restore_pragmas(self, settings: Sequence[tuple[str, object]]) -> None:
        """Put settings back. A cancel cannot skip them."""

        def restore() -> None:
            for name, value in settings:
                self._db.execute(f"PRAGMA {name} = {value}").close()

        await self._finish("PRAGMA", restore)

    async def _undo(self, *statements: str) -> None:
        def undo() -> None:
            self._broken = True  # until every statement worked
            for statement in statements:
                self._db.execute(statement).close()
            self._broken = False

        await self._finish(statements[0], undo)

    async def fetch(
        self,
        sql: str,
        params: Sequence[object],
        timeout: float | None = None,
        *,
        session_safe: bool = False,
    ) -> list[Row]:
        del session_safe  # SQLite keeps one connection for the lifetime of the database.

        def read() -> list[Row]:
            with closing(self._db.execute(sql, params)) as cursor:
                return cast(list[Row], cursor.fetchall())

        return await self._run(sql, read, timeout)

    async def fetch_dicts(
        self, sql: str, params: Sequence[object], timeout: float | None = None
    ) -> list[dict[str, object]]:
        def read() -> list[dict[str, object]]:
            with closing(self._db.execute(sql, params)) as cursor:
                if cursor.description is None:
                    return []
                keys = [col[0] for col in cursor.description]
                return [
                    dict(zip(keys, row, strict=True)) for row in cast(list[Row], cursor.fetchall())
                ]

        return await self._run(sql, read, timeout)

    async def execute(
        self,
        sql: str,
        params: Sequence[object],
        timeout: float | None = None,
        *,
        session_safe: bool = False,
    ) -> int:
        del session_safe  # SQLite keeps one connection for the lifetime of the database.

        def write() -> int:
            with closing(self._db.execute(sql, params)) as cursor:
                # PRAGMA count_changes adds a result row. sqlite3 updates rowcount
                # only once it has stepped past that row, including on upserts.
                count_result = cursor.description is not None and cursor.description[0][0] in (
                    "rows inserted",
                    "rows updated",
                    "rows deleted",
                )
                if count_result:
                    cursor.fetchone()
                if cursor.rowcount >= 0:
                    return cursor.rowcount
                # Python reports -1 for DML prefixed with a WITH clause.
                if (cursor.description is None or count_result) and sql.startswith("WITH "):
                    with closing(self._db.execute("SELECT changes()")) as changes:
                        return cast(int, changes.fetchone()[0])
                return 0

        return await self._run(sql, write, timeout)

    async def executemany(
        self, sql: str, params: Sequence[Sequence[object]], timeout: float | None = None
    ) -> int:
        from mizzle.dialects.sqlite.introspect import numbered_parameters

        sql = numbered_parameters(sql)

        def batch() -> int:
            # sqlite3.executemany cannot reset a cursor with a pending change
            # count. Suppress the extra rows just for this batch.
            with closing(self._db.execute("PRAGMA count_changes")) as cursor:
                counts = cast(Row | None, cursor.fetchone())
            if counts and counts[0]:
                self._db.execute("PRAGMA count_changes = OFF").close()
            try:
                with closing(self._db.executemany(sql, params)):
                    return len(params)
            finally:
                if counts and counts[0]:
                    self._db.execute("PRAGMA count_changes = ON").close()

        async with self.transaction():
            return await self._run(sql, batch, timeout)

    async def cursor(
        self,
        sql: str,
        params: Sequence[object],
        batch_size: int,
        timeout: float | None = None,
        *,
        session_safe: bool = False,
    ) -> AsyncGenerator[list[Row]]:
        del session_safe  # SQLite keeps one connection for the lifetime of the database.

        # Filled on the worker thread: a cancelled open still leaves its cursor here to close.
        opened: list[sqlite3.Cursor] = []

        def close() -> None:
            for cur in opened:
                cur.close()

        # Counted before it opens: an interrupt would stay in force until the cursor closes.
        self._streams += 1
        try:
            await self._run(sql, lambda: opened.append(self._db.execute(sql, params)), timeout)
            while batch := await self._run(
                sql, lambda: cast(list[Row], opened[0].fetchmany(batch_size)), timeout
            ):
                yield batch
        finally:
            try:
                await self._finish(sql, close)
            finally:
                self._streams -= 1

    async def _control(self, statement: str) -> None:
        await self._run(statement, lambda: self._db.execute(statement).close(), internal=True)

    @asynccontextmanager
    async def transaction(
        self,
        isolation: IsolationLevel | None = None,
        readonly: bool = False,
        timeout: float | None = None,
    ) -> AsyncGenerator[None]:
        if isolation not in (None, "serializable"):
            raise QueryError("SQLite supports serializable transactions")
        # At depth 0 it is a BEGIN the holder of this connection ran as raw SQL (the migration
        # lock does): acquire() never hands out a connection with a transaction left open.
        nested = self._depth > 0 or self._db.in_transaction
        name = f"mizzle_{self._depth}"
        enable_readonly = readonly and (await self.fetch("PRAGMA query_only", []))[0][0] == 0
        # Set on the worker thread: a cancelled BEGIN or COMMIT may still have taken effect.
        active = entered = False

        def begin() -> None:
            nonlocal active
            self._db.execute(f"SAVEPOINT {name}" if nested else "BEGIN").close()
            active = True

        def end() -> None:
            nonlocal active
            self._check_transaction()
            self._db.execute(f"RELEASE {name}" if nested else "COMMIT").close()
            active = False

        try:
            if enable_readonly:
                await self._control("PRAGMA query_only = ON")
            try:
                start = f"SAVEPOINT {name}" if nested else "BEGIN"
                await self._run(start, begin, timeout, internal=True)
                self._depth += 1
                entered = True
                yield
                if nested:  # never waits for a lock
                    await self._finish(f"RELEASE {name}", end)
                else:
                    await self._run("COMMIT", end, timeout, internal=True)
            except BaseException as exc:
                if active and self._db.in_transaction:
                    undo = (f"ROLLBACK TO {name}", f"RELEASE {name}") if nested else ("ROLLBACK",)
                    try:
                        await self._undo(*undo)
                    except DatabaseError as failed:  # the connection now refuses to go on
                        exc.add_note(f"the rollback also failed: {failed}")
                raise
            finally:
                self._depth -= entered
        finally:
            if enable_readonly:
                off = "PRAGMA query_only = OFF"
                await self._finish(off, lambda: self._db.execute(off).close())

    @asynccontextmanager
    async def foreign_keys(self, enabled: bool) -> AsyncGenerator[None]:
        # PRAGMA foreign_keys silently does nothing inside BEGIN IMMEDIATE.
        # Use the connection setting so custom SQL can run with cascades enabled
        # in the same atomic migration batch as copy-and-replace operations.
        option = sqlite3.SQLITE_DBCONFIG_ENABLE_FKEY
        previous = await self._run("PRAGMA foreign_keys", lambda: self._db.getconfig(option))
        try:
            await self.set_foreign_keys(enabled)
            yield
        finally:  # always: a PRAGMA in the block may have changed it
            await self._finish("PRAGMA foreign_keys", lambda: self._db.setconfig(option, previous))

    async def set_foreign_keys(self, enabled: bool) -> None:
        option = sqlite3.SQLITE_DBCONFIG_ENABLE_FKEY
        await self._run("PRAGMA foreign_keys", lambda: self._db.setconfig(option, enabled))

    async def studio_query(
        self, sql: str, limit: int, readonly: bool
    ) -> tuple[list[str], list[Row]]:
        """Bound SQL editor results and keep the editor in its configured database."""

        def authorize(
            action: int, arg: str | None, value: str | None, _db: str | None, _source: str | None
        ) -> int:
            if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
                # VACUUM attaches a temporary file, without a name (VACUUM INTO has one).
                vacuum = not readonly and arg == "" and sql.lstrip()[:6].lower() == "vacuum"
                return sqlite3.SQLITE_OK if vacuum else sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_PRAGMA:
                allowed = {
                    "table_info",
                    "table_xinfo",
                    "index_list",
                    "index_info",
                    "index_xinfo",
                    "foreign_key_list",
                    "foreign_key_check",
                    "database_list",
                    "compile_options",
                    "integrity_check",
                    "quick_check",
                }
                if (arg or "").lower() in allowed or value is None:
                    return sqlite3.SQLITE_OK
                return sqlite3.SQLITE_DENY
            if readonly and action not in (
                sqlite3.SQLITE_SELECT,
                sqlite3.SQLITE_READ,
                sqlite3.SQLITE_FUNCTION,
                sqlite3.SQLITE_RECURSIVE,
            ):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def run() -> tuple[list[str], list[Row]]:
            self._db.set_authorizer(authorize)
            try:
                with closing(self._db.execute(sql)) as cursor:
                    keys = [field[0] for field in cursor.description or ()]
                    return keys, cast(list[Row], cursor.fetchmany(limit))
            finally:
                self._db.set_authorizer(None)

        return await self._run(sql, run)

    async def reset(self) -> None:
        if self._db.in_transaction:
            await self._undo("ROLLBACK")
        self._broken = False

    async def close(self) -> None:
        await self._finish("", self._db.close)

    async def copy_records(self, *_args: object, **_kwargs: object) -> Never:
        raise QueryError("SQLite does not support COPY, use insert_many()")

    async def copy_out(self, *_args: object, **_kwargs: object) -> Never:
        raise QueryError("SQLite does not support COPY TO")


@final
class SQLiteDriver:
    def __init__(
        self, conn: SQLiteConnection, worker: ThreadPoolExecutor, acquire_timeout: float | None
    ) -> None:
        self._conn = conn
        self._worker = worker
        self._acquire_timeout = acquire_timeout
        self._lock = asyncio.Lock()
        self._closed = False
        self._wait_ms = 0.0

    @classmethod
    async def connect(
        cls,
        url: str,
        *,
        cache: int,
        readonly: bool = False,
        query_timeout: float | None,
        acquire_timeout: float | None,
        connect_timeout: float,
        on_connect: Callable[[Connection], Awaitable[None]] | None,
    ) -> SQLiteDriver:
        path = database_path(url)
        uri = readonly and path != ":memory:"
        if uri:
            path = Path(path).absolute().as_uri() + "?mode=ro"
        worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mizzle-sqlite")

        def open_db() -> sqlite3.Connection:
            try:
                db = sqlite3.connect(
                    path,
                    uri=uri,
                    isolation_level=None,
                    cached_statements=cache,
                    timeout=connect_timeout,
                )
                # SQLite's printf loses the sign of -0.0, which ANY columns
                # can preserve. repr round-trips a binary64 through JSON text.
                try:
                    register(db)
                    db.create_function("__mizzle_real_text", 1, repr, deterministic=True)
                    db.create_function("__mizzle_list_scalar", 1, _list_scalar, deterministic=True)
                    db.create_function("__mizzle_like_glob", 1, _like_glob, deterministic=True)
                    db.create_function(
                        "__mizzle_like_pattern", 1, _like_pattern, deterministic=True
                    )
                except BaseException:
                    db.close()
                    raise
                return db
            except sqlite3.Error as exc:
                raise ConnectionError("could not open SQLite database", original=exc) from None

        try:
            opening = asyncio.get_running_loop().run_in_executor(worker, open_db)
            cancel = await _settle(opening)
            if cancel is not None:
                with suppress(ConnectionError):
                    worker.submit(opening.result().close)
                raise cancel
            db = opening.result()
            conn = SQLiteConnection(db, worker, query_timeout)
            try:
                await conn.execute("PRAGMA foreign_keys = ON", [])
                if on_connect is not None:
                    await on_connect(conn)
            except BaseException:
                await conn.close()
                raise
            return cls(conn, worker, acquire_timeout)
        except BaseException:
            worker.shutdown(wait=False)
            raise

    @asynccontextmanager
    async def acquire(self) -> AsyncGenerator[Connection]:
        start = time.monotonic()
        try:
            async with asyncio.timeout(self._acquire_timeout):
                await self._lock.acquire()
        except TimeoutError:
            error = ConnectionError("timed out waiting for the SQLite connection")
            error.lost = False
            raise error from None
        try:
            if self._closed:
                raise ConnectionError("SQLite connection is closed")
            self._wait_ms = (time.monotonic() - start) * 1000
            try:
                await self._conn.reset()
            except DatabaseError as exc:
                # Not replaced by a new connection: that would lose a :memory: database.
                error = ConnectionError(
                    "SQLite could not roll back the previous transaction on this connection",
                    original=exc,
                )
                error.lost = False
                raise error from None
            try:
                yield self._conn
            except BaseException:
                with suppress(DatabaseError):  # the next acquire() tries again or refuses
                    await self._conn.reset()
                raise
            else:
                await self._conn.reset()
        finally:
            self._lock.release()

    def stats(self) -> PoolStats:
        size = int(not self._closed)
        used = int(self._lock.locked() and not self._closed)
        return PoolStats(size, size - used, used, 1, 1, self._wait_ms)

    async def close(self) -> None:
        async with self._lock:
            if not self._closed:
                self._closed = True
                try:
                    await self._conn.close()
                finally:
                    self._worker.shutdown(wait=False)

    async def expire_connections(self) -> None:
        # There is no network session to refresh. Reopening would lose :memory:.
        return None

    def listen(self, *_args: object, **_kwargs: object) -> Never:
        raise QueryError("SQLite does not support LISTEN")
