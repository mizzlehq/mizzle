<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/mizzlehq/mizzle/main/assets/logo-dark.png">
    <img alt="mizzle" src="https://raw.githubusercontent.com/mizzlehq/mizzle/main/assets/logo.png" width="300">
  </picture>
</p>

<h3 align="center">Fully typed async Python ORM for PostgreSQL, MySQL and SQLite</h3>

<p align="center">
  <a href="https://github.com/mizzlehq/mizzle">GitHub</a> •
  <a href="https://pypi.org/project/mizzle/">PyPI</a> •
  <a href="https://github.com/mizzlehq/mizzle/tree/main/examples/social">Example app</a> •
  <a href="https://github.com/mizzlehq/mizzle/releases">Releases</a>
</p>

<br>

## What's mizzle?

mizzle is an ORM for people who like SQL. You describe tables as Python classes and write
queries that read like the SQL they produce. Every row comes back typed, so your editor and
type checker know `user.email` is a `str` — no code generation, no plugins.

| Database | Versions | Install |
|---|---|---|
| PostgreSQL | 14 and later | `pip install mizzle` |
| [MySQL](https://mizzle.readthedocs.io/en/latest/guide/mysql/) | 8.4 and later | `pip install "mizzle[mysql]"` |
| [SQLite](https://mizzle.readthedocs.io/en/latest/guide/sqlite/) | built into Python | `pip install mizzle` |

Values are always sent as bind parameters, `update` and
`delete` refuse to touch a whole table by accident, and database errors never leak your
data into logs.

Need nested data? Relational queries load a user with their posts and comments in a single
SQL statement, typed all the way down.

## Ecosystem

Start with `mizzle init`: it asks which database you use.

**mizzle CLI** generates SQL migrations from your schema, applies them safely (even with
many app servers starting at once), pushes changes straight to a dev database, and pulls an
existing database into Python code or a `.mizzle` file.

**The `.mizzle` schema language** is a shorter way to write the same schema. `mizzle schema`
turns it into the Python module, so queries stay typed.

**mizzle studio** opens your database in the browser to browse, filter and edit data.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/mizzlehq/mizzle/main/docs/assets/studio-dark.png">
  <img alt="mizzle studio showing the products table" src="https://raw.githubusercontent.com/mizzlehq/mizzle/main/docs/assets/studio-light.png">
</picture>

## Quick look

```bash
pip install mizzle
mizzle init        # asks a few questions, then creates mizzle.toml, db/schema.py and migrations/
```

```python
from typing import final

from mizzle import Database, Table, eq, sql
from mizzle.pg import serial, text, timestamp, varchar


@final
class Users(Table, name="users"):
    id = serial().primary_key()
    email = varchar(255).not_null().unique()
    bio = text()
    created_at = timestamp(tz=True).not_null().default(sql("now()"))


async with await Database.connect("postgresql://...", schema=[Users]) as db:
    [ann] = await db.insert(Users).values(email="ann@example.com").returning()
    users = await db.select().from_(Users).where(eq(Users.id, ann.id))  # list[Users]
```

Or write the same table in a `.mizzle` file, and let `mizzle schema` write the Python:

```mizzle
table users {
  id         serial       @id
  email      varchar(255) @unique
  bio        text?                      // ? = may be NULL
  created_at timestamptz  @default(now())
}
```

```bash
mizzle schema db/schema.mizzle   # writes db/schema.py
mizzle generate    # write a migration from your schema
mizzle migrate     # apply it
mizzle studio      # browse the data
```

## In production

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

Writes, transactions and `FOR UPDATE` always use the primary. Behind PgBouncer in
transaction mode, pass `statement_cache_size=0`. CI tests real PostgreSQL and MySQL replicas,
PgBouncer and ProxySQL.

## Benchmarks

Operations per second, higher is better: the same queries on the same PostgreSQL 18 database,
median of 5 rounds ([benchmarks/bench.py](https://github.com/mizzlehq/mizzle/blob/main/benchmarks/bench.py)).

**A busy app:** 50 concurrent clients, 8 connections per library, and 1 ms of network
latency each way (2.2 ms round trip, like a database on another server):

| | mizzle | Tortoise | SQLAlchemy ORM | SQLAlchemy Core | Piccolo | Django |
|---|---:|---:|---:|---:|---:|---:|
| insert 1 row | **3,064** | 1,574 | 913 | 919 | 1,559 | 423 |
| bulk insert 1000 rows | 301 | 159 | 251 | **428** | 77 | 110 |
| get by primary key | **2,965** | 1,557 | 943 | 938 | 1,565 | 412 |
| select 1000 rows | **1,397** | 346 | 251 | 689\* | 324 | 233 |
| update by primary key | **3,019** | 1,557 | 929 | 907 | 1,570 | 425 |
| 100 users with their posts | **1,300** | 381 | 235 | 541 | 373 | 104 |

**One client, database on the same machine** (0.04 ms round trip, 4 connections):

| | mizzle | Tortoise | SQLAlchemy ORM | SQLAlchemy Core | Piccolo | Django |
|---|---:|---:|---:|---:|---:|---:|
| insert 1 row | **13,127** | 5,955 | 2,145 | 2,677 | 5,270 | 4,652 |
| bulk insert 1000 rows | **201** | 111 | 157 | 186 | 64 | 134 |
| get by primary key | **12,148** | 4,314 | 2,561 | 3,063 | 4,857 | 3,505 |
| select 1000 rows | **1,176** | 316 | 285 | 844\* | 367 | 370 |
| update by primary key | **11,312** | 4,591 | 2,036 | 2,771 | 5,014 | 3,986 |
| 100 users with their posts | **734** | 332 | 217 | 460 | 309 | 204 |

\* SQLAlchemy Core returns plain tuples; the ORMs build full row objects.

mizzle loads nested rows in one statement, so it pays one round trip where the others pay
two (over the network that beats even hand-written asyncpg doing two queries). Against raw
asyncpg, the driver under mizzle, it reaches 93–97% on single rows over the network (1000
rows: 79%, bulk insert: 35%) and 88–94% on the same machine. Python 3.14, mizzle 0.4.0,
Tortoise 1.1.9, SQLAlchemy 2.1.10, Piccolo 1.40.0, Django 6.1.4 (its async ORM runs queries
in one thread, on psycopg). The script's docstring explains each library's setup and the latency proxy. Run
it yourself:

```bash
docker compose up -d
uv run --with tortoise-orm --with "sqlalchemy[asyncio]" --with piccolo --with django \
  --with "psycopg[binary,pool]" python benchmarks/bench.py
BENCH_CLIENTS=50 BENCH_POOL=8 uv run ...  # the concurrent run
```

## What else is in the box

Joins, subqueries, CTEs, window functions, `UNION`, `CASE` and typed SQL functions;
identity, generated and auto-updated columns; pgvector and full-text search; views, row-level
security, policies and roles in migrations (custom migrations for the rest); streaming and batched inserts;
read replicas, timeouts and retries; and the [`.mizzle` schema
language](https://mizzle.readthedocs.io/en/latest/guide/schema-language/). See the
[changelog](https://github.com/mizzlehq/mizzle/blob/main/CHANGELOG.md) for examples.

## Learn more

The [example app](https://github.com/mizzlehq/mizzle/tree/main/examples/social) is a
complete FastAPI service built with mizzle: schema, migrations, relational queries,
Pydantic models, seed data and tests. Full documentation is at
[mizzle.readthedocs.io](https://mizzle.readthedocs.io), with
[llms.txt](https://mizzle.readthedocs.io/llms.txt) for LLM tools.

## License

[MIT](https://github.com/mizzlehq/mizzle/blob/main/LICENSE)
