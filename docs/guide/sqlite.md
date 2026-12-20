# SQLite preview

Use SQLite for a local application, a test database or a small script. The driver uses
Python's built-in `sqlite3`. The example uses `RETURNING` (SQLite 3.35 or later).
Nested relationships and prepared lists need the SQLite JSON functions.

## First query

Run `python examples/sqlite_quickstart.py` from the repository root. It prints
`1. Try SQLite (done)` and discards the database when the context closes.

```python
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
```

## Choose where to store the data

| URL | Storage |
| --- | --- |
| `sqlite:///:memory:` | A private database for the lifetime of this `Database` |
| `sqlite:///tasks.db` | A file relative to the current working directory |
| `sqlite:////var/lib/app/tasks.db` | An absolute path on Unix |

SQLite creates missing files. The parent directory must already exist. URL query
parameters are unsupported.

## Tables and queries

Import column builders from `mizzle.sqlite`. Use `integer()` for signed 64-bit numbers,
`text()` for strings, `real()` for floats, `boolean()` for booleans, `blob()` for bytes
and `json[dict[str, int]]()` for a typed JSON document stored as text. Use `date()` and
`timestamp()` for calendar dates and naive datetimes. `timestamp(tz=True)` accepts
timezone-aware datetimes and returns them in UTC.

SQLite assigns a
row ID when an `integer().primary_key()` column is omitted on insert.

`await create_all(db)` creates missing tables and indexes from the registered Python
models in one transaction. It leaves existing definitions unchanged. Foreign key checks
are enabled when the connection opens.

Use the usual query builders for joins, common table expressions, upserts, returning
rows, streaming and relational queries. Use `insert_many()` when rows omit different
fields. It splits them into statements so SQLite can apply the appropriate defaults.
Use `Database(dialect=SQLiteDialect())` with `SQLiteDialect` from `mizzle.sqlite` to
compile queries offline.

## Connections and limits

Each `Database` serializes work on one connection in a dedicated thread. Pool sizes
and idle expiry have no effect. A transaction or stream holds the connection until it
ends. Inside `async with db.transaction() as tx`, use `tx` for every query. Nested
transactions use savepoints. The supported isolation level is `serializable`.

`acquire_timeout` limits the wait for the connection. `connect_timeout` sets SQLite's
lock wait. `query_timeout` limits individual statements. All three use seconds.
Connection settings such as PRAGMAs persist between queries.

Managed migrations, schema push and pull, the `.mizzle` language and Studio currently
require PostgreSQL. PostgreSQL features such as arrays, row locks, read replicas,
`LISTEN`, `NOTIFY` and native `COPY` are unavailable. `copy_into()` uses batched inserts.
