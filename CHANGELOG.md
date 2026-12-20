# Changelog

## Unreleased

- Writes from Pydantic models retain explicitly set fields when serialization
  aliases are enabled. CTEs and subqueries decode projected values by SQL name.
- Adding an identity to a populated table respects its start, direction and
  increment. Schema discovery ignores query aliases.
- Migration planning distinguishes enum casts from unrelated names and
  strings, and recognizes escaped identifiers in generated expressions.
- Enum arrays retain their dimensions in generated Python types. Enum names
  containing brackets or matching built-in types work in migrations and casts.
- JSON and JSONB arrays support exact decimals. Nested JSONB defaults compare
  consistently with PostgreSQL, and JSON array defaults preserve exponents.

- Comparisons on the left of `IN` and `NOT IN` keep their parentheses, so
  nested filters select and update the intended rows.
- Migrations preserve stored values when removing a generated expression
  and widening its source together. They also handle renamed sources and
  SQL expressions that reference a replaced enum.
- Type generation distinguishes same-named enums imported from different
  modules. Studio preserves signed zero and decimal scale in array input.
- Cancelling `Database.close()` lets shutdown finish for the primary and
  all replicas. A second call waits for the same shutdown.

- COPY resolves table aliases to the physical table and schema. Bulk upserts
  run Python update hooks only for actual batches. Cancelling a pool shutdown
  no longer leaves idle connections open.
- Migration directives inside SQL literals and block comments stay inert.
  Schema validation catches duplicate default-schema tables. Migrations handle
  enum name collisions, views of replaced enums and generated columns whose
  source changes type or collation.
- Queries support filtered ordered-set aggregates and nested comparisons.
  Direct array reads and writes apply scalar converters across dimensions,
  including `custom()` columns without `py_type`.
  Pydantic accepts numeric scales larger than the precision.
- Studio preserves plain JSON documents that PostgreSQL cannot convert to
  JSONB and keeps JSON strings intact in arrays of domains.
- Schema files distinguish dotted enum names from qualified references.
  Type generation handles read-only tables and duplicate class names.

- Related rows preserve multidimensional arrays and return time zone aware
  timestamps in UTC. Relations reject keys from unrelated tables, and default
  Pydantic update models omit every column in a composite primary key.
- Studio preserves JSON strings and nested documents when entering values
  for `json[]` and `jsonb[]` columns.
- Enum migrations now handle quoted names and names shared with built-in
  types. Generated schemas retain enums used only by views.
- Schema generation rejects zero bit widths, repeated storage options and
  conflicting index names on materialized views. Foreign keys and editor
  completions distinguish literal dots in table names from schema separators.

- Pulling a schema into `.mizzle` now preserves multiline view definitions,
  empty enums, numeric enum labels and built-in types that share an enum's name.
- Schema validation now reports duplicate enum labels, invalid identity options,
  empty view queries and references on view columns. Long numeric options with
  leading zeros parse normally. Out-of-range values produce a schema error.
- Schema generation now handles long zero-padded integers and keeps text with
  non-ASCII digits quoted. PostgreSQL defaults preserve the element widths of
  multidimensional `char` and `bit` casts, timestamp rounding and finite dates
  at the limits of Python's datetime range.
- Fixed: a text default like `"00123"` lost its leading zeros, a cast in a SQL default
  (`5 / 2::numeric`, `1.9::int`, `'abc'::varchar(1)`, `'00123'::int`, `'abc'::char`)
  was dropped, a quoted jsonb or bit default like `'123'` lost its quotes, a
  timestamptz literal inside an expression was rewritten, and an enum default
  behind other casts became the plain label. A default with casts may show one
  `SET DEFAULT` change after the upgrade.
- Fixed: `pull` wrote a domain named `double` as the built-in type.
- Fixed: `pull --update` could record a change and then fail to write the file; the
  retry then said it was up to date.
- Fixed: `.mizzle` files now reject `@login(false)`, `@using()` or a bare `@using`,
  two policies with one name, two primary keys, two `->` on one column, and
  attributes on view columns.
- Fixed: Python generation for non-Latin table names and for vector types without
  a size.
- Fixed: the editor finds columns of a one-line table, and completes names that
  need backticks with them.
- Fixed: `copy_into()` on a table with a `custom()` column checks `columns=` and
  every row before it inserts, as COPY does. `copy_into()` reads each Pydantic
  model once.
- Docs: `.mizzle` code is colored. mizzle adds a `mizzle` language to Pygments.

## 0.4.1

- New: go to definition in `.mizzle` files. In VS Code and Zed, Ctrl+click a table, column
  or enum name to jump to where it is defined.
- New: completion in `.mizzle` files: column types, `@` attributes, `@@` rules, table and
  column names after `->`, and the values `@on_delete(...)` and other attributes take.
- Fixed: a column typed `cosine_distance` (or another vector operator) ended in a
  traceback; it is now a type as written, like `citext`.

## 0.4.0

- New: the `.mizzle` schema language, a short way to write a schema. `mizzle schema app.mizzle`
  writes the Python module from it, and `mizzle pull --out app.mizzle` writes one from a
  database. It covers everything a Python schema can hold.
- New: `mizzle format` lays out `.mizzle` files, and `mizzle lsp` gives editors errors as you
  type and formatting. Extensions for VS Code and Zed use it.
- Docs: a FastAPI guide.
- Fixed: a column default of an empty array (`ARRAY[]::text[]`) lost its type, and the table
  could not be created.
- Security: mizzle no longer reads JSON with orjson. Its parser can give a value to the
  wrong key (CVE-2026-111182), and no fixed version exists yet. `mizzle[speed]` now
  installs nothing extra.
- PostgreSQL 19 support. CI now tests 15 to 19; 14 still works but is no longer tested.
- Faster queries: mizzle has its own connection pool. A single-row query is about 20% faster
  (inserts up to 75%) and close to raw asyncpg with the same pool settings.
- Fixed: raw `sql()` with `OR` inside chained `.where()` changed extra rows.
- Fixed: a `numeric(p, s)` model field gave two errors for a value that did not fit, one of
  them an internal "expected NaN". It now gives one.
- Fixed: OpenAPI showed `bit`, `varbit`, `point` and `line` fields as any value. They now show
  their JSON form: a string of 0s and 1s, `[x, y]` and `[A, B, C]`.
- Fixed: migrations could cut enum values to a shorter `varchar` without `--allow-data-loss`.
- Fixed: two constraints with the same generated name kept only one; now an error.
- Fixed: Studio rounded big numbers in array cells.
- Fixed: a failed squash adoption deleted migration history.
- Fixed: `copy_to()` with raw SQL could leak session settings to the next query.
- Fixed: `copy_into()` ran Python defaults twice for the first row.
- Fixed: `insert_many()` ignored rows with a `from_select()` conflict template; now an error.
- Fixed: `insert_many()` with `sql()` values could exceed the parameter limit.
- Fixed: migrations that widen a column with its generated column, change a unique index a
  foreign key uses, or change a collation under a view.

## 0.3.3

- `tsvector()` and `tsquery()` columns in `mizzle.pg` for full-text search; `pull` writes them.

## 0.3.2

- `generate` renames, removes and reorders enum values: `--rename status.done=finished`
  for a rename; a removal or a new order creates the type again and converts its columns.
- Open connections recover by themselves after a migration creates a type again: before
  PostgreSQL 17 each one failed with "cache lookup failed for type" until a restart.

## 0.3.1

- `db.listen()` and `db.notify()` for LISTEN / NOTIFY. The listener uses its own
  connection, reconnects by itself and tells you with a `Reconnected` event.
- `db.copy_into()` and `db.copy_to()`: the fastest bulk load, and exports to CSV, text or
  binary.
- Install `mizzle[speed]` to read json and jsonb values with orjson, 1.5 to 3 times faster.
  Values stay exactly the same.

## 0.3.0

### New

- `custom("type")` for columns of any type mizzle has no helper for: domains, composites,
  ranges, `citext`, extension types. Use `decode=` and `encode=` to convert values.
- `mizzle generate --custom --record-schema` for changes you write by hand, such as
  renaming an enum value.
- New docs pages: [All features](https://mizzle.readthedocs.io/en/latest/features/) and
  [Known gaps](https://mizzle.readthedocs.io/en/latest/gaps/).

### Changed

- mizzle now manages tables, columns, indexes, constraints, enums, views, policies and
  roles. Functions, triggers, extensions, domains, partitions and grants are left alone:
  write them in a custom migration.
- Range, geometry, `citext`, `hstore`, `ltree`, `xml`, `money` and text-search column types
  moved to `custom("type")`.
- A savepoint belongs to the task that opened it. Other tasks cannot use the transaction
  while it is open.
- `values(model)` and `set(model)` run Pydantic serializers and keep nested defaults.

### Removed

- `Database.listen()` and `notify()`. Use asyncpg's `add_listener` on your own connection.
- `copy_into()` and `copy_from()`. Use `insert_many()`.

### Fixed

- Changing the type of a column that a generated column uses.
- Filters on CTE, subquery and `coalesce()` columns now convert enum and custom values.
- Exact `Decimal` values inside json and jsonb.
- Clearer errors for bad database URLs, which never show the password.
- Many smaller fixes in migrations, Studio and queries.

## 0.2.4

- Faster row building: each table's row decoder is generated once (fixed column positions
  in a dict display) and cached. Selecting 1000 rows is about 1.75x faster, nested
  relational queries about 1.25x.

## 0.2.3

- `reset_connections="auto"` is the default: a connection's session state is reset when it
  goes back to the pool only after a statement that may have changed it (raw `sql(...)`, a
  function named with `func()`, `listen()`, direct connection use). This saves a round trip
  per query: about 2x faster single-row work over a real network. Open transactions are
  still always rolled back. Pass `reset_connections="always"` if triggers or database
  functions change session settings themselves (`SET` or `set_config(..., false)` without
  `LOCAL`, session advisory locks, temp tables).
- A function named with `func("...")` now counts as possibly changing the session, so the
  connection is reset after it (before, `func("set_config", ..., False)` with `"auto"`
  could leak a setting to the next user).
- Benchmarks against Tortoise, SQLAlchemy (ORM and Core), Piccolo and Django, with 50
  concurrent clients and network latency (`BENCH_CLIENTS`, `BENCH_POOL`, Toxiproxy).

## 0.2.2

- `mizzle pull --update`: follow a schema another app owns (microservices on one
  database). It rewrites your schema module from the database and records what changed
  as a migration that runs nothing.
- `mizzle pull`: a column named like a type or helper the class body calls (`text`, `date`,
  `time`, `integer`, `sql`, `one`...) or like an enum class is written as `text_ =
  text(name='text')`. Before, `text = text()` shadowed `text()` for the rest of the class,
  and the module failed to import.
- `mizzle pull` imports `sql` only when the module uses it.

## 0.2.1

- `cross_join(Table)`: `CROSS JOIN`, every row with every row of the other table.
- Comparisons (`eq`, `ne`, `gt`, `gte`, `lt`, `lte`) type-check with a nullable column on one
  side and a non-null value or column on the other: `eq(Users.manager_id, boss.id)`.
- `mizzle typegen` imports only the `typing` names it uses, so strict checkers accept it.
- A `listen(reconnect=True)` whose connection the server killed no longer logs a warning
  with a traceback when that connection cannot go back to the pool.
- Docs on Read the Docs: <https://mizzle.readthedocs.io>, with `llms.txt` and
  `llms-full.txt` for LLM tools.

## 0.2.0

**Upgrading from 0.1**

- Generated constraint names longer than 63 bytes are now shortened with a hash of the
  full name and keep their `_key`/`_fkey`/`_pkey` suffix. The first `generate` after
  upgrading renames those constraints (nothing is dropped).
- Functions in snapshots are keyed by name and arguments (`public.add(a integer)`), so
  overloads are separate functions. Older snapshots are read as before: nothing changes.
- A recreated view now gets two more statements, which keep its privileges, owner and
  comment.
- `push` and `generate` now see non-btree indexes (GIN, GiST, HNSW...). One that exists in
  the database but not in the schema is dropped, like btree indexes always were.

**Queries**

- Arithmetic on number columns: `db.update(Items).set(stock=Items.stock - 1)`.
- `case_().when(cond, value).else_(default)`, `coalesce`, `nullif`, `greatest`, `least`,
  `cast(expr, text())`.
- Functions: `lower`, `upper`, `trim`, `length`, `concat`, `abs_`, `round_`, `now`,
  `current_date`, `date_trunc`, `extract`, and `func[T]("name", ...)` for any other
  function (the name is checked, values are always bound).
- `q1.union(q2)`, `union_all`, `intersect`, `intersect_all`, `except_`, `except_all`.
- Window functions: `row_number()`, `rank()`, `dense_rank()`, `lag`, `lead`,
  `first_value`... and aggregates with `.over(partition_by=..., order_by=..., frame=...)`.
- Table aliases for self-joins: `manager = alias(Employees, "manager")`.
- Full-text search: `to_tsvector`, `websearch_to_tsquery` (and friends), `ts_rank`,
  `matches(vector, query)`.
- `not_like`, `not_ilike`, `regex`, `not_regex`, `similar_to`, `not_similar_to`.
- Date and time arithmetic: `Events.at + timedelta(days=1)`, `Events.at - Events.started`
  (an interval), `date - date` (days). Typed: the result is `Expr[datetime]`,
  `Expr[timedelta]` or `Expr[int]`.
- `+` on text joins with `||`: `Users.first + " " + Users.last` (NULL gives NULL).
- Named windows: `q.window("w", partition_by=..., order_by=...)` and `.over("w")`.
- `ts_rank(v, q, weights=[...], normalization=n)` and `ts_rank_cd(...)`.
- Subqueries in FROM and JOIN: `sub = db.select({...}).from_(T).subquery("x")`, then
  `sub.c("n", int)`. Their columns (and CTE columns) decode like the inner column, so an
  enum comes back as the enum.
- `db.query(alias(Users, "u")).find_many(...)`.
- `order_by` after `union`/`intersect`/`except` takes expressions, not only columns.
- `db.insert(T).values(...).overriding_system_value()` (and `overriding_user_value()`) to
  set a `GENERATED ALWAYS` identity column.

**Columns**

- Identity columns: `integer().generated_always_as_identity()`,
  `.generated_by_default_as_identity(start=, increment=)`.
- Generated columns: `.generated_always_as(sql("..."))`, stored or virtual (PostgreSQL 18).
- `.on_update(fn)` and `.on_update_now()`: set on every `update()` and upsert, like
  Prisma's `@updatedAt`.
- pgvector: `vector(1536)`, `halfvec(n)`, `sparsevec(n)`, `l2_distance`, `cosine_distance`,
  `inner_product`; migrations create the extension.
- `tsvector()` and `tsquery()` columns.
- `timestamp()` and `time()` take `precision=`.
- `index(...).using("gin" | "hnsw" | ..., opclass)` and `.with_(...)` storage options.

**Database objects in migrations**

- Extensions: `extension("pg_trgm")`.
- Views and materialized views (`db.refresh(View)`), queryable like tables.
- Row-level security: `rls()` and `policy(...)` in `config()`.
- Roles: `role("admin", create_role=True)`; mizzle never drops roles it does not manage.
- Functions and triggers: `function(...)`, `trigger(...)`.
- Function overloads: functions with the same name and other `args` are separate
  functions.
- Function options: `strict=`, `leakproof=`, `parallel="safe"`, `cost=` and
  `settings={"search_path": "public, pg_temp"}`. SQL-standard bodies (`RETURN a + b`,
  `BEGIN ATOMIC ... END`) are written as is, without quotes.
- Triggers: `update_of=[Items.price]` (`UPDATE OF price`), transition tables
  (`new_table="added"`, `old_table=`), and `INSTEAD OF` triggers on views
  (`trigger(..., on=SomeView, timing="instead of")`).
- Grants: `grant(["select", "insert"], to=[reader])` in a table's or view's `config()`.
  Migrations grant what is declared and revoke what was declared before. `push` never
  revokes from roles the schema does not name. When a view is dropped and created again,
  its privileges, owner and comment are kept, also grants made outside the schema.
- Enums in another schema: `pg_enum(Mood, schema="app")`.
- Identity options: `min_value=`, `max_value=`, `cache=` and `cycle=`, next to `start=` and
  `increment=`.
- Index operator classes per key: `.using("btree", [None, "text_pattern_ops"])`.
- `mizzle.supabase`: Supabase roles, `auth_uid()`, `auth_jwt()`, `auth_role()`, and
  `crud_policy(...)` for the usual policies.

**Bulk and streaming**

- `async for row in query.stream(batch_size=1000)` reads any number of rows with little
  memory (selects and relational queries).
- `db.copy_into(Users, rows)` loads rows with COPY (~3x faster than INSERT);
  `db.copy_from(query, "out.csv")` exports.
- `db.insert_many(Users, rows)` splits big inserts into batches in one transaction.
- `db.listen("channel")` and `db.notify("channel", payload)`.
- `listen(..., reconnect=True)` listens again after a lost connection and yields a
  `Reconnected` event first, so the gap is never silent.
- `listen(..., max_queue=n, overflow=...)`: `"raise"` (`ListenerOverflow`), `"drop_oldest"`
  or `"block"` (stop reading until the consumer catches up; nothing is lost).
- Through a connection pooler `listen()` raises `DatabaseError`: PgBouncer in transaction
  or statement mode drops notifications. If the pooler runs in session mode, pass
  `listen(..., pooler_session_mode=True)`; listen() then checks that a test notification
  arrives.
- `insert_many(..., on_conflict=db.insert(T).on_conflict_do_update(...))` upserts in
  batches: the template `Insert` gives the conflict clause.

**Read replicas**

- `Database.connect(url, replicas=[...])` opens a pool to each read replica. Plain selects
  and relational queries go to the replicas in turn. Writes, `FOR UPDATE`, raw `execute()`,
  transactions and migrations always use the primary.
- `db.primary` sends a query to the primary, for reading your own writes while replicas lag:
  `await db.primary.select().from_(Users)`.
- If a replica cannot give a connection, the read goes to the primary.
- `FOR UPDATE` anywhere in a query (also in a CTE or subquery) sends it to the primary.
  Raw `sql(...)` inside a select still reads from a replica: use `db.primary` for functions
  that write, such as `nextval()`.

**Pool settings**

- `pool_min_size` (default 1) and `max_idle` (seconds before an unused connection closes,
  default 300) join `pool_size`.

**Query timeouts**

- `query_timeout=` on `Database.connect` cancels any statement that runs longer.
- `db.with_timeout(seconds)` changes it for some queries, also inside a transaction.
- A timeout raises the new `QueryTimeout` error. Postgres `statement_timeout` raises it too.

**Retries**

- `await db.retry(fn, attempts=3)` runs `fn` again on `SerializationFailure` (serialization
  conflicts and deadlocks), with backoff. `fn` should open its own transaction.

**Speed**

- Faster row decoding, query building and bulk inserts. Against Tortoise ORM, mizzle is
  1.2–2.3x faster across the benchmark in `benchmarks/bench.py`.
- Nested relational queries without a `limit` use simpler SQL.
- `reset_connections="auto"` (opt-in) skips the session reset after queries mizzle built
  itself: up to ~40% faster small queries. Keep the default `"always"` if triggers or
  functions change session settings.

**Lost connections**

- When the server closes connections (restart, failover, idle timeout), mizzle replaces the
  whole pool. A plain read is retried once on a fresh connection, so the app sees no error.
  Writes and raw SQL are never retried; they raise `ConnectionError`.
- asyncpg's low-level connection errors (`InterfaceError`, `InternalClientError`) now raise
  `ConnectionError` too.

**`mizzle pull`**

- Writes relation fields: `one()` for each foreign key (`userId` -> `user`) and the reverse
  `many()` (`comments`), or `one()` when the key is unique. Two keys to the same table, and
  keys to the table itself, get clear names (`notificationsBySender`) and `relation_name`.
  Names follow the table's camelCase or snake_case style.
- Enum class names keep their capitals (`NotificationStatus`), and literal enum defaults
  become members (`.default(NotificationStatus.UNREAD)`).
- `config()` is typed `list[Constraint]` (`Constraint` is now exported), not `list[Any]`.
- Columns of unknown types no longer generate a file that fails to import.
- Writes grants, function overloads and options, SQL-standard bodies, trigger columns,
  transition tables and view triggers, enums in other schemas, identity options and
  operator classes per key.
- Keeps fractional-second precision: `timestamp(3)` (what Prisma creates) becomes
  `timestamp(precision=3)`. Before, the next `generate` wanted to change those columns.
  `timestamp()` and `time()` take a new `precision=` argument.

**Fixes**

- `mizzle check` no longer warns that a `--custom` migration was "edited after generate":
  those are written by hand on purpose.

- A delete blocked by an `on_delete="restrict"` foreign key raised a plain `DatabaseError`;
  it is now a `ForeignKeyViolation`. `DatabaseError.sqlstate` gives the server's code (for
  example `"42501"` when row-level security or a grant denies access).
- `Expr` and `Condition` are exported, for typing your own helpers.

- `copy_from` wrote floats rounded to 15 digits; it now writes them exactly. `$1` inside
  quoted text or comments of a raw query is no longer replaced, and `timeout` covers the
  whole export.
- `timestamptz` `infinity` and `-infinity` come back with a time zone, like other values.
- Vectors accept any object with `tolist()` (numpy arrays).
- `SET EXPRESSION` on PostgreSQL before 17, and VIRTUAL columns before 18, raise an error
  that names the needed version.
- `insert_many()` and `copy_into()` with a value for a `GENERATED ALWAYS` identity column
  say how to set it.

- `real` columns in nested relational rows came back slightly changed (75005392.0 as
  75005390.0).
- `interval` values in nested relational rows could be off by a microsecond, and intervals
  with months or years did not match a plain select.
- A subquery inside a relational query's `where` used the outer table's columns, so it could
  return wrong rows.
- Floats in nested relational rows depended on the server's `extra_float_digits`, and
  `date.min`/`date.max` (`-infinity`/`infinity`) failed to decode there.
- Returning a connection to the pool after a server restart could raise even though the
  statement had finished; it is now logged instead.

**Migrations**

- `on_delete="no action"`, `.unique()` on a primary key column, and columns of a composite
  primary key no longer produce the same migration again and again.
- Long generated constraint names keep their `_key`/`_fkey`/`_pkey` suffix, so two of them
  can no longer clash. Existing names longer than 63 bytes get a one-time `RENAME CONSTRAINT`.
- List defaults on array columns render valid SQL.
- Type changes work when the old default cannot be cast (the default is dropped and set
  again), when a dropped table's foreign keys pointed at the changed column, and when a key
  that a foreign key depends on is replaced.
- Adding two or more enum values before existing ones works.
- Moving a table to another schema is `ALTER TABLE ... SET SCHEMA` (its data stays), when
  the name and columns match: `--rename app.users=archive.users`, or answer the prompt.
  `--no-renames` drops and creates it.
- Making a column generated, switching it between STORED and VIRTUAL, or making a VIRTUAL
  column a plain one drops the column and adds it again (`--allow-data-loss`). Its indexes
  and constraints, and other tables' foreign keys to it, are created again (also a foreign
  key renamed in the same migration).
- A new generated expression uses `SET EXPRESSION` on PostgreSQL 17+. Older servers drop the
  column and add it again in the same statement, and keep its indexes, constraints and
  foreign keys.
- Widening a type no longer asks for `--allow-data-loss`: `varchar(40)` to `varchar(64)`,
  `varchar` or `text`, `numeric(10,2)` to `numeric(12,2)`, `smallint` to `integer` to
  `bigint`, `real` to `double precision`. Narrowing still asks.
- A table replaced by a view of the same name is dropped before the view is created.
- A table dropped while another one takes over its index names (a rename with
  `--no-renames`) is dropped first.
- Defaults that are SQL keywords (`current_user`, `current_timestamp(3)`, `localtime`...)
  no longer make `push` change them on every run.
- Naming an index's default operator class (`text_ops`) no longer produces a migration
  every time.
- Two long generated names with the same first 63 bytes no longer get the same name.
- Changing the type of a renamed column that a trigger uses drops and creates the trigger
  around the change.
- Date and time literal defaults no longer produce a migration every time: `datetime` with a
  time zone (PostgreSQL prints it in the session time zone) and any value with fractional
  seconds (`.500000` is printed as `.5`).

**Tested in CI**

- A real streaming read replica, and PgBouncer in transaction and session mode.
- `examples/shop`: a FastAPI marketplace that uses every 0.2 feature, run on the primary,
  the replica, PgBouncer and pgvector, and through a primary restart under load.
- Random values for every column type through select, returning, update and nested rows.
- Random filters, orderings, limits and aggregates, checked against a Python model of SQL.
- Cancellation, timeouts, overload, killed connections, deadlocks, serialization conflicts
  and racing upserts, with a check that no connection leaks.

## 0.1.1

- PyPI page: the README now shows the logo and its links work (they used repo-relative paths).
- A simpler README; development and release notes moved to `CONTRIBUTING.md`.

## 0.1.0

First release.

**ORM**

- Tables as Python classes (`@final class Users(Table)`), with typed rows for pyright and
  mypy and no code generation: `user.email` is a `str`, `user.bio` is `str | None`.
- SQL-like queries: `select`, `insert`, `update`, `delete`, joins (typed `left_join`), CTEs,
  subqueries, upserts, `returning()`, `for_update()` and prepared queries with
  `placeholder()`.
- Relational queries: `db.query(Users).find_many(with_={"posts": True})` loads nested rows in
  one SQL statement, with `columns=`, `where`, `order_by` and `limit` at every level.
- Raw SQL with `sql(...)`, including t-strings on Python 3.14; values are always bind
  parameters.
- Transactions with savepoints, isolation levels and safe concurrent use.
- Safe by default: `update`/`delete` need `.where()` or `.all_rows()`, and error messages and
  tracebacks never include row values.
- PostgreSQL types: enums, arrays, `jsonb`, `uuid`, `inet`, `numeric`, intervals and more.
- `mizzle.pydantic`: Pydantic models from tables, with `include=` allowlists for safe
  request bodies.

**CLI**

- `init`, `generate`, `migrate`, `push`, `pull`, `check`, `drop`, `typegen` and `studio`.
- Migrations are diffed from your schema, ask about renames, guard against data loss, and
  run locked and transactional, so many app servers can start at once.
- Config in `mizzle.toml` or `[tool.mizzle]`; the database URL comes from the environment
  or a `.env` file.

**Studio**

- Browse, filter and edit data in the browser; run SQL; inspect table structure.
- Runs on localhost with a one-time token; `--read-only` mode.
- Its UI downloads on first run (about 250 KB) into your virtual environment, verified by
  SHA-256.

Supports Python 3.12–3.14 and PostgreSQL 14–18.
