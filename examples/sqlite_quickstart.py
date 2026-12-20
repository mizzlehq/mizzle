"""Run with python examples/sqlite_quickstart.py. No database server needed."""

import asyncio
from typing import final

from mizzle import Database, Table, eq
from mizzle.sqlite import boolean, create_all, integer, text


@final
class Tasks(Table, name="tasks"):
    id = integer().primary_key()
    title = text().not_null()
    done = boolean().not_null().default(False)


async def main() -> None:
    async with await Database.connect("sqlite:///:memory:", schema=[Tasks]) as db:
        await create_all(db)
        [task] = await db.insert(Tasks).values(title="Try SQLite").returning()
        await db.update(Tasks).set(done=True).where(eq(Tasks.id, task.id))
        for row in await db.select().from_(Tasks).where(eq(Tasks.done, True)):
            print(f"{row.id}. {row.title} (done)")


if __name__ == "__main__":
    asyncio.run(main())
