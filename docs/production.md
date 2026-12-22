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

## The database URL

The URL is a standard PostgreSQL one. Special characters in the user name, the password and
the database name must be percent-encoded. A user name with a comma cannot log in with a
SCRAM password: asyncpg does not escape it.

- **Several hosts** are tried in order: `postgresql://u:p@db1:5432,db2:5432/app`. Add
  `target_session_attrs=primary` to skip a standby. Write an IPv6 host as `[::1]:5432`.
- **`connect_timeout`** (seconds, 0 for no limit) is used instead of the `connect_timeout=`
  argument. As in libpq, each host of a list has that long to answer, so a dead first host
  delays every new connection by it. It also limits the setup of `listen()`.
- **`sslmode=verify-full`** makes sure of the server. It needs `sslrootcert=/path/to/ca.crt`,
  the certificate of the authority (or that file as `~/.postgresql/root.crt`). For a
  certificate from a public authority, write `sslrootcert=system`: it uses the system's trust
  store.
- **Options that only tune libpq** are ignored: `keepalives` and `keepalives_*`,
  `tcp_user_timeout`, `sslcompression`, `load_balance_hosts`, `fallback_application_name`.
- **`channel_binding=require` is an error**, because asyncpg has no channel binding and
  ignoring it would make the connection less safe than the URL asks for. Hosted providers
  often put it in the URL: remove it, and use `sslmode=verify-full` with `sslrootcert=` to be
  sure of the server. `prefer` and `disable` are ignored. So it is with `gssencmode=require`,
  `require_auth` and `requirepeer`.
- **Any other option** is a server setting, such as `application_name` or `search_path`. One
  the server does not know is an error, and is not tried again (`connect_retries`).

A `Database` works in the event loop it was connected in. Use one `asyncio.run()` for the
connect and the queries; a query in another loop raises `ConnectionError`.

An `on_connect` hook has 30 seconds, on a new connection and after a reset. This is apart
from `connect_timeout`, so a slow hook does not need a longer one; a query that waits for the
new connection still has its `acquire_timeout`.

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

## Schema changes while the app runs

Each connection keeps its prepared statements, with the column types they had. After a
migration changes a column's type, mizzle prepares a refused statement again and runs it,
so you see no error. In a transaction it cannot: PostgreSQL has aborted the transaction. So
the first plain select of the table in a transaction can fail once on each open connection,
with `sqlstate` `"0A000"` (`cached plan must not change result type`). Run the transaction
again, or call `await db.driver.expire_connections()` after the migration.

## A schema per tenant

With one pool and `SET LOCAL search_path` for each tenant, pass `statement_cache_size=0`:

```python
db = await Database.connect(url, schema=[Orders], statement_cache_size=0)
```

The statements of all tenants have the same text, so they share the prepared ones. When the
tenant schemas have types of the same name (an enum in each), those belong to one tenant and
fail for the next: a statement in a transaction fails each time the connection changes
tenant, and works when the transaction runs again. Without the cache, each statement
is prepared anew, which costs a round trip.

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
