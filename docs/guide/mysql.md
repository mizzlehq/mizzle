# MySQL

Queries, relations, transactions, migrations, `push`, `pull`, `.mizzle` schema files and Studio
work. Mizzle needs MySQL 8.4 or later, and is tested with 8.4 and 9.7. MariaDB is a different
database: connecting to it raises an error. The driver is an extra:

```bash
pip install "mizzle[mysql]"
```

## First query

```python
import asyncio
from typing import final

from mizzle import Database, Table, eq
from mizzle.mysql import boolean, create_all, serial, varchar


@final
class Tasks(Table, name="tasks"):
    id = serial().primary_key()
    title = varchar(200).not_null()
    done = boolean().not_null().default(False)


async def main() -> None:
    url = "mysql://user:password@localhost:3306/app"
    async with await Database.connect(url, schema=[Tasks]) as db:
        await create_all(db)
        [task] = await db.insert(Tasks).values(title="Try MySQL").returning()
        await db.update(Tasks).set(done=True).where(eq(Tasks.id, task.id))
        for row in await db.select().from_(Tasks).where(eq(Tasks.done, True)):
            print(f"{row.id}. {row.title} (done)")


if __name__ == "__main__":
    asyncio.run(main())
```

`create_all(db)` creates the tables that are missing, with their keys, indexes and checks. It
does not change a table that exists. For that, use [migrations](#migrations).

## The connection

Percent-encode special characters in the user name and password. The URL takes these options:

| Option | Meaning |
| --- | --- |
| `ssl-mode` | `DISABLED`, `PREFERRED` (the default), `REQUIRED`, `VERIFY_CA` or `VERIFY_IDENTITY` |
| `ssl-ca`, `ssl-cert`, `ssl-key` | Certificate files |
| `socket` | The path of a Unix socket |

`PREFERRED` and `REQUIRED` do not check who the server is. Use `VERIFY_IDENTITY` over a network
that you do not control.

Each connection uses UTC and a strict SQL mode, so a text that is too long is an error and is
never cut.

## In production

[Production](../production.md) has the pool, replicas and timeouts, which work the same. For MySQL:

- **Timeouts and cancels.** Mizzle ends the statement on the server with `KILL`, over a second
  connection. Leave room for these in `max_connections`.
- **Deadlocks.** MySQL can end a transaction, or one of two upserts that race, with a deadlock. It
  raises `SerializationFailure`. `db.retry()` runs the work again.
- **Large values.** A statement with more bytes than the server's `max_allowed_packet` (64 MB by
  default) raises `DatabaseError` before it is sent.
- **Failover.** After a lost connection, a read runs again by itself. A write raises
  `ConnectionError`, because MySQL may have done it already.
- **Server settings.** Mizzle sets its own `sql_mode`, time zone, character set, `autocommit` and
  `completion_type`. `server_settings` cannot change these, except a `sql_mode` without
  `NO_BACKSLASH_ESCAPES`.

- **ProxySQL.** It works. Mizzle sets session variables, so ProxySQL gives each connection of the
  pool its own server connection: keep `pool_size` within the server's limit.

CI runs load, cancels, deadlocks, killed and frozen connections, restarts, a replica, TLS and
values of 50 MB, and all MySQL tests also on a server with unusual settings and behind ProxySQL.

## Column types

Import the column builders from `mizzle.mysql`, not from `mizzle.pg`.

| Builder | Python type |
| --- | --- |
| `smallint()`, `integer()`, `bigint()`, `serial()`, `bigserial()` | `int` |
| `boolean()` | `bool` |
| `double_precision()` | `float` |
| `numeric(precision, scale)` | `Decimal` |
| `varchar(length)`, `char(length)`, `text()`, `mediumtext()`, `longtext()` | `str` |
| `varbinary(length)`, `binary(length)`, `blob()`, `longblob()` | `bytes` |
| `date()`, `time()`, `timestamp()` | `date`, `time`, `datetime` without a time zone |
| `timestamp(tz=True)` | `datetime` in UTC, from 1970 to January 2038 |
| `uuid()` | `UUID`, stored as text |
| `json[T]()` | `T` |
| `mysql_enum(Color)` | `Color` |
| `custom("year")` | what the driver returns |

`smallint()`, `integer()`, `bigint()`, `serial()` and `bigserial()` take `unsigned=True`. A
column with a foreign key must have the same type as the column it refers to, `unsigned` too.

`on_update_now()` on a `timestamp()` also adds `ON UPDATE CURRENT_TIMESTAMP` to the column, so an
update by another program sets it too.

`text()` holds 64 KB. MySQL cannot use a `text()` or `blob()` column as a key or in an index:
use `varchar()` there.

## Migrations

```bash
pip install "mizzle[mysql]"
mizzle init --dialect mysql
export DATABASE_URL=mysql://user:password@localhost:3306/app
mizzle generate
mizzle migrate
```

All commands work as in the [migrations guide](migrations.md), with these differences.

**MySQL cannot undo a `CREATE`, `ALTER` or `DROP`.** It commits each one at once, so a migration
has no transaction around it. Mizzle does this instead:

- All changes of one table are one `ALTER TABLE`. MySQL makes all of them or none.
- `migrate` records each statement that ran. When one fails, the statements before it stay.
- Fix the cause and run `mizzle migrate` again: it goes on with the statement that failed. You can
  edit that statement and the ones after it in `migration.sql`. The ones before it must stay as
  they are.
- When the connection was lost during a statement, MySQL may have finished it. `migrate` then
  says that a table or column exists already: remove that statement from the file.
- `reset` cannot undo its drops when it fails. Run it again.
- User variables (`SET @id = LAST_INSERT_ID()`) keep their values when a migration goes on.
- `mizzle seed` runs a file in one transaction when it only changes rows. A file with a `CREATE`,
  `ALTER` or `DROP` keeps the rows from before the error.

**Rows that are in the table.** A new `not_null()` column without a default gets `0` or an empty
text in the rows that exist, because MySQL does that. Give it a default that you want.

**Privileges.** `migrate` on a pulled baseline, `push`, `pull` and `info` compare tables with
the help of a temporary table. The user needs `CREATE TEMPORARY TABLES`.

**Custom migrations.** End each statement with `;`. A `CREATE TRIGGER`, `PROCEDURE`, `FUNCTION` or
`EVENT` goes on to the end of the file, because its body has `;` too: put it in a migration of
its own, or put `-- mizzle:breakpoint` after it. `DELIMITER` is not SQL: leave it out.

**Names.** The names of checks, and those of foreign keys, are shared by all tables of a database.

**Several databases.** A table with `schema="other"` is in another database. A foreign key can point
from the database of the URL to another one, but not back.

**Collation.** A table can have its own, which its columns take:
`class Tasks(Table, name="tasks", storage={"collate": "utf8mb4_bin"})`.

`pull` reads tables, columns, defaults, keys, indexes, checks, collations and comments. It lists
what Mizzle does not manage: views, triggers, procedures, events, partitions, full-text, spatial,
prefix and invisible indexes, and checks that are not enforced. It does not read storage engines
and other table options.

## Schema files

A [`.mizzle` file](schema-language.md) works for MySQL with `dialect = "mysql"` in the project
config, or `--dialect mysql`:

```mizzle
enum mood { happy, sad }

table users @storage(collate: "utf8mb4_bin") {
  id     serial       @id @unsigned
  email  varchar(255) @unique
  mood   mood         @default(happy)
  logins tinyint      @unsigned @default(0)
  edited timestamp    @default(now()) @on_update_now
  @@index(mood, email DESC) @name("users_mood")
}
```

`@unsigned` and `@on_update_now` are for MySQL only. An `enum` becomes the type of each column
that uses it. MySQL types without a builder are plain words (`tinyint`, `year`, `float`), or text
in backticks: `` `set('x','y')` ``. Views, roles, row-level security, partial indexes and `::`
casts are errors.

## Studio

`mizzle studio` works as with PostgreSQL (`pip install "mizzle[mysql,studio]"`). Some things are
MySQL's own:

- A binary value is hexadecimal with a `\x` prefix. So is a point or another shape; to write one
  you can also type its text, such as `POINT(1 2)`.
- `=` follows the collation of the column, so `ada` finds `Ada`. "Contains" ignores case, but not
  accents.
- The SQL console shows a `FLOAT` with 6 digits, as MySQL prints it. The table view and exports
  show all of them.
- Studio leaves out a table that Mizzle cannot manage, such as one with the primary key
  `(name(10))`. The log says why.
- A table without a primary key can be read, but its rows can be changed only with SQL.
- `mizzle studio --read-only` runs only `SELECT`, `WITH`, `TABLE`, `VALUES`, `SHOW`, `DESCRIBE` and
  `EXPLAIN`, without `FOR UPDATE`, `FOR SHARE` and `/*! ... */`. It refuses to start for a user with the `FILE` privilege, such as `root`: that user can
  read files of the server. Create a plain one:

```sql
CREATE USER studio_ro IDENTIFIED BY '...';
GRANT SELECT ON my_database.* TO studio_ro;
```

## Inserts

MySQL has no `RETURNING`. On `insert().values(...)`, Mizzle makes `returning()` work with a
second query in the same transaction. It raises an error when that query does not find each new
row, as when a trigger changes the key. The table needs a primary key, and each row must either
give it or leave it to `serial()`. On an update, a delete, an upsert or `from_select()`,
`returning()` raises `QueryError`: select the rows in the same transaction.

For an upsert, use `on_duplicate_key_update()`. It has no target, because MySQL looks at every
unique key of the table:

```python
from mizzle import excluded

await (
    db.insert(Stock)
    .values(sku="a1", amount=5)
    .on_duplicate_key_update({"amount": Stock.amount + excluded(Stock.amount)})
)
```

The insert returns the number that MySQL gives: 1 for a new row, and 2 for a row that it changed.

## What differs from PostgreSQL

- Text comparisons use the collation of the column. With MySQL's default, `"Bob"` equals `"bob"`,
  also in a unique key. `like()` follows the same rule. Set another collation with `collate()`.
- NULLs sort first. Pass `nulls="first"` or `nulls="last"` to `asc()` or `desc()` to choose.
- Division by zero gives NULL in a select.
- A cast of a text that is not a number gives the digits at its start, or 0.
- MySQL sets the columns of an update one after the other. Mizzle puts them in an order where each
  value reads the old row. When there is no such order, as when two columns swap their values, it
  raises `QueryError`.
- A value of another type next to a column raises `QueryError`. MySQL itself would convert it:
  there, `name = 0` is true for every name that does not start with a digit.
- A placeholder cannot be part of an expression in `group_by()`.
- A float inside a `json()` column can change in its last digit, because MySQL reads JSON text that
  way. A `double_precision()` column is exact.
- `UNION` and `EXCEPT` treat `-0.0` and `0.0` as two values.
- `CREATE TABLE` and other changes to the schema commit the transaction.

These raise `QueryError`: arrays, `FULL JOIN`, `DISTINCT ON`, `TABLESAMPLE`, `cube()`,
`grouping_sets()`, `similar_to()`, `overlaps()`, full-text search, `at_time_zone()`, `to_char()`,
`age()`, `split_part()`, `regexp_match()`, `jsonb_set()`, `percentile_cont()`, `mode()`, and
`insert`, `update` or `delete` in a `with_()`. `LISTEN`, `NOTIFY`, materialized views and `COPY` do
not exist: `copy_into()` uses batched inserts.
