"""mizzle's connection pool, with fake connections: races that need exact timing."""

import asyncio
from typing import cast

import asyncpg

from mizzle.dialects.postgres.pool import Pool


class _Protocol:
    queries_count = 0

    def _is_cancelling(self) -> bool:
        return False


class FakeConnection:
    def __init__(self, n: int) -> None:
        self.n = n
        self.closed = False
        self._protocol = _Protocol()

    def is_closed(self) -> bool:
        return self.closed

    async def _reset(self) -> None:
        pass

    def terminate(self) -> None:
        self.closed = True

    async def close(self) -> None:
        self.closed = True


def fake_pool(
    *, max_size: int = 1, reset_gate: asyncio.Event | None = None, max_idle: float = 0
) -> tuple[Pool, list[FakeConnection]]:
    opened: list[FakeConnection] = []

    async def connect() -> asyncpg.Connection:
        conn = FakeConnection(len(opened))
        opened.append(conn)
        return cast(asyncpg.Connection, cast(object, conn))

    async def reset(_conn: asyncpg.Connection) -> None:
        if reset_gate is not None:
            await reset_gate.wait()

    return Pool(connect, reset, min_size=0, max_size=max_size, max_idle=max_idle), opened


async def test_close_waits_for_a_reset_in_progress() -> None:
    # P01: close() returned while a released connection was still being reset; the reset
    # then put it in the closed pool's idle list, open.
    gate = asyncio.Event()
    pool, opened = fake_pool(reset_gate=gate)
    conn, generation = await pool.acquire(None)
    releasing = asyncio.create_task(pool.release(conn, generation))
    await asyncio.sleep(0)  # the release is now waiting in reset
    closing = asyncio.create_task(pool.close())
    await asyncio.sleep(0.01)
    assert not closing.done()  # still waiting for the reset
    gate.set()
    await asyncio.gather(releasing, closing)
    assert all(c.closed for c in opened)
    assert pool.size() == 0 and pool.idle_size() == 0


async def test_expire_during_a_handoff_replaces_the_connection() -> None:
    # P02: a connection handed to a waiting task, then expire() before the task resumed:
    # the task got the old connection tagged with the new generation, so it was kept.
    pool, opened = fake_pool(max_size=1)
    conn, generation = await pool.acquire(None)
    waiting = asyncio.create_task(pool.acquire(None))
    await asyncio.sleep(0)  # the waiter is queued: the pool is full
    await pool.release(conn, generation)  # handed straight to the waiter
    pool.expire()  # before the waiter runs
    got, got_generation = await waiting
    assert cast(object, got) is not cast(object, conn)
    assert opened[0].closed
    await pool.release(got, got_generation)
    assert pool.idle_size() == 1 and pool.size() == 1


async def test_a_cancelled_waiter_passes_its_connection_on() -> None:
    pool, _ = fake_pool(max_size=1)
    conn, generation = await pool.acquire(None)
    waiting = asyncio.create_task(pool.acquire(None))
    await asyncio.sleep(0)
    await pool.release(conn, generation)  # handed to the waiter...
    waiting.cancel()  # ...which is cancelled before it runs
    await asyncio.gather(waiting, return_exceptions=True)
    assert pool.idle_size() == 1 and pool.in_use() == 0


async def test_cancelled_close_can_be_awaited_again() -> None:
    pool, opened = fake_pool(max_size=2)
    held = await pool.acquire(None)
    await pool.release(*await pool.acquire(None))
    closing = asyncio.create_task(pool.close())
    await asyncio.sleep(0)
    closing.cancel()
    await asyncio.gather(closing, return_exceptions=True)
    await pool.release(*held)
    await pool.close()
    assert pool.size() == 0 and all(c.closed for c in opened)


def test_idle_connections_are_closed_in_the_next_loop_too() -> None:
    # The timer of the first loop was kept, so none was ever set in the second.
    async def use(pool: Pool | None) -> Pool:
        if pool is None:
            pool, _ = fake_pool(max_idle=0.05)
        await pool.release(*await pool.acquire(None))
        return pool

    async def again(pool: Pool) -> None:
        await use(pool)
        async with asyncio.timeout(5):
            while pool.size():
                await asyncio.sleep(0.01)

    pool = asyncio.run(use(None))
    pool.expire()  # empty, with the timer set
    asyncio.run(again(pool))


async def test_a_woken_waiter_takes_an_idle_connection() -> None:
    # One waiter, woken for the slot of a lost connection, opened a new one although
    # another connection had come back. With no slot left it waited on.
    pool, opened = fake_pool(max_size=2, max_idle=60)
    lost, kept = await pool.acquire(None), await pool.acquire(None)
    waiting = asyncio.create_task(pool.acquire(1))
    await asyncio.sleep(0)
    opened[0].closed = True
    await asyncio.gather(pool.release(*lost), pool.release(*kept))
    conn, _ = await waiting
    assert cast(object, conn) is opened[1] and len(opened) == 2
