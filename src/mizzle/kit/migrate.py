"""Apply pending migrations safely: locked, transactional, tamper-checked."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from itertools import pairwise
from typing import cast

from mizzle.core.errors import ForeignKeyViolation, MigrationError, MigrationTampered
from mizzle.core.steps import Statement
from mizzle.dialects.base import Connection, Dialect, Driver
from mizzle.kit.journal import BASELINE, Migration, MigrationsDir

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
        except Exception:
            log.warning("could not release the migration lock", exc_info=True)


async def apply_statements(
    conn: Connection,
    statements: list[Statement],
    after: tuple[str, list[object]] | None = None,
    *,
    custom: bool = False,
) -> None:
    """Run statements; ``after`` (e.g. the history record) runs only once all succeeded.

    Fully transactional lists run in one transaction (all or nothing). Otherwise consecutive
    transactional statements are grouped and the others run alone. ``after`` commits with
    the last group, or in its own transaction when a no-transaction statement ends the list,
    so a failed record never leaves the last group committed (H33).
    """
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
    batch: list[Statement] = []

    async def flush(record: tuple[str, list[object]] | None = None) -> None:
        if batch or record is not None:
            async with conn.transaction():
                for s in batch:
                    await conn.execute(s.sql, [])
                if record is not None:
                    await conn.execute(*record)
            batch.clear()

    for s in statements:
        if s.transactional:
            batch.append(s)
        else:
            await flush()
            await conn.execute(s.sql, [])
    await flush(after)
    # A migration's session-level search_path (pg_dump's set_config('search_path', '',
    # false)) must not reach the next one's unqualified names.
    await conn.execute("RESET search_path", [])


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


async def baseline_present(conn: Connection, dialect: Dialect, migration: Migration) -> bool:
    """Whether ``migration`` is a pulled baseline whose objects the database already has, so
    migrate only records it (K7). One whose objects are all missing runs; one with only some
    of them is refused, naming what is missing (K4-1)."""
    if not migration.sql().startswith(BASELINE):
        return False
    snapshot = migration.snapshot(dialect.name)
    live = await dialect.introspect(conn, [dialect.default_schema, *snapshot["schemas"]])
    want = cast(Mapping[str, Mapping[str, object]], snapshot)
    have = cast(Mapping[str, Mapping[str, object]], live)
    found = False
    missing: list[str] = []
    for kind in _BASELINE_KINDS:
        for name in want.get(kind, {}):
            if name in have.get(kind, {}):
                if dialect.name == "sqlite":
                    from mizzle.dialects.sqlite.migrations import trimmed

                    # An older version pulled the text untrimmed.
                    if trimmed(live["tables"][name]) != trimmed(snapshot["tables"][name]):
                        raise MigrationError(f"{name} differs from the pulled SQLite baseline")
                found = True
            else:
                missing.append(f"{kind[:-1]} {name}")
    if not missing:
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
    if dialect.name == "sqlite" and schema == "public":
        schema = "main"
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
        done: list[str] = []
        previous = {b.name: a for a, b in pairwise(migrations)}
        for migration in pending:
            if on_apply is not None:
                on_apply(migration)
            record = dialect.record_migration(schema, migration.name, migration.hash())
            statements = migration.statements(dialect.name)
            if await baseline_present(conn, dialect, migration):
                statements = []  # pulled from this database: only recorded (K7)
            elif dialect.name == "sqlite" and not migration.custom and migration.name in previous:
                from mizzle.dialects.sqlite.migrations import check_table_drops

                await check_table_drops(
                    conn, statements, previous[migration.name].snapshot(dialect.name)
                )
            await apply_statements(conn, statements, record, custom=migration.custom)
            done.append(migration.name)
        return done
