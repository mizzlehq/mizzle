# Known gaps

What mizzle does not do, and what to do instead. mizzle manages tables and what hangs on
them, and leaves the rest to SQL you write.

## Databases and async support

mizzle talks to PostgreSQL 15 to 19 through asyncpg (14 still works, but CI no longer
tests it: its support ended in November 2026). [SQLite](guide/sqlite.md) supports queries,
migrations, schema push and pull, the schema language and Studio. It manages tables
and indexes in the main database. Views, triggers and virtual tables need custom SQL.
[MySQL](guide/mysql.md) 8.4 and later supports queries, migrations, `.mizzle` files and Studio.
Synchronous queries are unsupported. From synchronous code, run the query in an event loop.

```python
import asyncio


async def count_users() -> int:
    async with await Database.connect(url, schema=[Users]) as db:
        return len(await db.select().from_(Users))


total = asyncio.run(count_users())
```

Connect inside that function: a PostgreSQL `Database` works only in the event loop it was
connected in, and each `asyncio.run()` makes a new one.

Channel binding (`channel_binding=require` in the URL) is not supported, as asyncpg does not
have it: see [Production](production.md#the-database-url).

## Database objects mizzle does not manage

Functions, triggers, domains, composite types, extensions, exclusion constraints,
partitions and grants are not part of the schema API. `generate`, `push` and `pull` never
create, change or drop them, and never report them as drift. Write them in a custom
migration:

```bash
mizzle generate --custom --name functions
```

```sql
-- Custom migration. Separate statements with: -- mizzle:breakpoint
CREATE EXTENSION IF NOT EXISTS pg_trgm;
-- mizzle:breakpoint
CREATE OR REPLACE FUNCTION touch_updated_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN NEW.updated_at = now(); RETURN NEW; END
$$;
-- mizzle:breakpoint
CREATE TRIGGER posts_touch BEFORE UPDATE ON posts
  FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
-- mizzle:breakpoint
GRANT SELECT ON posts TO reporting;
```

Generate it before the migration whose tables need it (an extension, a function an index
uses), and after the tables a trigger or grant is on. For a value set when a row changes,
`.on_update_now()` on the column needs no trigger (see [Schema](guide/schema.md)).

### Columns of a domain, composite or extension type

Create the type in a custom migration, then declare the column with `custom("type")`:

```sql
CREATE DOMAIN posint AS integer CHECK (VALUE > 0);
```

```python
from mizzle.pg import custom


@final
class Orders(Table, name="orders"):
    id = serial().primary_key()
    qty = custom("posint", py_type=int)
```

See [Columns of other types](guide/schema.md#columns-of-other-types) for `decode=` and
`encode=`.

### A partitioned table

Create the table and its partitions in a custom migration that records the schema, and
declare the parent as a plain table. Queries go through the parent; the partitions are
left alone.

```python
@final
class Events(Table, name="events"):
    id = bigint().not_null()
    at = timestamp(tz=True).not_null()

    @classmethod
    @override
    def config(cls) -> list[Constraint]:
        return [primary_key(cls.id, cls.at)]
```

```bash
mizzle generate --custom --record-schema --name events
```

```sql
-- Custom migration. Separate statements with: -- mizzle:breakpoint
CREATE TABLE events (id bigint NOT NULL, at timestamptz NOT NULL,
  CONSTRAINT events_pkey PRIMARY KEY (id, at)) PARTITION BY RANGE (at);
-- mizzle:breakpoint
CREATE TABLE events_2026 PARTITION OF events FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');
```

## No down migrations

Migrations only go forward. To undo one, generate a new migration that
changes the schema back. On a development database, `mizzle reset` drops what mizzle
manages and runs every migration again.

## A name that moves in one migration

A table, view, index or enum may take the name of one dropped in the same migration
(tables, views, indexes and materialized views share one name space per schema), an index
or constraint may be renamed onto it, and indexes and constraints may swap names. A table
rename needs a new name: a name that another table had before the change, as when two tables
swap names or `a` becomes `b` while `b` becomes `c`, is refused or read as changes to the
columns. Rename through a temporary name, in two migrations. Three cases still fail when
the migration runs: renaming or moving a table onto the name of a table or index dropped
in that migration, dropping a view that a policy uses so a table can take its name, and
giving a dropped table's own name to an index while the migration still changes something
that uses that table (a default calling its sequence). Split such a change into two
migrations: drop first, then rename or create.

## Values of custom() columns

- **No operators for ranges, geometry and other extension types.** `contains`,
  `contained_by` and `overlaps` work on arrays and jsonb. For other types, write the
  operator with `sql()`:

    ```python
    staying = await db.select().from_(Places).where(sql("{} @> {}::int", Places.nights, 3))
    ```

- **A tuple does not compare with a composite.** asyncpg cannot send an anonymous record.
  Write the type:

    ```python
    rows = await db.select().from_(Prices).where(
        eq(Prices.pair, sql("{}::price_pair", (Decimal("1.5"), day)))
    )
    ```

- **Nested rows hold the JSON form.** In a relational query (`with_=`), a custom column is
  the value's JSON form (`str`, `int`, `Decimal`, `dict`...), not what a plain select
  gives (`Range`, `Record`...). `decode=` gets that form too. Read such a column with a
  plain select when you need the driver's value.

## Values Python cannot hold

A `time` or `timetz` of `24:00:00` (PostgreSQL allows it) cannot be read as a Python
`time`, which ends at 23:59:59.999999. Nor can a BC date or timestamp, a year past 9999,
or an interval of more than 999,999,999 days. Reading one raises `DatabaseError` (in a
relational query too). Select the column `::text` with `sql()`.

Some values read as a close Python value, so writing it back changes what is stored:

- **json and jsonb numbers with a fraction read as `float`.** Digits past a float's are
  lost: `1.00000000000000000001` reads as `1.0`. Integers stay exact. Keep exact numbers
  as strings in the document, or in a `numeric` column.
- **An interval with months or years reads as a `timedelta`** of 30-day months and
  365-day years: `1 mon` reads as 30 days, and writing that back stores `30 days`. To
  keep the months, select the column `::text`. Studio shows intervals as text.

## A placeholder next to arithmetic

A `placeholder()` compared with an expression that has no column of its own
(`T.n + 1`, `count()`) takes the expression's type from PostgreSQL. A fraction bound to it
next to integer arithmetic raises `DatabaseError`. Cast the placeholder:
`cast(placeholder("x"), numeric())`. A value in `sql()`, `func()` or `executemany()` gets
its type the same way: write `sql("{} > {}::numeric", T.n, 2.5)`.

## A column type changed under a running app

An open connection keeps prepared statements for up to five minutes. After a migration
changes a column's type, mizzle prepares a statement again when a value does not fit the old
type. A value the old type does take is still converted to it first: a `float` written to a
column changed from `real` to `double precision` keeps only `real` precision, and a
`datetime` written to one changed from `date` to `timestamp` loses its time. After such a
change, restart the app or run `await db.driver.expire_connections()`. `copy_into()` and
`stream()` always use the current types.

With `statement_cache_size=0`, each statement asks for its types just before it runs, outside
a transaction. Pause writes while a migration changes a type to one of the same size
(`bigint` to `double precision`): a write that lands between the two could be misread.

Inside your own transaction, a statement the server refuses because of the change ("cached
plan must not change result type") aborts the transaction, and the next one works.

## Savepoints belong to one task

Inside a savepoint (`tx.transaction()`), only the task that opened it may run statements:
`asyncio.gather` of statements inside a savepoint raises `QueryError`. Run them one after
another, or gather on the transaction itself, outside the savepoint.

## A stream paused past a server timeout

`stream()` holds a transaction open while you read. If your loop pauses longer than the
server's `idle_in_transaction_session_timeout`, PostgreSQL closes the connection without
saying why, so mizzle cannot tell it from a server restart: you get `ConnectionError` and
the pool's idle connections are replaced. Keep stream loops busy, or read the rows with a
plain select. A `transaction_timeout` on a single query is a `QueryTimeout`.

## Studio

- `like` filters compare the text form, so on a `citext` column they are case-sensitive.
  Use `ilike`.
- Read-only Studio refuses to start as a role that can read server files, run programs or
  signal other backends (a superuser, `pg_read_server_files`...). Connect it as a plain
  role with `SELECT` rights.
- On MySQL, read-only Studio refuses to start as a user with the `FILE` privilege.
- Composite columns are shown read-only.
- A key or filter on an array of a domain compares as the domain type, so the domain's
  check still runs on the value you filter by.
- The "contains" filter matches a value's PostgreSQL text and the form the grid shows. The
  whole text of a composite, or of an array with integers past 2^53, may not match: search
  for a part of it, or use `=`.
- "Contains" on a floating-point number searches the text the database makes of it, which can
  differ from the grid (SQLite writes `0.30000000000000004` as `0.3`): use `=`.
- In the SQL console, rows from `FETCH` on your own cursor are read by the driver, not as
  PostgreSQL text: `infinity` dates and month intervals show as Python values. Select
  such columns `::text` in the cursor's query.

## Less common server settings

- With `standard_conforming_strings = off` (off by default since PostgreSQL 9.1), a
  backslash inside an `N'...'` string, or a string continued on the next line, is read as
  an escape. Write such defaults as `E'...'` strings.
- Before PostgreSQL 17, changing a generated column's expression drops the column and adds
  it again, and re-creates the views that use it.
- A policy that names its own table with its schema (`app.items.owner`) is compared as
  written while another session holds a lock on the table, so `doctor` may report it once
  as changed. Write the column without the table name (`owner`).

## Migrations

- A migration names the tables of `public` without their schema, so PostgreSQL makes them in the
  first schema of the `search_path`. With a path such as `app, public` they go to `app`. Run
  migrations with a role or a URL whose `search_path` starts with `public`.
- PostgreSQL cannot undo `SET CONSTRAINTS ALL`. A migration that uses it also changes the
  constraints that later migrations in the same `migrate` or `reset` make.
- A role that cannot make temporary tables compares an expression as written, so `doctor` can
  report a check or a default that did not change. Give the role the `TEMPORARY` right.
- SQLite: after a custom migration, mizzle looks for new rows without a parent. In a
  `WITHOUT ROWID` or a renamed table it only counts them: a migration that repairs one such row
  and makes another passes.

## Time limits on a server that does not answer

mizzle waits 5 more seconds for the answer to a `ROLLBACK`, or to the cancel of an
`executemany`. Then it closes the connection. So a timeout or a cancel can take that much
longer when the server is frozen.

If you stop the event loop while `copy_to()` still writes, the driver can log an error. The file
is not complete. Wait for the task, or cancel it and wait for it, before the loop ends.

## Schemas other roles can write to

mizzle's own SQL names PostgreSQL's built-ins with their schema. Your queries, and the
asyncpg driver's type lookups, use the search path. See
[Production](production.md#schemas-other-roles-can-write-to).
