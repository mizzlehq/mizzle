"""mizzle's connection pool.

asyncpg's pool costs about 30 µs per query on top of the query itself, a third of a
primary key lookup: it arms a timer on every release (to close idle connections), runs the
release in a task of its own (``asyncio.shield``) and goes through an ``asyncio.Queue``.
This pool hands an idle connection out and takes it back without waiting on the event loop
when it can, and closes idle connections with one timer for the whole pool.

Connections are opened on demand up to ``max_size``. ``min_size`` of them are opened by
``start()`` and never closed for being idle. A released connection is rolled back if it is
still in a transaction, then reset by ``reset`` (which decides whether a reset is needed).
"""

from __future__ import annotations

import asyncio
import collections
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Final, final

import asyncpg

# asyncpg's default: a connection that ran this many statements is replaced, which bounds
# what a long-lived connection can accumulate (server-side caches, a leaking extension).
MAX_QUERIES: Final = 50_000

# Seconds the server has to end a use of a connection: to confirm a cancelled statement, to
# answer a ROLLBACK or a reset. Each takes a few round trips and no work worth naming, so
# only a server that is gone or frozen misses it, and the connection is then closed. Much
# less would close connections that are only slow (a distant or overloaded server).
ANSWER_TIMEOUT: Final = 5.0

# How much of that the caller waits for: a cancelled statement's error is raised once the
# server confirmed that the statement ended, or after this many seconds.
CANCEL_WAIT: Final = 1.0

_OTHER_LOOP = (
    "the database was connected in another event loop, and its connections work only there: "
    "connect in the loop that uses it (one asyncio.run() for both)"
)


@final
class Pool:
    __slots__ = (
        "_close_task",
        "_closing",
        "_connect",
        "_ending",
        "_generation",
        "_idle",
        "_idle_timer",
        "_in_use",
        "_loop",
        "_max_idle",
        "_released",
        "_reset",
        "_size",
        "_waiters",
        "max_size",
        "min_size",
    )

    def __init__(
        self,
        connect: Callable[[], Awaitable[asyncpg.Connection]],
        reset: Callable[[asyncpg.Connection], Awaitable[None]],
        *,
        min_size: int,
        max_size: int,
        max_idle: float,
    ) -> None:
        self._loop = asyncio.get_running_loop()  # the one its connections belong to
        self._connect = connect
        self._reset = reset
        self.min_size = min_size
        self.max_size = max_size
        self._max_idle = max_idle
        # Idle connections with the time they came back, oldest first. Handed out newest
        # first: a busy app keeps using a few warm connections and the rest go idle.
        self._idle: collections.deque[tuple[asyncpg.Connection, float, int]] = collections.deque()
        self._size = 0  # open or being opened, idle or in use
        # Out of the idle list: handed out, being reset, or on its way to a waiter. close()
        # waits until this is 0, so a connection still being reset is not left open (P01).
        self._in_use = 0
        # Each waiter gets a connection with its generation, or None: a slot is free, open
        # a new one.
        self._waiters: collections.deque[asyncio.Future[tuple[asyncpg.Connection, int] | None]] = (
            collections.deque()
        )
        self._generation = 0  # bumped by expire(): older connections are not reused
        self._idle_timer: asyncio.TimerHandle | None = None
        # Connections whose cancelled statement the server has not confirmed yet.
        self._ending: set[asyncio.Task[None]] = set()
        self._closing = False
        self._close_task: asyncio.Task[None] | None = None
        self._released: asyncio.Event | None = None  # close() waits on it

    # -- sizes ---------------------------------------------------------------------------

    def size(self) -> int:
        return self._size

    def idle_size(self) -> int:
        return len(self._idle)

    def in_use(self) -> int:
        return self._in_use

    # -- opening -------------------------------------------------------------------------

    async def start(self) -> None:
        """Open ``min_size`` connections; the first error closes the others and is raised."""
        self._size += self.min_size
        opened = await asyncio.gather(
            *(self._connect() for _ in range(self.min_size)), return_exceptions=True
        )
        failed = [r for r in opened if isinstance(r, BaseException)]
        for conn in opened:
            if isinstance(conn, asyncpg.Connection):
                if failed:
                    conn.terminate()
                else:
                    self._in_use += 1
                    self._put(conn, self._generation)
        if failed:
            self._size -= self.min_size
            raise failed[0]

    async def _open(self) -> tuple[asyncpg.Connection, int]:
        """A new connection in a slot already counted in ``_size``."""
        generation = self._generation
        try:
            conn = await self._connect()
        except BaseException:
            self._forget()
            raise
        if self._closing:
            conn.terminate()
            self._forget()
            raise asyncpg.InterfaceError("pool is closed")
        return conn, generation

    # -- acquire ------------------------------------------------------------------------

    def take(self) -> tuple[asyncpg.Connection, int] | None:
        """An idle connection without waiting, or None."""
        if self._closing or asyncio.get_running_loop() is not self._loop:
            return None  # acquire() raises the error
        while self._idle:
            conn, _, generation = self._idle.pop()
            if conn.is_closed():  # the server closed it while it was idle
                self._forget()
                continue
            if generation != self._generation:  # expire() was called meanwhile
                conn.terminate()
                self._forget()
                continue
            self._in_use += 1
            return conn, generation
        return None

    async def acquire(self, timeout: float | None) -> tuple[asyncpg.Connection, int]:
        """A connection: an idle one, a new one, or the next one released (for at most
        ``timeout`` seconds: TimeoutError)."""
        if self._closing:
            raise asyncpg.InterfaceError("pool is closed")
        loop = asyncio.get_running_loop()
        if loop is not self._loop:
            if self._size:
                raise asyncpg.InterfaceError(_OTHER_LOOP)
            self._loop = loop  # nothing is open in the other one
            if self._idle_timer is not None:  # it would never run here
                self._idle_timer.cancel()
                self._idle_timer = None
        taken = self.take()
        if taken is not None:
            return taken
        async with asyncio.timeout(timeout):
            while True:
                # One can be back since this task was woken for the slot of another.
                if (taken := self.take()) is not None:
                    return taken
                if self._size < self.max_size:
                    self._size += 1
                    conn, generation = await self._open()
                    self._in_use += 1
                    return conn, generation
                waiter: asyncio.Future[tuple[asyncpg.Connection, int] | None] = (
                    asyncio.get_running_loop().create_future()
                )
                self._waiters.append(waiter)
                try:
                    got = await waiter
                except BaseException:
                    self._drop_waiter(waiter)
                    raise
                if got is not None:
                    if got[1] == self._generation:
                        return got  # already counted in _in_use by the handoff
                    # expire() ran after the handoff, before this task resumed (P02).
                    self._discard(got[0])
                    continue
                if self._closing:
                    raise asyncpg.InterfaceError("pool is closed")
                # A connection was lost and its slot freed: loop to open a new one.

    def _drop_waiter(self, waiter: asyncio.Future[tuple[asyncpg.Connection, int] | None]) -> None:
        """A waiter timed out or was cancelled. A connection already handed to it is put
        back (it would be lost otherwise); a freed slot is passed on."""
        if waiter in self._waiters:  # not handed anything yet
            self._waiters.remove(waiter)
        if waiter.done() and not waiter.cancelled():
            got = waiter.result()
            if got is None:
                self._wake()
            else:
                self._put(*got)

    # -- release ------------------------------------------------------------------------

    async def release(self, conn: asyncpg.Connection, generation: int) -> None:
        """Take a connection back: rolled back and reset, or closed if it cannot be reused.
        An error in the reset terminates the connection and is raised."""
        if conn.is_closed():
            self._in_use -= 1
            self._forget()
            return
        protocol = conn._protocol  # type: ignore[attr-defined]
        if (
            generation != self._generation
            or self._closing
            or protocol.queries_count >= MAX_QUERIES
            # A cancelled statement (a timeout, a cancelled task, a failed COPY output):
            # never reused, so a late cancel request cannot hit the next user's statement.
            or protocol._is_cancelling()
        ):
            ending = self._discard(conn)
            if ending is not None:
                # Not cancelled with the caller: the task goes on, and close() waits for it.
                await asyncio.wait((ending,), timeout=CANCEL_WAIT)
            return
        try:
            # asyncpg's own cleanup, as its pool runs it: drops the listeners a user added
            # (a log listener heard the next user's notices) and rolls back an open
            # transaction. Then mizzle's reset.
            await conn._reset()
            await self._reset(conn)
        except BaseException:
            # A reset that failed or was cancelled leaves the connection in an unknown
            # state: it is never handed out again.
            self._discard(conn)
            raise
        self._put(conn, generation)

    def _put(self, conn: asyncpg.Connection, generation: int) -> None:
        """A reset connection, counted in ``_in_use``: to a waiter, else to the idle list.
        One that expired or whose pool closed while it was being reset is closed (P01)."""
        if self._closing or generation != self._generation or conn.is_closed():
            self._discard(conn)
            return
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result((conn, generation))  # stays counted in _in_use
                return
        self._in_use -= 1
        self._idle.append((conn, time.monotonic(), generation))
        self._arm_idle_timer()
        self._maybe_released()

    def _discard(self, conn: asyncpg.Connection) -> asyncio.Task[None] | None:
        """Close a connection counted in ``_in_use`` and free its slot. If its statement was
        cancelled, a task does so once the server has confirmed: closing first dropped the
        cancel request, so the statement went on (and committed) without a client."""
        if conn.is_closed() or not conn._protocol._is_cancelling():  # type: ignore[attr-defined]
            self._drop(conn)
            return None
        ending = asyncio.create_task(self._end_cancelled(conn))
        self._ending.add(ending)
        ending.add_done_callback(self._ending.discard)
        return ending

    async def _end_cancelled(self, conn: asyncpg.Connection) -> None:
        try:
            with suppress(Exception):  # no answer in time, or the connection was lost
                async with asyncio.timeout(ANSWER_TIMEOUT):
                    await conn._protocol._wait_for_cancellation()  # type: ignore[attr-defined]
        finally:
            self._drop(conn)

    def _drop(self, conn: asyncpg.Connection) -> None:
        try:
            conn.terminate()
        finally:
            self._in_use -= 1
            self._forget()

    def _forget(self) -> None:
        """A connection is gone: free its slot for a waiter."""
        self._size -= 1
        self._wake()
        self._maybe_released()

    def _wake(self) -> None:
        """Tell the first waiter that a slot is free: it opens a new connection."""
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
                return

    # -- idle connections ---------------------------------------------------------------

    def _arm_idle_timer(self) -> None:
        if self._max_idle and self._idle_timer is None and not self._closing:
            loop = asyncio.get_running_loop()
            self._idle_timer = loop.call_later(self._max_idle, self._close_idle)

    def _close_idle(self) -> None:
        """Close connections idle for ``max_idle`` seconds, down to ``min_size``."""
        self._idle_timer = None
        cutoff = time.monotonic() - self._max_idle
        while self._idle and self._idle[0][1] <= cutoff and self._size > self.min_size:
            conn, _, _ = self._idle.popleft()
            conn.terminate()  # idle: nothing to wait for
            self._forget()
        if self._idle and self._size > self.min_size:
            # The next one to come due, not another full max_idle from now.
            delay = max(self._idle[0][1] + self._max_idle - time.monotonic(), 0.01)
            loop = asyncio.get_running_loop()
            self._idle_timer = loop.call_later(delay, self._close_idle)

    # -- expire and close ---------------------------------------------------------------

    def expire(self) -> None:
        """Replace every connection: idle ones now, ones in use when they come back."""
        self._generation += 1
        while self._idle:
            conn, _, _ = self._idle.popleft()
            conn.terminate()
            self._forget()

    def _maybe_released(self) -> None:
        if self._released is not None and self._in_use == 0:
            self._released.set()

    def check_loop(self) -> None:
        """Raise if ``close()`` cannot work here: the connections belong to another event loop
        that still runs."""
        other = asyncio.get_running_loop() is not self._loop
        if other and self._size and self._loop.is_running():
            raise asyncpg.InterfaceError(_OTHER_LOOP)

    async def close(self) -> None:
        """Wait for the connections in use to come back, then close them all."""
        self.check_loop()
        if asyncio.get_running_loop() is not self._loop and self._size:
            # Their loop has ended: nothing will come back, and nothing can be waited for.
            self._closing = True
            self._size = self._in_use = 0
            while self._idle:
                with suppress(Exception):  # "Event loop is closed"
                    self._idle.pop()[0].terminate()
            return
        if self._close_task is None:
            self._closing = True
            self._close_task = asyncio.create_task(self._close_all())
        # Cancelling one caller must not strand the idle connections (P03).
        await asyncio.shield(self._close_task)

    async def _close_all(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        while self._waiters:  # nothing will be released to them now
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
        self._released = asyncio.Event()
        self._maybe_released()
        await self._released.wait()
        idle = [conn for conn, _, _ in self._idle]
        self._idle.clear()
        self._size -= len(idle)
        await asyncio.gather(*(_close(conn) for conn in idle))


async def _close(conn: asyncpg.Connection) -> None:
    try:
        await asyncio.wait_for(conn.close(), 5.0)
    except Exception:
        conn.terminate()
