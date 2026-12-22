# MySQL

!!! warning "Experimental"

    MySQL support is new. Queries, relations, transactions and `create_all()` work.
    Migrations, `pull`, schema files and Studio do not work with MySQL yet.

Mizzle supports MySQL 8.4 and later. MariaDB is a different database: connecting to it raises
an error. The driver is an extra:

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
does not change a table that exists.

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

`text()` holds 64 KB. MySQL cannot use a `text()` or `blob()` column as a key or in an index:
use `varchar()` there.

## Inserts

MySQL has no `RETURNING`. On `insert().values(...)`, Mizzle makes `returning()` work with a
second query in the same transaction. The table needs a primary key, and each row must either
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
- `UNION` and `EXCEPT` treat `-0.0` and `0.0` as two values.
- `CREATE TABLE` and other changes to the schema commit the transaction.

These raise `QueryError`: arrays, `FULL JOIN`, `DISTINCT ON`, `TABLESAMPLE`, `cube()`,
`grouping_sets()`, `similar_to()`, `overlaps()`, full-text search, `at_time_zone()`, `to_char()`,
`age()`, `split_part()`, `regexp_match()`, `jsonb_set()`, `percentile_cont()`, `mode()`, and
`insert`, `update` or `delete` in a `with_()`. `LISTEN`, `NOTIFY`, materialized views and `COPY` do
not exist: `copy_into()` uses batched inserts.
