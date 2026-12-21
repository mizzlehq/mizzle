# Production

```python
db = await Database.connect(
    "postgresql://...",
    schema=[Users],
    replicas=["postgresql://replica-1/...", "postgresql://replica-2/..."],
    pool_size=20,
    query_timeout=5,  # seconds; slow queries raise QueryTimeout
)

await db.select().from_(Users)  # reads go to the replicas, in turn
await db.primary.select().from_(Users)  # read your own write right away
await db.retry(transfer)  # re-run a transaction on a serialization conflict
```

- Writes, transactions and `FOR UPDATE` always use the primary. A replica that goes down
  while the app runs is skipped; every replica must be reachable when `connect()` runs.
- A lost connection is replaced. A read that fails because the connection dropped is tried
  once more.
- Database errors map to mizzle errors (`UniqueViolation`, `ForeignKeyViolation`,
  `NotNullViolation`, `QueryTimeout`, `ConnectionError`...). `DatabaseError.sqlstate` holds
  the PostgreSQL code. mizzle takes your parameter values out of error messages: bad values
  are never quoted, and text parameters the server repeats show as `(value hidden)`. This
  cannot be complete: a `RAISE` in your own function can still show a number, a short text
  or a changed one. `error.original` holds the driver's full error; do not log it.

## Connection reset

When a connection goes back to the pool, mizzle resets its session state (`RESET ALL`,
`UNLISTEN *`, advisory locks, cursors, temp tables) only after a statement that may have changed it: raw
`sql(...)`, a function you name with `func()`, or direct connection use. After
the statements mizzle builds itself it skips the reset, which saves a round trip per query
(2x on a real network). Open transactions are always rolled back.

mizzle cannot see inside the database: if a trigger or function changes the session itself
(`SET` or `set_config(..., false)` without `LOCAL`, a session advisory lock, a temp table),
reset every time:

```python
db = await Database.connect(url, reset_connections="always")
```

## PgBouncer

- **Transaction mode:** pass `statement_cache_size=0`. `listen()` cannot receive
  notifications through it: pass `listen(url=...)` with a URL straight to PostgreSQL.
  `copy_into()` can stall when more clients run it than PgBouncer has server connections
  (plain asyncpg does the same): keep the pools no larger than PgBouncer's.
- **Session mode:** works as is.

## Schemas other roles can write to

mizzle's own SQL (studio, migrations, introspection) calls PostgreSQL's built-in functions
and operators as `pg_catalog.<name>`, so a function or operator another role creates in
`public` cannot stand in for them. Studio compares a column (row keys, grid filters) with
the operator of its type's default btree operator class, named with its schema, so an
operator planted for a `varchar`, enum or domain column is not used either. Your queries, and the asyncpg driver's own type lookups, use the search path as
written. Do not let untrusted roles create objects in a schema on the app's or the
migrator's search path: this is the default from PostgreSQL 15; on older servers run
`REVOKE CREATE ON SCHEMA public FROM PUBLIC`.

## Memory

On glibc, a busy process can keep freed memory, so its RSS grows slowly and then levels
off. This is not a leak. To cap it, set `MALLOC_ARENA_MAX=2` or use jemalloc.

## What CI tests

On every change: PostgreSQL 15 to 19, Python 3.12 to 3.14, a real streaming replica,
PgBouncer in transaction and session mode, a TLS-only server with unusual settings, server
restarts, pgvector, and `examples/shop` under load.
