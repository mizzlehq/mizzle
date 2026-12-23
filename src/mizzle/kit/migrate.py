"""Apply pending migrations safely: locked, transactional, tamper-checked."""

from __future__ import annotations

import copy
import logging
from collections.abc import AsyncGenerator, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, nullcontext
from itertools import pairwise, takewhile
from typing import cast

from mizzle.core.errors import ForeignKeyViolation, MigrationError, MigrationTampered
from mizzle.core.snapshot import Snapshot, empty_snapshot
from mizzle.core.steps import Statement, Step
from mizzle.dialects.base import Connection, Dialect, Driver
from mizzle.dialects.postgres.ddl import EQ
from mizzle.kit.diff import diff
from mizzle.kit.journal import BASELINE, Migration, MigrationsDir
from mizzle.kit.sqltext import expression_tokens, split_statements

log = logging.getLogger("mizzle")


@asynccontextmanager
async def migration_lock(
    conn: Connection, dialect: Dialect, timeout: float
) -> AsyncGenerator[None]:
    await dialect.acquire_migration_lock(conn, timeout)
    try:
        if dialect.name == "sqlite":
            from mizzle.dialects.sqlite.driver import SQLiteConnection
            from mizzle.dialects.sqlite.migrations import check_foreign_keys, foreign_key_problems

            assert isinstance(conn, SQLiteConnection)
            changes = "SELECT total_changes(), schema_version FROM pragma_schema_version"
            start = await conn.fetch(changes, [])
            before = await foreign_key_problems(conn)
            # DROP TABLE during a rebuild must never cascade into child tables.
            async with conn.foreign_keys(False):
                yield
            if await conn.fetch(changes, []) != start:
                await check_foreign_keys(conn, before)
            await conn.execute("COMMIT", [])
        else:
            yield
    finally:
        try:
            await dialect.release_migration_lock(conn)
        except Exception as exc:  # no traceback: the migration's own error comes after it
            log.warning("mizzle: could not release the migration lock: %s", exc)


async def apply_statements(
    conn: Connection,
    statements: list[Statement],
    after: tuple[str, list[object]] | None = None,
    *,
    custom: bool = False,
    keep_session: bool = False,
) -> None:
    """Run statements; ``after`` (e.g. the history record) runs only once all succeeded.

    Fully transactional lists run in one transaction (all or nothing). Otherwise consecutive
    transactional statements are grouped and the others run alone. ``after`` commits with
    the last group, or in its own transaction when a no-transaction statement ends the list,
    so a failed record never leaves the last group committed (H33).

    On PostgreSQL the session's settings and role end up as they were before the statements
    (not with ``keep_session``), and an index one of them names must be valid, or ``after``
    does not run.
    """
    from mizzle.dialects.mysql.driver import MySQLConnection
    from mizzle.dialects.sqlite.driver import SQLiteConnection

    if isinstance(conn, SQLiteConnection):
        from mizzle.dialects.sqlite.migrations import apply_sqlite

        if custom:
            async with conn.foreign_keys(True):
                try:
                    await apply_sqlite(conn, statements, after)
                except ForeignKeyViolation as exc:
                    raise MigrationError("SQLite foreign key violation in custom SQL") from exc
        else:
            await apply_sqlite(conn, statements, after)
        return
    if isinstance(conn, MySQLConnection):  # no transaction: MySQL commits at each CREATE
        from mizzle.dialects.mysql.migrations import changes_rows_only

        assert after is None  # mysql.migrations.apply() keeps the history
        async with conn.transaction() if changes_rows_only(statements) else nullcontext():
            for s in statements:
                await conn.execute(s.sql, [])
        return
    batch: list[Statement] = []
    settings = [] if keep_session else await session_settings(conn)

    async def finish() -> None:
        if after is not None:  # with the search_path the statements had
            await _refuse_invalid_indexes(conn, statements)
        if not keep_session:
            await restore_session(conn, settings)

    async def flush() -> None:
        if batch:
            async with conn.transaction():
                for s in batch:
                    await conn.execute(s.sql, [])
            batch.clear()

    for s in statements:
        if s.transactional:
            batch.append(s)
        else:
            await flush()
            await conn.execute(s.sql, [])
    if not batch:  # before BEGIN: default_transaction_read_only would refuse the record
        await finish()
    async with conn.transaction():
        for s in batch:
            await conn.execute(s.sql, [])
        if batch:
            await finish()
        if after is not None:
            await conn.execute(*after)


# What a connection's session has set for itself (Database's on_connect...): RESET undoes it
# too. Settings from the URL and server_settings are what RESET goes back to. The user and
# its role are last: they may not be allowed to set the others (and a new user has no role).
_SESSION = f"""
SELECT name, setting FROM (
  SELECT 0 AS part, name, setting FROM pg_catalog.pg_settings WHERE source {EQ} 'session'
  UNION ALL
  SELECT 1, 'session_authorization', session_user::pg_catalog.text
  UNION ALL
  SELECT 2, 'role', pg_catalog.current_setting('role')
) s ORDER BY part
"""


async def session_settings(conn: Connection) -> list[tuple[object, ...]]:
    """What ``restore_session`` needs to put the session back as it is now."""
    return [tuple(row) for row in await conn.fetch(_SESSION, [])]


async def restore_session(conn: Connection, settings: list[tuple[object, ...]]) -> None:
    """Undo what SQL changed in the session: SET ROLE, session_replication_role, pg_dump's
    set_config('search_path', '', false)... The advisory lock is none of them.

    PostgreSQL does not list custom settings (``app.actor``), so on_connect sets them again,
    as after any other reset."""
    from mizzle.dialects.postgres.driver import PostgresConnection

    await conn.execute("RESET SESSION AUTHORIZATION; RESET ROLE; RESET ALL", [])
    if isinstance(conn, PostgresConnection):
        if conn.has_on_connect():  # its DISCARD TEMP refuses tables with checks to come
            await check_constraints_now(conn)
        await conn.run_on_connect()
        now = await session_settings(conn)
        if now == settings:
            return
        # Not those the hook has set again: only the role it was in then may be able to.
        settings = [row for row in settings[:-2] if row not in now] + settings[-2:]
        await conn.execute("RESET SESSION AUTHORIZATION; RESET ROLE", [])
    for row in settings:
        await conn.execute("SELECT pg_catalog.set_config($1, $2, false)", list(row))


async def check_constraints_now(conn: Connection) -> None:
    """Check what deferred constraints still wait to check, as COMMIT does: until then
    PostgreSQL refuses ALTER TABLE ("pending trigger events"). Then each constraint has its
    own mode again. By name: SET CONSTRAINTS ALL also changes those made later."""
    names = [(str(name), bool(deferred)) for name, deferred in await conn.fetch(_DEFERRABLE, [])]
    if names:
        await conn.execute(f"SET CONSTRAINTS {', '.join(n for n, _ in names)} IMMEDIATE", [])
    if deferred := [name for name, deferred in names if deferred]:
        await conn.execute(f"SET CONSTRAINTS {', '.join(deferred)} DEFERRED", [])


# Two tables of one schema can have constraints of one name, and SET CONSTRAINTS means both:
# deferred again only when both start so (it refuses one that is not deferrable).
_DEFERRABLE = f"""
SELECT pg_catalog.concat(pg_catalog.quote_ident(n.nspname::pg_catalog.text), '.',
                         pg_catalog.quote_ident(c.conname::pg_catalog.text)),
       pg_catalog.bool_and(c.condeferred)
FROM pg_catalog.pg_constraint c JOIN pg_catalog.pg_namespace n ON n.oid {EQ} c.connamespace
WHERE pg_catalog.has_schema_privilege(n.oid, 'USAGE')
  AND NOT pg_catalog.pg_is_other_temp_schema(n.oid)
GROUP BY n.nspname, c.conname HAVING pg_catalog.bool_or(c.condeferrable) ORDER BY 1
"""

_INVALID_INDEXES = f"""
SELECT n.nspname, ic.relname, c.relname, pg_catalog.pg_table_is_visible(c.oid)
FROM pg_catalog.pg_index i
JOIN pg_catalog.pg_class ic ON ic.oid {EQ} i.indexrelid
JOIN pg_catalog.pg_class c ON c.oid {EQ} i.indrelid
JOIN pg_catalog.pg_namespace n ON n.oid {EQ} c.relnamespace
WHERE NOT i.indisvalid AND ic.relkind {EQ} 'i' ORDER BY 1, 2, 3
"""


def _names_index(tokens: list[str], i: int) -> bool | None:
    """Whether token ``i`` is where ``ATTACH PARTITION`` names an index (True), or ``CREATE
    INDEX`` or ``USING INDEX`` does (False); else None."""
    i -= 2 if tokens[i - 1] == "." else 0
    while tokens[i - 1] in ("concurrently", "if", "not", "exists"):
        i -= 1
    if tokens[i - 1] == "index":
        return False
    return True if tokens[i - 2 : i] == ["attach", "partition"] else None


async def _refuse_invalid_indexes(conn: Connection, statements: list[Statement]) -> None:
    """``CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS`` does nothing when an earlier try
    failed and left the index INVALID: recording it left the table without its uniqueness."""
    if not (invalid := await conn.fetch(_INVALID_INDEXES, [])):
        return

    def name(token: str) -> str:
        text = token[1:-1].replace('""', '"') if token.startswith('"') else token
        return text.encode()[:63].decode(errors="ignore")  # as PostgreSQL cuts a long name

    sets_path = any("search_path" in s.sql.lower() for s in statements)
    parts = [
        ["", "", *expression_tokens(part), ""]
        for s in statements
        for part in split_statements(s.sql)
    ]
    # Each index a CREATE or ALTER statement names, by its place in the statement: any other
    # word (a column of the index's name) is not one.
    named = [
        (list(map(name, tokens)), i, attached)
        for tokens in parts
        if tokens[2] in ("create", "alter")
        for i in range(2, len(tokens) - 1)
        if (attached := _names_index(tokens, i)) is not None
    ]

    def names(schema: str, index: str, table: str, visible: bool) -> bool:
        """Whether a statement names the index and its table (ATTACH PARTITION only the
        index): with the schema, or without one when the search path finds the table (a table
        in another schema can have the same names)."""
        visible = visible or sets_path  # it may have found the table when the statement ran
        return any(
            tokens[at] == index
            and any(
                token == (index if attached else table)
                and (tokens[i - 2] == schema if tokens[i - 1] == "." else visible)
                for i, token in enumerate(tokens)
            )
            for tokens, at, attached in named
        )

    bad = [
        f"{schema}.{index} on {schema}.{table}"
        for schema, index, table, visible in invalid
        if names(str(schema), str(index), str(table), bool(visible))
    ]
    if bad:
        raise MigrationError(
            f"index {', '.join(bad)} is INVALID (CREATE INDEX CONCURRENTLY failed, or another "
            "session is still building it), so the migration is not recorded as applied. Drop "
            "the index, fix what made it fail (duplicate rows?) and run migrate again"
        )


def resolve_target(migrations: list[Migration], target: str) -> int:
    """The index of the migration named by ``target``: an exact folder name or an exact
    number. A loose prefix or a wrong name is refused, so a typo cannot pick a neighbour."""
    for migration in migrations:
        if migration.name == target:
            return migration.index
    if target.isdecimal():
        try:
            index = int(target)
        except ValueError:  # beyond Python's decimal conversion limit
            pass
        else:
            for migration in migrations:
                if migration.index == index:
                    return migration.index
    raise MigrationError(f"no migration matches --to {target!r}")


def superseded_names(migrations: list[Migration]) -> set[str]:
    """Every name a squashed migration replaces, so it is not reported as missing on disk."""
    return {old for migration in migrations for old in migration.supersedes}


def history_complete(names: Sequence[str], applied: Mapping[str, str]) -> bool:
    """Whether the database applied the whole history ``names`` (a squash's supersedes).

    An earlier squash in the list (a ``0001_`` name after the first) stands for every name
    before it, so a database that ran that squash, or the history it replaced, counts.
    Checking only the last name adopted a database with a gap (B57).
    """
    complete = True
    for position, name in enumerate(names):
        if position > 0 and name.startswith("0001_"):
            complete = complete or name in applied
        else:
            complete = complete and name in applied
    return complete


def squash_adopted(migration: Migration, applied: Mapping[str, str]) -> bool:
    """A squash is in effect when the database applied the whole history it replaced."""
    return bool(migration.supersedes) and history_complete(migration.supersedes, applied)


def refuse_partial_squash(migrations: list[Migration], applied: Mapping[str, str]) -> None:
    """Fail when the database applied only part of the history a squash replaced: it can
    neither adopt the squash nor run it (that would recreate what is already there)."""
    for migration in migrations:
        if migration.name in applied or squash_adopted(migration, applied):
            continue
        if done := [name for name in migration.supersedes if name in applied]:
            raise MigrationError(partial_squash_message(migration.name, migration.supersedes, done))


def partial_squash_message(name: str, supersedes: Sequence[str], done: Sequence[str]) -> str:
    missing = [n for n in supersedes if n not in done]
    return (
        f"the database applied only part of the history {name} replaced "
        f"({', '.join(done)}, but not {', '.join(missing)}), so it can neither adopt nor "
        "run it. Check out the commit before the squash and run `mizzle migrate` there "
        "first, or reset this database."
    )


def pending_migrations(
    migrations: list[Migration],
    applied: Mapping[str, str],
    target: str | None = None,
    *,
    dialect: str = "postgresql",
) -> list[Migration]:
    """The migrations ``migrate`` would run, after the same checks ``migrate`` makes: an
    applied migration was edited, applied migrations are missing on disk, or a pending
    migration is older than an applied one."""
    target_index = resolve_target(migrations, target) if target is not None else None
    known = {migration.name for migration in migrations} | superseded_names(migrations)
    if missing := [name for name in applied if name not in known]:
        raise MigrationError(f"applied migrations are missing on disk: {missing}")
    refuse_partial_squash(migrations, applied)
    last_applied = max((m.index for m in migrations if m.name in applied), default=0)
    pending: list[Migration] = []
    for migration in migrations:
        if migration.name in applied:
            if not migration.matches(applied[migration.name]):
                raise MigrationTampered(
                    f"{migration.name}/migration.sql changed after it was applied; "
                    "restore it and put the change in a new migration"
                )
            continue
        if squash_adopted(migration, applied):
            continue  # already in effect: the history it replaced is applied
        if migration.index < last_applied:
            raise MigrationError(
                f"{migration.name} is not applied but a later migration is; "
                "this usually comes from merging branches. Run `mizzle check`."
            )
        if target_index is not None and migration.index > target_index:
            continue
        if word := migration.transaction_control(dialect):
            # It would commit part of the migration and then record it as applied; reset
            # refuses such a history too (C28).
            raise MigrationError(
                f"{migration.name} contains {word}: each migration runs in one transaction, "
                "so leave transaction control out (use -- mizzle:no-transaction for a "
                "statement that cannot run in a transaction)"
            )
        pending.append(migration)
    return pending


# The kinds of object a pulled baseline creates in its schemas (K4-1).
_BASELINE_KINDS = ("tables", "views", "enums")


async def comparable(
    conn: Connection, dialect: Dialect, snapshot: Snapshot
) -> tuple[Snapshot, bool]:
    """``snapshot`` as the database prints it, and whether it could be: without temporary
    tables only the types are, and expressions cannot be compared (M6)."""
    if dialect.name == "postgresql":
        from mizzle.dialects.postgres.introspect import can_normalize, normalize_snapshot

        if not await can_normalize(conn):
            return await normalize_snapshot(conn, snapshot, temp=False), False
    return await dialect.normalize_snapshot(conn, snapshot), True


async def baseline_present(
    conn: Connection, dialect: Dialect, migration: Migration, records: Sequence[Migration] = ()
) -> bool:
    """Whether ``migration`` is a pulled baseline whose objects the database already has, so
    migrate only records it (K7). One whose objects are all missing runs; one with only some
    of them is refused, naming what is missing (K4-1). A squashed one also stands for the
    migrations after the baseline: the database must have exactly its schema (M8).

    ``records``: the ``pull --update`` ones right after it. The database can be past them."""
    if not migration.sql().startswith(BASELINE):
        return False
    snapshot = migration.snapshot(dialect.name)
    states = [snapshot, *(m.snapshot(dialect.name) for m in records)]
    schemas = dict.fromkeys([dialect.default_schema, *(n for s in states for n in s["schemas"])])
    live = await dialect.introspect(conn, list(schemas), list(snapshot.get("roles", {})))
    want = cast(Mapping[str, Mapping[str, object]], snapshot)
    wants = cast(list[Mapping[str, Mapping[str, object]]], states)
    have = cast(Mapping[str, Mapping[str, object]], live)
    found = dropped = False
    missing: list[str] = []
    for kind in _BASELINE_KINDS:
        for name in want.get(kind, {}):
            if name in have.get(kind, {}):
                if dialect.name == "sqlite":
                    from mizzle.dialects.sqlite.migrations import trimmed

                    # An older version pulled the text untrimmed.
                    table = trimmed(live["tables"][name])
                    if all(
                        name not in s["tables"] or table != trimmed(s["tables"][name])
                        for s in states
                    ):
                        raise MigrationError(f"{name} differs from the pulled SQLite baseline")
                found = True
            elif all(name in s.get(kind, {}) for s in wants):
                missing.append(f"{kind[:-1]} {name}")
            else:
                dropped = True
    if dropped and not found:  # all of it: then the database has what came after it
        found = any(
            name in have.get(kind, {})
            for kind in _BASELINE_KINDS
            for name in wants[-1].get(kind, {})
        )
    if not missing and (found or not dropped):
        if migration.supersedes and dialect.name != "sqlite":  # SQLite's are compared above
            shortest: list[Step] | None = None
            for state in states:
                part = copy.deepcopy(live)
                for kind in _BASELINE_KINDS:  # what else the database has is not the baseline's
                    group = cast(dict[str, object], part.get(kind, {}))
                    for name in [
                        n
                        for n in group
                        if n not in cast(Mapping[str, Mapping[str, object]], state).get(kind, {})
                    ]:
                        del group[name]
                printed, normalized = await comparable(conn, dialect, state)
                steps = diff(
                    part, printed, compare_expressions=not normalized, normalized=normalized
                )
                if shortest is None or len(steps) < len(shortest):
                    shortest = steps
            if shortest:
                differs = "\n".join(f"  - {s.describe()}" for s in shortest[:10])
                raise MigrationError(
                    f"{migration.name} replaced a pulled baseline and the migrations after it, "
                    f"but the database is not at that schema; it still needs:\n{differs}\nCheck "
                    "out the commit before the squash and run `mizzle migrate` there first, or "
                    "run it on an empty database"
                )
        return True
    if not found:
        return False
    shown = ", ".join(missing[:10]) + (
        f" and {len(missing) - 10} more" if len(missing) > 10 else ""
    )
    raise MigrationError(
        f"{migration.name} is a pulled baseline, but the database has only part of it "
        f"(missing {shown}); create the missing objects, or run it on an empty database"
    )


def _pulled_changes(
    before: object, after: object, live: object, path: str = ""
) -> Iterator[tuple[str, str]]:
    """Each part of the schema that differs between two snapshots, and whether the database
    has it as it was ("old"), as it became ("new") or neither ("other")."""
    if before == after:
        return
    if before is None or after is None:  # made or dropped: only whether it is there counts
        yield path, "new" if (live is None) == (after is None) else "old"
    elif isinstance(before, dict) and isinstance(after, dict) and isinstance(live, dict):
        a = cast(dict[str, object], before)
        b, c = cast(dict[str, object], after), cast(dict[str, object], live)
        for name in {**a, **b}:
            yield from _pulled_changes(
                a.get(name), b.get(name), c.get(name), f"{path} {name}".strip()
            )
    else:
        yield path, "new" if live == after else "old" if live == before else "other"


async def only_recorded(
    conn: Connection,
    dialect: Dialect,
    migrations: list[Migration],
    pending: list[Migration],
    migration: Migration,
    building: bool,
) -> bool:
    """Whether migrate records ``migration`` without running it: a pulled baseline, or a
    ``pull --update`` record, whose changes the database already has.

    ``building``: this run started from no history and has found nothing in place, so it
    makes the database, and runs the record too (M3). Any other database belongs to the app
    that owns the schema: its changes are never made here. One that has none of them yet is
    refused, or the schema would be left without them silently."""
    # Judged with the records right after it: a column one adds and the next drops is not
    # missing from a database that is past both.
    records = list(takewhile(Migration.pulled, pending[pending.index(migration) + 1 :]))
    if not migration.pulled():
        return await baseline_present(conn, dialect, migration, records)
    last = records[-1] if records else migration
    position = migrations.index(migration)
    before = (
        migrations[position - 1].snapshot(dialect.name)
        if position
        else empty_snapshot(dialect.name)
    )
    after = last.snapshot(dialect.name)
    schemas = dict.fromkeys([dialect.default_schema, *before["schemas"], *after["schemas"]])
    roles = {**before.get("roles", {}), **after.get("roles", {})}
    live = await dialect.introspect(conn, list(schemas), list(roles))
    before, _ = await comparable(conn, dialect, before)
    after, _ = await comparable(conn, dialect, after)
    changes = [
        (f"{kind[:-1]} {path}", state)
        for kind in (*_BASELINE_KINDS, "roles")
        for path, state in _pulled_changes(
            before.get(kind, {}), after.get(kind, {}), live.get(kind, {})
        )
    ]
    old = [path for path, state in changes if state == "old"]
    new = any(state == "new" for _, state in changes)
    if building and not (new or migration.commented_out()):
        return False
    if old and (building or len(old) == len(changes)):
        shown = ", ".join(old[:10]) + (f" and {len(old) - 10} more" if len(old) > 10 else "")
        raise MigrationError(
            f"{migration.name} records changes another app made, but the database does not "
            f"have them ({shown}). Apply them with the app that owns the schema, then run "
            "`mizzle migrate` again. If mizzle built this database, run the SQL in "
            f"{migration.name}/migration.sql by hand first, or use `mizzle reset`"
        )
    if old:
        log.warning(
            "mizzle: %s is only recorded, but the database does not have all of its changes: %s",
            migration.name,
            ", ".join(old[:10]),
        )
    return True


async def refuse_commented_out(
    conn: Connection, dialect: Dialect, pending: list[Migration], applied: Mapping[str, str]
) -> None:
    """Stop before the first migration when an empty database would get an older mizzle's
    ``pull --update`` record: it is commented out, so the schema would lack it (M3)."""
    record = next((m for m in pending if m.commented_out()), None)
    if applied or record is None:
        return
    snapshot = record.snapshot(dialect.name)
    live = await dialect.introspect(conn, [dialect.default_schema, *snapshot["schemas"]])
    want = cast(Mapping[str, Mapping[str, object]], snapshot)
    have = cast(Mapping[str, Mapping[str, object]], live)
    if not any(k in have.get(kind, {}) for kind in _BASELINE_KINDS for k in want.get(kind, {})):
        raise MigrationError(commented_out_message([record]))


def commented_out_message(records: list[Migration]) -> str:
    return (
        f"{', '.join(m.name for m in records)}: every statement is commented out (an older "
        "mizzle's `pull --update` record), so the history cannot build the schema. Run "
        "`mizzle squash` to replace it with one migration that does. Nothing was changed"
    )


async def run_migrations(
    driver: Driver,
    dialect: Dialect,
    directory: MigrationsDir,
    *,
    schema: str = "public",
    lock_timeout: float = 60.0,
    target: str | None = None,
    on_apply: Callable[[Migration], None] | None = None,
) -> list[str]:
    """Apply every pending migration in order, or only those up to ``target``. Returns the
    names that were applied."""
    migrations = directory.migrations()
    if schema == "public":
        schema = dialect.default_schema
    async with driver.acquire() as conn, migration_lock(conn, dialect, lock_timeout):
        await dialect.ensure_migrations_table(conn, schema)
        applied = await dialect.applied_migrations(conn, schema)
        # Validate the entire plan before replacing any applied history.
        pending = pending_migrations(migrations, applied, target, dialect=dialect.name)
        # A squashed migration whose replaced names are all applied is already in
        # effect: replace those names with the squashed one in the history.
        for migration in migrations:
            if migration.name not in applied and squash_adopted(migration, applied):
                # Read the file first (it may be missing), then swap the rows in one
                # transaction: a failure in between erased the history (B05).
                digest = migration.hash()
                record = dialect.record_migration(schema, migration.name, digest)
                async with conn.transaction():
                    for old in migration.supersedes:
                        await conn.execute(*dialect.forget_migration(schema, old))
                    await conn.execute(*record)
        await refuse_commented_out(conn, dialect, pending, applied)
        building = not applied
        stopped = None
        if dialect.name == "mysql":
            from mizzle.dialects.mysql.migrations import partial

            stopped = await partial(conn, schema)
            if stopped is not None and (not pending or pending[0].name != stopped.name):
                raise MigrationError(
                    f"{stopped.name} stopped after {stopped.done} statement(s), but it is not "
                    "the next migration to run: put its folder back"
                )
        done: list[str] = []
        previous = {b.name: a for a, b in pairwise(migrations)}
        for migration in pending:
            if on_apply is not None:
                on_apply(migration)
            record = dialect.record_migration(schema, migration.name, migration.hash())
            statements = migration.statements(dialect.name)
            begun = stopped is not None and stopped.name == migration.name
            if not begun and await only_recorded(
                conn, dialect, migrations, pending, migration, building
            ):
                statements = []  # pulled from this database: only recorded (K7)
                building = False
            elif dialect.name == "sqlite" and not migration.custom and migration.name in previous:
                from mizzle.dialects.sqlite.migrations import check_table_drops

                await check_table_drops(
                    conn, statements, previous[migration.name].snapshot(dialect.name)
                )
            if dialect.name == "mysql":
                from mizzle.dialects.mysql.migrations import apply

                await apply(conn, schema, migration.name, migration.hash(), statements)
            else:
                await apply_statements(conn, statements, record, custom=migration.custom)
            done.append(migration.name)
        return done
