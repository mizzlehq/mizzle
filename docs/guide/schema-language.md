# Schema language

A `.mizzle` file is a short way to write a schema. `mizzle schema` turns it into a normal
Python schema module, so your queries stay typed. You can still write the schema in
Python. The examples below use PostgreSQL. For [SQLite](sqlite.md) or
[MySQL](mysql.md#schema-files), set `dialect = "sqlite"` or `"mysql"` in your project config, or
pass `--dialect` to `mizzle schema` and `mizzle format`.

```mizzle
enum role { admin, member }

table users {
  id         serial       @id
  email      varchar(255) @unique
  name       text?                          // ? = may be NULL
  role       role         @default(member)
  created_at timestamptz  @default(now())
}

table posts {
  id        serial @id
  author_id integer -> users.id @on_delete(cascade)
  title     text
  tags      text[]?
  @@index(author_id)
}
```

`mizzle init` can start a project with a `.mizzle` file.

```bash
mizzle schema app.mizzle                # writes app.py next to it
mizzle schema app.mizzle --out db/schema.py
mizzle pull --out app.mizzle            # write one from an existing database
```

Point `schema` in your config at the Python module, as usual. Run `mizzle schema` again
after each change to the `.mizzle` file, then `mizzle generate`.

A column in the database has the name you write in the file, also with
`casing = "snake_case"` in your config: `createdAt text` becomes
`createdAt = text(name='createdAt')`. Write `created_at` for a column of that name.

`//` starts a comment that runs to the end of the line. Text inside `( )` is SQL (or a
list such as `@@id(a, b)`, which may span lines): there `--` starts a SQL comment, which
is left out of the SQL, and `//` is not a comment. A `--` inside a string (`'...'`,
`E'...'`, `$$...$$`) or a `/* */` comment is not a comment; `/* */` comments stay in the
SQL.

In `"text"` (a comment, a name, a text default) a backslash starts an escape: `\"`, `\\`,
`\n` (a new line), `\t` (a tab) and `\r`. Any other escape is an error.

## Columns

One column per line: a name, a type, then attributes.

- **NOT NULL by default.** Add `?` after the type to allow NULL: `text?`.
- **Types** are the `mizzle.pg` names: `integer`, `bigint`, `text`, `varchar(255)`,
  `numeric(10, 2)`, `boolean`, `uuid`, `jsonb`, `timestamp`, `timestamptz(3)`, `date`,
  `vector(1536)`... Short names work too: `int`, `int8`, `bool`, `double`.
- **Arrays:** `text[]`.
- **Other types** (`citext`, a domain): written as given. A type with spaces or quotes
  goes in backticks: `` `interval day to second` ``.
- **Names** that are not plain words (ASCII letters, digits and `_`) go in backticks:
  `` `Odd Name` ``, `` `prix_é` ``. SQL inside `( )` may use any letters: `@@check(prix_é > 0)`.

| Attribute | Meaning |
|---|---|
| `@id` | primary key; `@id(deferrable, initially_deferred)` |
| `@unique` | unique; `@unique(nulls_not_distinct, deferrable, initially_deferred)` |
| `@default(...)` | SQL: `@default(now())`, `@default(0)`; text: `@default("hi")`; an enum value: `@default(admin)` |
| `@identity` | `GENERATED ALWAYS AS IDENTITY`; `@identity(by_default, start: 100, increment: 5, min_value: 1, max_value: 9999, cache: 10, cycle)` |
| `@generated(a * 2)` | a stored generated column; add `@virtual` for a virtual one (PostgreSQL 18+) |
| `@collate("C")` | the column's collation |
| `@comment("...")` | a comment on the column |

`@default(null)` is SQL `NULL`, unless the column's enum has a label with exactly that
spelling: then it is the label, and `@default((null))` is SQL `NULL`.

On SQLite, `@default(now())` becomes `CURRENT_TIMESTAMP` (`CURRENT_DATE` for a `date`
column). `now()` inside a longer expression and `::` casts are errors there: SQLite has
neither.

Identity columns default to `always`. Choose one generation mode, specify each
option once and use a nonzero increment. Numeric options accept leading zeros.

## References and relations

`-> table.column` makes a foreign key, and the Python module gets the relations for it.

```mizzle
author_id integer -> users.id @on_delete(cascade)
owner_id  uuid    -> auth.users.id                // a table in another schema
```

Backticks keep a dot inside a name. For example, `` -> `shop.users`.id ``
targets a table named `shop.users` in the default schema. Writing
`-> shop.users.id` targets the `users` table in the `shop` schema.

Reference options: `@on_delete(...)` and `@on_update(...)` with `cascade`, `restrict`,
`no_action`, `set_null` or `set_default`, and `@deferrable`, `@initially_deferred`,
`@not_valid`.

- **One to many:** a plain reference. `posts.author_id -> users.id` gives `Posts.author`
  and `Users.posts`.
- **One to one:** add `@unique` to the reference column. `Users.profile` is then one row.
- **Many to many:** a table with two references and `@@id` on both columns.

## Table rules

Lines that start with `@@` apply to the whole table.

| Rule | Example |
|---|---|
| `@@id` | `@@id(post_id, tag_id)` |
| `@@unique` | `@@unique(store_id, sku) @nulls_not_distinct` |
| `@@foreign_key` | `@@foreign_key(a, b) -> other(x, y) @on_delete(cascade)` |
| `@@check` | `@@check(price >= 0)`, named `<table>_check` unless `@name("...")` |
| `@@index` | `@@index(a, b)`, `@@index(lower(email)) @unique @name("users_email_lower")` |
| `@@rls` | row-level security on; `@@rls(force)`, `@@rls(disabled)` |
| `@@policy` | `@@policy(own_rows) @for(select) @to(app_user) @using(owner = current_user)` |

`@@id`, `@@unique`, `@@foreign_key`, `@@check` and `@@index` take `@name("...")`; a policy
takes its name in the parentheses, and `@@rls` has none and is given once. `@@id`,
`@@unique` and `@@foreign_key` also take `@deferrable` and `@initially_deferred`.

Index options: `@unique`, `@using(gin)`, `@ops(text_pattern_ops)` (one for every key, or one
per key: `@ops(default, text_pattern_ops)`; one outside the search path takes its schema:
`@ops(ext.gin_trgm_ops)`), `@with(fillfactor: 90)`, `@where(active)` and
`@nulls_not_distinct`. Index keys can be columns, `a DESC`, or any SQL expression; an
index on expressions needs `@name`.

Policy options: `@for(all | select | insert | update | delete)`, `@to(role, ...)`,
`@using(...)`, `@with_check(...)` and `@restrictive`.

## Tables, views, enums and roles

```mizzle
table shop.orders @comment("orders") @unlogged @storage(fillfactor: 70) { ... }

view active_users @security_invoker {
  id   integer
  name text
} as (
  SELECT id, name FROM users WHERE active
)

view sales @materialized {
  store_id integer
  total    numeric
  @@index(store_id) @unique
} as (SELECT store_id, sum(total) AS total FROM orders GROUP BY store_id)

enum shop.status { open, "on hold", closed }

role app_user @login
```

Only a materialized view takes `@@index`. View options: `@materialized`,
`@security_invoker`, `@security_barrier` and `@check_option(local | cascaded)`. Role
options: `@login`, `@create_db`, `@create_role` and `@no_inherit`.

Views need a query in `as (...)`. View columns are NOT NULL unless marked `?`, as in a
table; this only types your queries, the database does not check it. Declare foreign keys
on the underlying tables.
Enum labels must be unique. An empty enum such as `enum status {}` can receive
labels in a later migration.

Use `shop.status` for the enum `status` in the `shop` schema. To refer to
an enum whose name contains a literal dot, quote the whole name in both
the declaration and the column type, as in `` state `shop.status` ``.

When an enum shares a built-in type's name, the plain name refers to the enum.
For example, with `enum integer { one, two }`, use `value integer` for the enum
and `` count `integer` `` for a PostgreSQL integer.

## From a database

`mizzle pull --out app.mizzle` writes a `.mizzle` file. If a default, index or policy
holds SQL that would not read back exactly, pull stops and names it, and writes nothing:
SQL in a `.mizzle` file goes into your migrations as it is.

## Formatting and editors

`mizzle format app.mizzle` gives every file the same layout: two-space indents, the
columns of a table lined up, at most one blank line in a row, `\n` line endings. Text
inside `( )` stays as you wrote it. `mizzle format --check` changes nothing and exits
with 1 if a file would change, for CI.

Editor extensions add colors, errors as you type, formatting, completion (types,
`@` attributes, `@@` rules, tables and columns) and go to definition (Ctrl+click a
table, column or enum name):

- VS Code: [mizzle-vscode](https://github.com/mizzlehq/mizzle-vscode)
- Zed: [mizzle-zed](https://github.com/mizzlehq/mizzle-zed)
- Other editors: the [tree-sitter grammar](https://github.com/mizzlehq/tree-sitter-mizzle)
  for colors, and `mizzle lsp` (a language server over stdin and stdout) for errors,
  formatting, completion and go to definition.
