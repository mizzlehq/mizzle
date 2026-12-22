# SQLite

Use SQLite for a local application, a test database or a small script. The driver uses
Python's built-in `sqlite3`. The example uses `RETURNING` (SQLite 3.35 or later).
Nested relationships and prepared lists need the SQLite JSON functions. A lookup in a JSON
column (`Posts.data["key"]`) needs SQLite 3.38 or later.
JSON comparisons, casts, `round_()` and date arithmetic call functions that Mizzle adds to
each connection. To run that generated SQL on a separate Python connection, call
`register(conn)` from `mizzle.dialects.sqlite.functions` first.
For nested reads of `real()` and `custom()` columns, Mizzle registers `__mizzle_real_text`
on each connection to preserve floating-point precision and signed zero. To run that
generated SQL directly on a separate Python connection, register the same function with
`conn.create_function("__mizzle_real_text", 1, repr, deterministic=True)`.
`like()` with a pattern that is a placeholder or an expression also calls
`__mizzle_like_glob`, registered from `like_glob` in `mizzle.dialects.sqlite.compiler`.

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
timezone-aware datetimes and returns them in UTC. `now()`, `.on_update_now()` and
`@default(now())` in a schema file use SQLite's `CURRENT_TIMESTAMP`, which has second precision and is evaluated
for each statement. On a `date` column, `@default(now())` uses `CURRENT_DATE`.
`current_date()` returns a Python date in UTC.

Use `get_field(document, "$.name")` to read a literal key named `$.name`. To read
nested values, use `get_path(document, ["people", "0", "name"])`. On an array,
`"0"` selects the first item and `"-1"` selects the last. On an object, each
segment selects the key with that exact name. The `get_field_text()` and
`get_path_text()` variants return text or `None`. On a JSON number, text or boolean,
`get_field(document, 0)` gives `None`; PostgreSQL gives the value itself. SQLite compares
keys only up to the first NUL character. Mizzle rejects NULs in object keys on
typed writes and lookups. Check existing documents imported through raw SQL
for such keys before using these helpers.

JSON columns, `get_field()` and `get_path()` compare and sort as PostgreSQL's `jsonb`: `1.0`
equals `1`, integers of any size stay exact, key order does not matter, and values of
different types sort as null, string, number, boolean, array, object, with an empty array
before all of them. Arrays and objects sort by size first. Strings sort by their UTF-8
bytes, where PostgreSQL uses the database's collation. These comparisons read every row,
so for a large table compare `get_field_text()` instead, which can use an index on the same
expression. `distinct()` and `UNION` still compare the stored JSON text. JSON next to a text,
boolean or date expression raises `QueryError`, as PostgreSQL has no such comparison.

An interval as text, in `concat()` or a cast to `text()`, is its number of microseconds.

Dates and timestamps support this arithmetic, exact to the microsecond:

| Expression | Result |
| --- | --- |
| `date - date` | `int`, the number of days |
| `timestamp - timestamp` | `timedelta` |
| `date` or `timestamp`, plus or minus a `timedelta` | `datetime` |

Any other arithmetic on them raises `QueryError`. `date_trunc()` and `extract()` do not exist
on SQLite. All timestamps with a time zone are UTC, so `cast(at, date())` gives the UTC day.

`cast()` follows PostgreSQL: text such as `"yes"` or `"off"` casts to a boolean, a float rounds
to the nearest integer (a half to the even one), and text that is not a number or a date
raises an error. A float cast to text keeps its fraction (`2.0`, where PostgreSQL writes `2`).

An expression written to a column of another type, in `set()`, `from_select()` or an upsert,
is converted the same way: `set(count=Items.price)` stores a rounded integer. `QueryError`
refuses the pairs that have no conversion, such as a number to a date, or any other type to
`json`. An expression whose type Mizzle does not know, such as `sql()`, is stored as it is.

`date()` reads `YYYY-MM-DD` and `timestamp()` reads ISO 8601 text that starts with it. Other
text that another program stored, such as a Unix time, raises `DatabaseError`. A timestamp stored with an offset or a `Z`
is read as UTC, as a naive datetime without `tz=True`.

Integers have 64 bits. A bigger number can be compared, but raises `QueryError` in
arithmetic, and so does a `Decimal` with a fraction that a float would round to a whole
number. When the result of arithmetic in the database passes 64 bits, SQLite makes it an
approximate float without an error, and `set(n=Items.n + 1)` stores that float. A `STRICT`
table refuses it, and so does `check("n_is_integer", sql("typeof(n) = 'integer'"))` on a
column that is not null. Division and `mod()` by zero give NULL instead of an error.

NULLs sort first on SQLite and last on PostgreSQL. Pass `nulls="first"` or `nulls="last"` to
`asc()` or `desc()` to get the same order on both.

Schema expressions such as `check()` cannot call Mizzle's functions. There, a JSON field
can only be compared by equality or with a number, a cast to an integer drops the fraction,
and casts to a boolean or a date, date arithmetic and rounding to negative digits raise
`QueryError` where SQLite alone would get them wrong.

`like()` and `not_like()` are case-sensitive, as on PostgreSQL, and a backslash
escapes `%`, `_` or itself. A pattern that ends in an unescaped backslash raises an
error, as on PostgreSQL. `ilike()`, `lower()` and `upper()` fold ASCII letters only,
so `ilike(name, "ä%")` does not match `"Ärger"`. `avg()` of integers and `round_()`
with digits return a `Decimal` computed from a float, so they keep about 15 significant
digits (`round_()` of an integer is exact). `current_timestamp()` returns a UTC datetime with second precision.

SQLite assigns a row ID when an `integer().primary_key()` column is omitted on insert.
Use `serial().primary_key()` when deleted IDs must never be reused. This enables
SQLite's `AUTOINCREMENT` policy. A named table-level primary key on one integer
column also receives an automatic ID. For composite keys on ordinary SQLite tables,
use `.not_null()` on each column that must have a value. SQLite can otherwise accept
multiple rows with a null key component.

Set `storage={"strict": True}` on the table for a `STRICT` table. Use the native
`integer`, `text`, `real` and `blob` builders there. Other builders use declared type
names such as `JSON TEXT` so a later pull can recover the Python type. Set
`storage={"without_rowid": True}` for a `WITHOUT ROWID` table and supply its primary
key on insert. The two settings can be combined.

`await create_all(db)` creates missing tables and indexes from the registered Python
models in one transaction. It leaves existing definitions unchanged. Foreign key checks
are enabled when the connection opens.

Use the usual query builders for joins, common table expressions, upserts, returning
rows, streaming and relational queries. Models use `main` by default, even when a
temporary table has the same name. Use `insert_many()` when rows omit different
fields. It splits them into statements so SQLite can apply the appropriate defaults.
For raw `executemany()` statements, numbered parameters such as `$2` or `?2` refer to
the second value in each row, regardless of where they first appear in the SQL.
Use `Database(dialect=SQLiteDialect())` with `SQLiteDialect` from `mizzle.sqlite` to
compile queries offline.

## Start a project with migrations

Run these commands in a new project directory. A file URL lets separate CLI runs
open the same database.

```bash
mizzle init --dialect sqlite
export DATABASE_URL=sqlite:///app.db
mizzle generate
mizzle migrate
mizzle doctor
```

The starter project includes `db/schema.py`, `migrations/` and a `mizzle.toml` with
the following settings.

```toml
dialect = "sqlite"
schema = "db.schema"
out = "migrations"
url_env = "DATABASE_URL"
```

Edit the schema and run `mizzle generate` again. Review the SQL with
`mizzle migrate --dry-run`, apply it with `mizzle migrate` and check the recorded
history with `mizzle status`. To migrate during application startup, use
`await migrate(db, "migrations")` from `mizzle.kit`.

SQLite takes a write lock with `BEGIN IMMEDIATE` before reading the migration
history. Pending migrations and their history records commit together. Simple column
additions use `ALTER TABLE`. Changes that need a new table copy the data, replace
the old table, and recreate the indexes. Before a generated migration drops or
rebuilds a table, Mizzle compares its live definition with the previous snapshot.
If they differ, review the changes with `mizzle doctor` and reconcile the schema
before retrying. This protects data and indexes added outside the migration history.

Custom migrations run with foreign key actions such as `ON DELETE CASCADE` enabled, so
`DROP TABLE` deletes the rows of child tables. To rebuild a table by hand, turn them off first:

```sql
PRAGMA foreign_keys = OFF;
CREATE TABLE users_new (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
INSERT INTO users_new SELECT id, name FROM users;
DROP TABLE users;
ALTER TABLE users_new RENAME TO users;
PRAGMA foreign_keys = ON;
```

SQLite itself ignores this PRAGMA inside a transaction. Mizzle applies it to the statements
that follow, up to the end of the file, and still runs the file in one transaction. Before
the commit, it checks that there are no new broken foreign keys. `auto_vacuum`, `encoding`,
`journal_mode` and `page_size` cannot change inside a transaction: a migration that sets one
logs a warning, so set them on the database yourself.

Generated rebuilds suspend foreign key actions while replacing the table. Mizzle checks
foreign keys before commit, including references to missing tables. It refuses only
the problems a migration adds: rows that already referred to a missing row stay as
they are, unless the migration changes or renames the columns of that foreign key.
Allow space for the copy and take a backup before changing a populated database.

In SQLite, a subquery in `returning()` that reads the changed table sees the new rows;
PostgreSQL shows it the rows from before the statement.

When a column changes type, the generated SQL converts the values whose meaning is clear:
`'5'` to an integer, `'true'` to a boolean, `true` to the text `'true'`, text to the bytes of a
blob, a timestamp to its date, a date to midnight, and ISO 8601 text to a date or timestamp. A
value that does not fit, such as `'abc'` or `1.5` for an integer, a Unix time for a timestamp,
or text that is not JSON, stops the migration with an error that names the column, and nothing
changes. Correct such values in a custom migration first. This SQL uses only SQLite's built-in
functions, so any SQLite program can run it. Values of a `custom()` type are copied as they are,
but SQLite itself turns text that looks like a number into that number in a column with a
numeric type, such as `DECIMAL`, or `ANY` outside a `STRICT` table: `'007'` becomes `7`.
A number that the new type holds only roughly is rounded: a whole number above 2^53 that
becomes `real()`, or a `real()` that becomes `text()`.

SQLite checks every view and trigger when a table is renamed, so a broken one anywhere in the
database stops the rename. The error names it: fix it or drop it first.

Give renames explicitly, for example `mizzle generate --rename users.name=nickname`.
Use `mizzle generate --custom` for custom SQL. The migration runner owns the
transaction. Keep transaction control and nontransactional statements out of the
migration file.

## Push, pull and schema files

Use `mizzle push --dry-run` to see the SQL that would bring a development database
in sync with your model. `mizzle push --force` applies the changes directly. Changes
that can lose data still require confirmation or `--allow-data-loss`.

For an existing SQLite database, set `DATABASE_URL` to its file and use
`mizzle pull` to generate Python models. Review the output before using it. A first
pull creates a baseline migration that can also initialize an empty database.
On an existing database, the baseline checks the definitions of the tables it
will adopt. A matching table name alone is insufficient.
`mizzle pull --out app.mizzle` writes the schema language form.

A SQLite schema file can use `int`, `serial`, `text`, `real`, `bool`, `blob`,
`json`, `date`, `timestamp`, `timestamptz` and `untyped`.

For a column without a declared type, `pull` writes `untyped()` in Python.
Each row can store a different SQLite value type. Use `blob()` for binary data.
SQLite requires an explicit type on every column in a `STRICT` table.

```mizzle
table tasks {
  id    int  @id
  title text
  done  bool @default(false)
}
```

Run `mizzle format app.mizzle` and `mizzle schema app.mizzle --out db/schema.py`
in the SQLite project, then generate migrations as usual. Outside a project,
pass `--dialect sqlite` to either command.

## Studio

Install `mizzle[studio]` and run `mizzle studio` from the project root. Use
`mizzle studio --read-only` to open an existing file in SQLite's read-only mode.
The grid supports filtering, sorting, editing by primary key and CSV or JSON export.
The grid shows a blob as hexadecimal with a `\x` prefix. A cell that holds a blob, or
an empty cell in a `BLOB` column, takes hexadecimal the same way; any other cell keeps
the text you type. Filters compare a blob by that hexadecimal form. In a column with
no type or a `BLOB` type, and in an `ANY` column of a `STRICT` table, a filter value such
as `5` or `1.5` matches number cells by value and text cells as text. The grid shows an
infinite `REAL` as `inf` or `-inf`. Typing that text over a `REAL` cell stores the number,
as it does in an empty cell of a column declared `REAL`, `FLOAT`, `DOUBLE`, `NUMERIC` or
`DECIMAL`; anywhere else it stays text. A filter for `inf` matches both. An integer,
`NUMERIC` or `DECIMAL` column refuses a number outside 64 bits that SQLite would round; a
fraction is still stored as a float. A text cell that is not
valid in the database's encoding shows its bytes as hexadecimal: saving it unchanged
keeps them, and plain text replaces them. The SQL console cannot show such a cell. The "contains"
filter ignores case only for ASCII letters, as SQLite's `LIKE` does, so `é` does not
match `É`. The SQL console, relationship diagram and structure editor use the
configured SQLite database.

## Connections and limits

Each `Database` serializes work on one connection in a dedicated thread. Pool sizes
and idle expiry have no effect. A transaction or stream holds the connection until it
ends. Inside `async with db.transaction() as tx`, use `tx` for every query. Nested
transactions use savepoints. Mizzle rejects raw transaction control statements
and changes to `PRAGMA query_only` inside these blocks. Pass `readonly=True` to
`db.transaction()` to prevent writes. The supported isolation level is `serializable`.

`acquire_timeout` limits the wait for the connection. `connect_timeout` sets SQLite's
lock wait. `query_timeout` limits individual statements. All three use seconds.
Connection settings such as PRAGMAs persist between queries.

One statement can have 32,766 parameters, or as many as your SQLite library was built for.
A query with more raises a `QueryError`. `insert_many()` splits its rows for you, and
`in_(column, placeholder("ids"))` sends a list of any length as one parameter.

The migration kit manages tables and indexes in `main`. Use custom SQL for views
and triggers. Pull reports these objects and a rebuild stops if an existing trigger
would be lost. Views and triggers of other tables that use a rebuilt table keep working
while the columns they use remain. A rebuild that drops or renames such a column stops
and names the view or trigger: drop it and recreate it in a custom migration. The check
covers views and triggers that worked before the migration. One that already failed, for
example because it uses a function, a collation or a module that only your application
loads, is left alone, so check it yourself when you drop or rename a column it uses. The
same goes for a view or trigger that writes a string in double quotes, `"text"`, and also
names the column in double quotes: SQLite reads an unknown `"name"` as the string
`'name'`. Write strings in single quotes. `mizzle reset` runs the whole history again, so it
also stops at a view that one migration breaks and a later one repairs.

Pull and rebuild also stop for definitions Mizzle cannot reproduce,
including constraint-level `ON CONFLICT` policies, `PRIMARY KEY DESC`, and sort or
collation modifiers inside a `UNIQUE` key. Use a custom migration for these tables.
Virtual tables (FTS5, R*Tree) and attached databases are outside schema management:
pull, push and Studio skip virtual tables and their shadow tables. When the module of a
virtual table is not loaded, as with an extension such as sqlite-vec, SQLite cannot tell
which tables are its shadow tables. Mizzle then skips every table whose name starts with
the virtual table's name and an underscore, so give your own tables other names.
Pull preserves external declarations such as `DECIMAL(12,2)` and `VARCHAR(80)`
using `custom("DECIMAL(12,2)")` in Python or a backtick-quoted type in a schema
file. These columns use the Python values returned by `sqlite3`. Review generated
models before relying on a specific Python type.

A `--` comment at the end of a raw `sql()` index key or condition is safe. Inside a
function call, such as `lower(sql("name -- note"))`, use `/* note */` instead.

PostgreSQL-specific features such as arrays, row locks, read replicas, `LISTEN`,
`NOTIFY` and native `COPY` are unavailable. `contains()`, `contained_by()`,
`overlaps()`, `has_key()`, `has_any_key()`, `has_all_keys()`, `regex()`,
`similar_to()`, `rollup()`, `cube()` and `grouping_sets()` raise `QueryError`. `copy_into()` uses batched inserts.
