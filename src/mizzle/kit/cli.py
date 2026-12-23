"""The ``mizzle`` command line: generate, migrate, push, pull, check, drop, status,
typegen, studio."""

from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import importlib
import json
import os
import re
import sys
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import nullcontext
from pathlib import Path
from typing import Protocol, cast
from urllib.parse import parse_qs, unquote, urlparse

from mizzle.core.errors import DatabaseError, DataLossBlocked, MigrationError, MizzleError
from mizzle.core.snapshot import Snapshot, empty_snapshot
from mizzle.core.steps import CreateTable, Step
from mizzle.dialects.base import Connection, Dialect, Driver
from mizzle.kit import prompts
from mizzle.kit.codegen import render_schema_module, render_types_module
from mizzle.kit.config import Config, load_config
from mizzle.kit.diff import RenameKind, RenameResolver, StrictRenames, diff, no_renames
from mizzle.kit.init import check_new, init_project, module_name
from mizzle.kit.journal import (
    BASELINE,
    CUSTOM_HEADER,
    PULLED,
    JournalEntry,
    Migration,
    MigrationsDir,
    comment,
    decode_sql,
    format_sql,
    parse_sql,
    slugify,
)
from mizzle.kit.migrate import (
    apply_statements,
    check_constraints_now,
    commented_out_message,
    comparable,
    history_complete,
    migration_lock,
    only_recorded,
    partial_squash_message,
    pending_migrations,
    refuse_commented_out,
    refuse_partial_squash,
    resolve_target,
    restore_session,
    run_migrations,
    session_settings,
    squash_adopted,
    superseded_names,
)
from mizzle.kit.snapshot import build_snapshot


class Args(Protocol):
    """Parsed arguments; each subcommand sets only its own options (see ``_parser``)."""

    dialect: str | None
    command: str
    config: Path | None
    func: Callable[[Config, Args], int]
    name: str | None
    custom: bool
    record_schema: bool
    rename: list[str] | None
    no_renames: bool
    allow_data_loss: bool
    lock_timeout: float
    force: bool
    database: str | None
    update: bool
    dry_run: bool
    sql: bool
    json: bool
    check: bool
    fix: bool
    template: str | None
    to: str | None
    out: str | None
    file: str  # schema
    files: list[str]  # format
    port: int
    host: str
    read_only: bool
    no_open: bool
    auth: str | None
    token: str | None
    download_ui: bool
    ui_path: str | None
    schema: str | None
    url_env: str | None
    pyproject: bool
    yes: bool


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _ask(prompt: str) -> str:
    """``input()``, where Ctrl-D is an empty answer rather than an EOFError traceback (B60)."""
    try:
        return input(prompt).strip()
    except EOFError:
        print()
        return ""


def _confirm(question: str) -> bool:
    return _ask(f"{question} [y/N] ").lower() in ("y", "yes")


def _ask_renames(
    kind: RenameKind, scope: str, removed: list[str], added: list[str]
) -> dict[str, str]:
    result: dict[str, str] = {}
    left = list(removed)
    for new in added:
        if not left:
            break
        options = ", ".join(left)
        what = "a move" if scope == "*" else "a rename"  # "*": names are "schema.table"
        answer = _ask(
            f"{kind} {new if scope == '*' else f'{scope}.{new}'} is new. Is it {what} of one "
            f"of: {options}? "
            "Type the old name, or press enter to create it: "
        )
        if answer:
            if answer not in left:
                raise MigrationError(f"{answer!r} is not one of {left}")
            result[answer] = new
            left.remove(answer)
    return result


def _resolver(args: Args, dialect: Dialect) -> RenameResolver:
    if args.no_renames:
        return no_renames
    renames: dict[str, str] = {}
    for item in args.rename or []:
        old, sep, new = item.partition("=")
        if not sep:
            raise MigrationError(f"--rename expects old=new, got {item!r}")
        renames[old] = new
    ask = _ask_renames if _interactive() else None
    return StrictRenames(renames, dialect.default_schema, ask)


def _diff_with_renames(
    old: Snapshot,
    new: Snapshot,
    args: Args,
    dialect: Dialect,
    *,
    compare_expressions: bool = True,
    normalized: bool = False,
    written: Snapshot | None = None,
) -> list[Step]:
    """``diff`` with the --rename flags; one that matched nothing is an error, not a
    silent drop and create (C20)."""
    for key, table in new["tables"].items():  # an older mizzle's type spelling (K8-2)
        if (before := old["tables"].get(key)) is None:
            continue
        for name, column in table["columns"].items():
            was = before["columns"].get(name)
            if was is not None and dialect.same_type(was["type"], column["type"]):
                was["type"] = column["type"]
    resolver = _resolver(args, dialect)
    steps = diff(
        old,
        new,
        resolver,
        compare_expressions=compare_expressions,
        normalized=normalized,
        written=written,
    )
    if isinstance(resolver, StrictRenames) and (unused := resolver.unused()):
        raise MigrationError(
            f"--rename {', '.join(unused)} matched no removed table or column; check the "
            "old name (schema.table for another schema)"
        )
    return steps


def _guard_data_loss(steps: Sequence[Step], allow: bool) -> None:
    risky = [s for s in steps if s.data_loss]
    if not risky or allow:
        return
    listing = "\n".join(f"  - {s.describe()}" for s in risky)
    message = f"these changes can lose data:\n{listing}"
    if _interactive():
        if _confirm(f"Warning: {message}\nContinue?"):
            return
        raise DataLossBlocked("cancelled")
    raise DataLossBlocked(f"{message}\nrerun with --allow-data-loss if this is intended")


def lock_warnings(steps: Sequence[Step]) -> list[str]:
    """The steps that lock a table that exists already for as long as it is big."""
    from mizzle.core.steps import CreateView  # a new materialized view's indexes (G42)

    created = {(s.table["schema"], s.table["name"]) for s in steps if isinstance(s, CreateTable)}
    created |= {(s.view["schema"], s.view["name"]) for s in steps if isinstance(s, CreateView)}
    return [
        f"{s.describe()}: {hint}"
        for s in steps
        if (hint := s.lock_hint) is not None
        and (getattr(s, "schema", None), getattr(s, "table", None)) not in created
    ]


async def _with_driver[R](config: Config, fn: Callable[[Driver, Dialect], Awaitable[R]]) -> R:
    dialect = config.dialect()
    url = config.url()
    try:
        driver = await dialect.connect(url, pool_size=1, statement_cache_size=100)
    except MizzleError:
        raise
    except Exception as exc:  # a malformed URL is a user error, not a traceback
        raise MigrationError(f"cannot connect to the database: {exc}") from exc
    try:
        return await fn(driver, dialect)
    finally:
        await driver.close()


async def _comparable(
    conn: Connection, dialect: Dialect, snapshot: Snapshot
) -> tuple[Snapshot, bool]:
    """``comparable``, saying so when expressions cannot be compared (M6)."""
    result, normalized = await comparable(conn, dialect, snapshot)
    if not normalized:
        print(
            "warning: this connection cannot create temporary tables (no TEMP privilege, or "
            "read only), so changes to the text of defaults, checks, policies, views, index "
            "expressions and generated columns are not compared; GRANT TEMPORARY ON DATABASE "
            "to compare them",
            file=sys.stderr,
        )
    return result, normalized


def _schemas(config: Config, *snapshots: Snapshot) -> list[str]:
    schemas = list(config.schema_filter)
    for snapshot in snapshots:
        schemas += [s for s in snapshot["schemas"] if s not in schemas]
    return schemas


def _latest(directory: MigrationsDir, dialect: Dialect) -> Snapshot:
    """The newest snapshot with its column types spelled as this mizzle spells them: one an
    older mizzle wrote (``integer[][]``) is no change (K6-5). Enum types are left as is."""
    snapshot = directory.latest_snapshot()
    enums = {e["name"] for e in snapshot["enums"].values()}
    for table in snapshot["tables"].values():
        for column in table["columns"].values():
            if column["type"].rstrip("[]") not in enums:
                column["type"] = dialect.normalize_type(column["type"])
    return snapshot


def _types_path(config: Config) -> Path:
    module = importlib.import_module(config.schema[0])
    if module.__file__ is None:
        raise MigrationError(f"cannot locate the file of {config.schema[0]}")
    path = Path(module.__file__)
    return path.with_name(f"{path.stem}_types.py")


# -- commands -------------------------------------------------------------------------


def cmd_generate(config: Config, args: Args) -> int:
    dialect = config.dialect()
    tables = config.load_tables()
    directory = MigrationsDir(config.out, dialect.name)
    previous = _latest(directory, dialect)
    prev_id = previous["id"] if directory.migrations() else None
    current = build_snapshot(
        tables, dialect, config.casing, prev_id=prev_id, objects=config.load_objects()
    )
    if args.template and not args.custom:
        raise MigrationError("--template only applies to --custom migrations")
    if args.record_schema and not args.custom:
        raise MigrationError("--record-schema only applies to --custom migrations")
    if args.custom:
        if args.template:
            template = Path(args.template)
            try:
                header = decode_sql(template.read_bytes(), template)
            except OSError as exc:
                raise MigrationError(f"cannot read --template {template}: {exc}") from exc
        else:
            header = CUSTOM_HEADER
        if args.sql:  # --sql writes nothing, not even a --custom folder
            print(header.rstrip())
            return 0
        # The schema as it was: changes to it still go into the next generated migration
        # (a custom migration may have to run before them: extensions, functions). With
        # --record-schema the migration's SQL makes the changes itself (an enum value
        # removed or renamed, H12-1), so the schema as it is now is its snapshot.
        kept = current if args.record_schema else copy.deepcopy(previous)
        kept["id"], kept["prev_id"] = current["id"], prev_id
        migration = directory.write(args.name or "custom", [], kept, header, custom=True)
        print(f"Created {migration.sql_path}")
        return 0
    steps = _diff_with_renames(previous, current, args, dialect)
    if args.sql:
        if not steps:
            print("No schema changes.")
            return 0
        for statement in dialect.render(steps):
            print(statement.sql + ";")
        return 0
    if not steps:
        print("No schema changes.")
        return 0
    # Rendered first: a change that needs a custom migration is refused before the data-loss
    # prompt asks you to confirm it (C29).
    statements = dialect.render(steps)
    _guard_data_loss(steps, args.allow_data_loss)
    # The hints are about PostgreSQL's locks. A SQLite migration holds the database's write
    # lock from start to end, and has no CREATE INDEX CONCURRENTLY.
    if dialect.name == "postgresql" and (warnings := lock_warnings(steps)):
        listing = "\n".join(f"  - {w}" for w in warnings)
        print(
            f"warning: on a big table these changes block the app while they run:\n{listing}",
            file=sys.stderr,
        )
    header = "".join(comment(s.describe()) + "\n" for s in steps)
    name = args.name or steps[0].describe()
    migration = directory.write(name, statements, current, header)
    print(f"Created {migration.sql_path} ({len(steps)} changes)")
    types_path = _types_path(config)
    if types_path.exists():
        types_path.write_text(render_types_module(tables), encoding="utf-8", newline="\n")
        print(f"Updated {types_path}")
    return 0


def cmd_migrate(config: Config, args: Args) -> int:
    directory = MigrationsDir(config.out, config.dialect_name)

    if args.dry_run:
        return _migrate_dry_run(config, args, directory)

    async def run(driver: Driver, dialect: Dialect) -> list[str]:
        return await run_migrations(
            driver,
            dialect,
            directory,
            schema=config.migrations_schema,
            lock_timeout=args.lock_timeout,
            target=args.to,
            on_apply=lambda m: print(f"Applying {m.name}"),
        )

    applied = asyncio.run(_with_driver(config, run))
    if applied:
        print(f"Applied {len(applied)} migration(s).")
        return 0
    if args.to is not None:
        note = asyncio.run(_target_note(config, directory, args.to))
        if note is not None:
            print(note)
            return 0
    print("Database is up to date.")
    return 0


async def _target_note(config: Config, directory: MigrationsDir, target: str) -> str | None:
    """Say that ``--to`` names a migration the database has already applied, instead of the
    bare "up to date" that hides the migrations after it."""

    async def run(driver: Driver, dialect: Dialect) -> str | None:
        migrations = directory.migrations()
        target_index = resolve_target(migrations, target)
        target_migration = next(m for m in migrations if m.index == target_index)
        async with driver.acquire() as conn:
            try:
                applied = await dialect.applied_migrations(conn, config.migrations_schema)
            except DatabaseError as exc:
                if exc.sqlstate in ("42P01", "3F000"):  # undefined table / schema
                    applied = {}
                else:
                    raise
        last = max((m.index for m in migrations if m.name in applied), default=0)
        if target_index > last:
            return None
        ahead = f"; the database is ahead of it ({last:04d})" if target_index < last else ""
        return f"Target {target_migration.name} is already applied{ahead}."

    return await _with_driver(config, run)


def _migrate_dry_run(config: Config, args: Args, directory: MigrationsDir) -> int:
    """Print the SQL ``migrate`` would run, without touching the database. It makes the same
    tamper, missing-on-disk and ordering checks, so a run that would fail fails here too."""

    async def plan(driver: Driver, dialect: Dialect) -> list[tuple[Migration, bool]]:
        async with driver.acquire() as conn:
            try:
                applied = await dialect.applied_migrations(conn, config.migrations_schema)
            except DatabaseError as exc:
                if exc.sqlstate in ("42P01", "3F000"):  # undefined table / schema
                    applied = {}
                else:
                    raise
            pending = pending_migrations(
                directory.migrations(), applied, args.to, dialect=dialect.name
            )
            await refuse_commented_out(conn, dialect, pending, applied)
            building, plans = not applied, list[tuple[Migration, bool]]()
            for m in pending:
                # What migrate would only record prints no SQL (K4-18). On a database it builds,
                # nothing is there yet for a record to be judged by.
                recorded = not (building and plans) and await only_recorded(
                    conn, dialect, directory.migrations(), pending, m, building
                )
                building = building and not recorded
                plans.append((m, recorded))
            return plans

    pending = asyncio.run(_with_driver(config, plan))
    if not pending:
        print("Database is up to date.")
        return 0
    for migration, recorded in pending:
        print(comment(migration.name))
        if recorded:
            what = "changes" if migration.pulled() else "objects"
            kind = "pulled changes" if migration.pulled() else "baseline"
            print(f"-- record {kind}: the database has its {what}, so nothing runs")
        else:
            print(migration.sql().rstrip())
    print(f"\n{len(pending)} pending migration(s); nothing was applied (--dry-run).")
    return 0


def _url_target(url: str, dialect: str = "postgresql") -> tuple[str, str]:
    """``(host[:port], database)`` from the URL, without any password."""
    if dialect == "mysql":
        from mizzle.dialects.mysql.driver import Target

        return Target(url, 10.0).place
    try:
        parsed = urlparse(url)
        port: int | str | None = parsed.port
    except ValueError as exc:  # its message names the bad part, never the password
        raise MigrationError(f"the database URL is malformed: {exc}") from None
    if not parsed.scheme:
        raise MigrationError("the database URL must be a postgresql:// URL")
    # Where the driver connects: the URL's host, else ?host=, else PGHOST (F15).
    query = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
    # The driver percent-decodes the host and database name, so compare them decoded (G23).
    host = unquote(parsed.hostname or "") or query.get("host")
    port = port or query.get("port")
    # A connection service fills in what the URL leaves out from a service file; rather
    # than guess which file and entry, ask for the server in the URL (H35).
    if (service := query.get("service") or os.environ.get("PGSERVICE")) and not (host and port):
        raise MigrationError(
            f"the database URL uses the connection service {service!r}, so reset cannot "
            "name the server it would drop on; put the host and port in the URL "
            "(postgresql://HOST:PORT/NAME)"
        )
    host = host or os.environ.get("PGHOST") or "localhost"
    if port := port or os.environ.get("PGPORT"):
        host = f"{host}:{port}"
    return host, unquote(parsed.path.lstrip("/"))


def _managed_only(live: Snapshot, managed: Snapshot) -> Snapshot:
    """The part of ``live`` that mizzle manages: objects named in ``managed``. Reset drops
    this, never an unmanaged table, view or enum in the same schema."""
    out = copy.deepcopy(live)
    tables = live.get("tables", {})
    out["tables"] = {k: v for k, v in tables.items() if k in managed.get("tables", {})}
    views = live.get("views", {})
    out["views"] = {k: v for k, v in views.items() if k in managed.get("views", {})}
    enums = live.get("enums", {})
    out["enums"] = {k: v for k, v in enums.items() if k in managed.get("enums", {})}
    return out


def cmd_reset(config: Config, args: Args) -> int:
    """Drop every mizzle-managed object and re-run every migration from scratch."""
    directory = MigrationsDir(config.out, config.dialect_name)
    migrations = directory.migrations()
    if not migrations:
        print("No migrations to run.")
        return 0
    if config.dialect_name == "sqlite":
        from mizzle.dialects.sqlite.driver import database_path

        database = database_path(config.url())
        host = "sqlite"
    else:
        host, database = _url_target(config.url(), config.dialect_name)
    if not database:
        # The driver would connect to ?dbname=, PGDATABASE or the user name instead, so the
        # name the user confirms could differ from the database dropped (B56).
        raise MigrationError(
            "reset needs the database URL to name the database (postgresql://host/NAME), "
            "so the name you confirm is the database it drops"
        )
    if args.database is not None and args.database != database:
        raise MigrationError(
            f"--database {args.database!r} does not match the URL database {database!r}"
        )
    # Reset re-runs every migration on top of dropping only what the latest snapshot holds.
    # In one transaction a failure rolls everything back; a statement that cannot run in a
    # transaction rules that out, and then hand-written SQL (which may create objects reset
    # does not drop, so it fails the second time) could leave the database half reset.
    hand = _hand_written(directory)
    for migration in migrations:
        if word := migration.transaction_control(config.dialect_name):
            # Every migration runs inside reset's transaction; a COMMIT in one ended it, so
            # the drops stayed while reset reported a rollback (B52).
            raise MigrationError(
                f"{migration.name} contains {word}: mizzle runs each migration in a "
                "transaction, and a statement that ends it would make reset impossible to "
                "roll back. Take the transaction control out of the migration"
            )
    if records := [m for m in migrations if m.commented_out()]:  # (M2)
        raise MigrationError(f"refusing to reset: {commented_out_message(records)}")
    # The migrations before the first one that cannot run in a transaction re-run in the
    # same transaction as the drops; the rest run after it commits (B51).
    first = next(
        (
            i
            for i, m in enumerate(migrations)
            if not all(s.transactional for s in m.statements(directory.dialect))
        ),
        len(migrations),
    )
    if config.dialect_name == "mysql":  # it commits at each CREATE and DROP
        first = 0
    one_transaction = first == len(migrations)
    if hand and not one_transaction:
        raise MigrationError(
            f"reset cannot safely re-run the hand-written SQL in {', '.join(hand)}: it may "
            "create objects reset does not drop, and a migration that cannot run in a "
            "transaction means a failure could not be rolled back. Drop and recreate the "
            "database instead, then run `mizzle migrate`"
        )
    if args.force:
        if args.database is None:
            raise MigrationError(
                f"reset drops every managed object on {host}/{database}; "
                f"rerun with --force --database {database!r} to confirm"
            )
    elif not _interactive():
        raise MigrationError(
            f"reset drops every managed object on {host}/{database}; "
            f"pass --force --database {database!r} to confirm"
        )
    if not one_transaction:
        print(
            f"Note: {migrations[first].name} cannot run in a transaction, so a failure from "
            "there on cannot be rolled back; reset then stops and says what it applied."
        )
    if (
        not args.force
        and _ask(
            f"Drop every mizzle-managed object on {host}/{database} and re-run all "
            f"{len(migrations)} migration(s)? Type the database name to confirm: "
        )
        != database
    ):
        print("Cancelled: that is not the database name.")
        return 1

    async def run(driver: Driver, dialect: Dialect) -> int:
        latest = directory.latest_snapshot()
        async with driver.acquire() as conn, migration_lock(conn, dialect, args.lock_timeout):
            schemas = _schemas(config, latest)
            live = await dialect.introspect(conn, schemas, list(latest.get("roles", {})))
            managed_live = _managed_only(live, latest)
            steps = diff(
                managed_live,
                empty_snapshot(config.dialect_name),
                no_renames,
                compare_expressions=False,
            )

            async def rerun(migration: Migration) -> None:
                if dialect.name == "mysql":
                    from mizzle.dialects.mysql.migrations import apply

                    statements = migration.statements(dialect.name)
                    schema, digest = config.migrations_schema, migration.hash()
                    await apply(conn, schema, migration.name, digest, statements)
                    return
                record = dialect.record_migration(
                    config.migrations_schema, migration.name, migration.hash()
                )
                await apply_statements(
                    conn, migration.statements(dialect.name), record, custom=migration.custom
                )

            one = nullcontext() if dialect.name == "mysql" else conn.transaction()
            try:
                async with one:  # all drops, or none
                    for statement in dialect.render(steps):
                        await conn.execute(statement.sql, [])
                    # The history table is not in the schema diff; always clear it so
                    # every migration runs again even when its schema is not managed.
                    await dialect.drop_migrations_table(conn, config.migrations_schema)
                    await dialect.ensure_migrations_table(conn, config.migrations_schema)
                    for migration in migrations[:first]:
                        await rerun(migration)
                        if dialect.name == "postgresql":
                            await check_constraints_now(conn)
            except DatabaseError as exc:
                hint = (
                    f" Hand-written SQL in {', '.join(hand)} may create objects reset "
                    "does not drop; drop them by hand, or recreate the database."
                    if hand
                    else ""
                )
                if dialect.name == "mysql":
                    raise MigrationError(
                        f"reset stopped while it dropped the managed objects: {exc}. MySQL "
                        "cannot undo the drops before it; fix the cause and run reset again"
                    ) from exc
                raise MigrationError(
                    f"reset failed and was rolled back; the database is unchanged: {exc}{hint}"
                ) from exc
            if dialect.name == "postgresql":  # printed once they are committed
                for migration in migrations[:first]:
                    print(f"Applied {migration.name}")
            for done, migration in enumerate(migrations[first:], first):
                try:
                    await rerun(migration)
                except (DatabaseError, MigrationError) as exc:
                    raise MigrationError(
                        f"reset dropped the managed objects and re-ran {done} "
                        f"migration(s), then {migration.name} failed: {exc}. The database "
                        "is partly reset: a statement that cannot run in a transaction "
                        "cannot be rolled back. Fix the cause, then run `mizzle migrate` "
                        "to apply the rest"
                    ) from exc
                print(f"Applied {migration.name}")
            return len(migrations)

    applied = asyncio.run(_with_driver(config, run))
    if config.dialect_name == "sqlite":  # committed, all together, when the lock ends
        for migration in migrations:
            print(f"Applied {migration.name}")
    print(f"Reset: applied {applied} migration(s).")
    return 0


def cmd_squash(config: Config, args: Args) -> int:
    """Collapse the migration history into one migration that builds the latest schema."""
    dialect = config.dialect()
    directory = MigrationsDir(config.out, config.dialect_name)
    migrations = directory.migrations()
    if not migrations:
        print("No migrations to squash.")
        return 0
    if len(migrations) == 1 and migrations[0].supersedes:
        print("Nothing to squash: the history is already one squashed migration.")
        return 0
    if hand := _hand_written(directory):
        raise MigrationError(
            f"squash would lose hand-written SQL in {', '.join(hand)} (a custom migration, "
            "or SQL edited after generate); take it out, squash, then add it to the squashed "
            "migration by hand"
        )
    # Every name any database may have applied, so each history can adopt the squash.
    supersedes = [name for m in migrations for name in (*m.supersedes, m.name)]
    base = slugify(args.name or "squash")[:40]
    slug, n = base, 1
    while f"0001_{slug}" in supersedes:  # a reused name would read as an edited migration
        n += 1
        slug = f"{base}_{n}"
    stopped = None
    try:
        applied = _applied_now(config)
        stopped = _stopped(config) if applied is not None else None
    except MizzleError:  # squash works offline; the warning below is best effort
        applied = None
    if stopped:
        raise MigrationError(
            f"refusing to squash: {stopped} stopped half way. Fix the statement it stopped at "
            "and run `mizzle migrate` first"
        )
    done = [name for name in supersedes if applied and name in applied]
    if applied is not None and done and not history_complete(supersedes, applied):
        # Squashing anyway left advice that could only be followed after a git restore (B63).
        raise MigrationError(
            "refusing to squash: "
            + partial_squash_message("the squash", supersedes, done)
            + " Run `mizzle migrate` first"
        )
    latest = directory.latest_snapshot()
    steps = diff(empty_snapshot(config.dialect_name), latest, no_renames, compare_expressions=False)
    statements = dialect.render(steps)
    latest["prev_id"] = None
    # A squashed baseline stays one, for a database that has the schema but no history (M8).
    header = (
        f"{BASELINE}\n-- Squashed from a pulled baseline. migrate records it as applied where "
        "the database already has exactly this schema, and creates it on an empty database.\n"
        if migrations[0].sql().startswith(BASELINE)
        else ""
    )
    migration = directory.write(slug, statements, latest, header, supersedes=supersedes)
    print(f"Squashed {len(migrations)} migration(s) into {migration.name}.")
    print("A database that applied the old history treats it as applied; a fresh one runs it.")
    return 0


def cmd_seed(config: Config, _args: Args) -> int:
    """Run every ``*.sql`` file in the seed directory, in name order."""
    folder = config.seed if config.seed.is_absolute() else config.root / config.seed
    scripts = sorted(folder.glob("*.sql")) if folder.is_dir() else []
    if not scripts:
        print(f"No seed scripts in {folder}.")
        return 0

    async def run(driver: Driver, dialect: Dialect) -> int:
        async with driver.acquire() as conn:
            postgres = dialect.name == "postgresql"
            settings = await session_settings(conn) if postgres else []
            for script in scripts:
                print(f"Seeding {script.name}")
                await apply_statements(
                    conn,
                    parse_sql(decode_sql(script.read_bytes(), script), config.dialect_name),
                    keep_session=True,  # a SET in 00.sql is for the next files too
                )
            if postgres:
                await restore_session(conn, settings)
        return len(scripts)

    count = asyncio.run(_with_driver(config, run))
    print(f"Ran {count} seed script(s).")
    return 0


def cmd_push(config: Config, args: Args) -> int:
    tables, objects = config.load_tables(), config.load_objects()

    async def run(driver: Driver, dialect: Dialect) -> int:
        desired = build_snapshot(tables, dialect, config.casing, objects=objects)
        async with driver.acquire() as conn:
            live = await dialect.introspect(
                conn, _schemas(config, desired), list(desired.get("roles", {}))
            )
            # View queries and expressions as the database prints them, only to compare: the
            # SQL that runs has them as written (M1).
            printed, normalized = await _comparable(conn, dialect, desired)
            steps = _diff_with_renames(
                live,
                printed,
                args,
                dialect,
                compare_expressions=False,
                normalized=normalized,
                written=desired,
            )
            if not steps:
                print("Database is up to date.")
                return 0
            statements = dialect.render(steps)
            for statement in statements:
                print(statement.sql + ";")
            if args.dry_run:
                return 0
            _guard_data_loss(steps, args.allow_data_loss)
            if not args.force:
                if not _interactive():
                    raise MigrationError("push changes the database directly; pass --force")
                if not _confirm("Apply these changes?"):
                    return 1
            if dialect.name == "sqlite":
                async with migration_lock(conn, dialect, 60):
                    if live != await dialect.introspect(conn, ["main"]):
                        raise MigrationError("SQLite schema changed during push, run push again")
                    await apply_statements(conn, statements)
            else:
                await apply_statements(conn, statements)
        print(f"Applied {len(steps)} change(s).")
        return 0

    return asyncio.run(_with_driver(config, run))


def cmd_pull(config: Config, args: Args) -> int:
    # A new project gets the pulled tables as its schema module. An existing schema module
    # is never overwritten (the result goes next to it, to compare and copy from), unless
    # --update: another app owns the schema and this one follows it.
    schema_file = config.schema_file()
    if args.out:
        out = Path(args.out)
    elif schema_file.exists() and not args.update:
        out = schema_file.with_name("pulled_schema.py")
    else:
        out = schema_file
    if out.exists() and not (args.force or args.update):
        raise MigrationError(f"{out} exists; pass --force to overwrite it")

    directory = MigrationsDir(config.out, config.dialect_name)
    update = args.update and bool(directory.migrations())

    async def run(driver: Driver, dialect: Dialect) -> tuple[Snapshot, Snapshot, bool]:
        previous = _latest(directory, dialect)
        # The filter's schemas and those the project already manages, as push reads: a
        # table in another schema was recorded as dropped (H34).
        schemas = _schemas(config, previous)
        async with driver.acquire() as conn:
            for what in await dialect.skipped_objects(conn, schemas):
                print(f"warning: pull skips {what} (not managed by mizzle)", file=sys.stderr)
            # --update keeps the roles the schema manages, and compares its policies and
            # expressions as the database prints them (K6-8).
            roles = list(previous.get("roles", {})) if update else []
            live = await dialect.introspect(conn, schemas, roles)
            for relation in [*live["tables"].values(), *live.get("views", {}).values()]:
                for index in relation.get("indexes", {}).values():
                    # Written as a valid one (introspect warned): the mark is only for diff.
                    cast(dict[str, object], cast(object, index)).pop("invalid", None)
            normalized = True
            if update:
                previous, normalized = await _comparable(conn, dialect, previous)
            return live, previous, normalized

    snapshot, previous, normalized = asyncio.run(_with_driver(config, run))
    if config.dialect_name == "sqlite":
        from mizzle.dialects.sqlite.ddl import require_reproducible

        for table in snapshot["tables"].values():
            require_reproducible(table)
    # The file's text first: a .mizzle file that cannot be written must not leave a recorded
    # migration behind (the next pull --update would then see nothing to do).
    if out.suffix == ".mizzle":
        from mizzle.kit.dsl import to_mizzle

        text = to_mizzle(snapshot)
    else:
        text = render_schema_module(snapshot, casing=config.casing)
    steps = []
    if update:
        steps = diff(
            previous,
            snapshot,
            no_renames,
            compare_expressions=False,
            normalized=normalized,
            pulled=True,
        )
        if not steps:
            print("Up to date with the database.")
            return 0
    # Rendered before anything is written: it can refuse the schema.
    baseline = not directory.migrations()
    if baseline:
        steps = diff(
            empty_snapshot(config.dialect_name), snapshot, no_renames, compare_expressions=False
        )
    statements = config.dialect().render(steps)
    # The file before the record (S04): a write that failed after the migration was recorded
    # left the file old, and the next pull --update said "Up to date with the database."
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8", newline="\n")
    print(f"Wrote {out} ({len(snapshot['tables'])} tables)")
    if update:
        snapshot["id"], snapshot["prev_id"] = str(uuid.uuid4()), previous["id"]
        migration = directory.write(args.name or "pull", statements, snapshot, PULLED_HEADER)
        print(f"Recorded {migration.path} ({len(steps)} changes, already in the database)")
    if baseline:
        # (K7) The baseline creates what was pulled: migrate only records it on a
        # database that has these objects, and runs it on an empty one.
        header = (
            f"{BASELINE}\n-- Pulled from an existing database. migrate records it as applied "
            "where these objects exist, and creates them on an empty database.\n"
        )
        migration = directory.write("pull", statements, snapshot, header)
        print(f"Created baseline {migration.path}")
    return 0


PULLED_HEADER = (
    f"{PULLED}\n-- Pulled from the database, where another app applied these changes. migrate\n"
    "-- only records it where they are, and runs it on a database it builds from the start.\n"
)


_CUSTOM_HASH = hashlib.sha256(format_sql([], CUSTOM_HEADER).encode()).hexdigest()


def _edited(entry: JournalEntry, migration: Migration) -> bool:
    """A generated migration whose SQL changed after generate. A --custom one is meant to be
    written after generate (an old journal marks it only by its empty-template hash)."""
    return (
        not migration.custom
        and entry["hash"] != _CUSTOM_HASH
        and not migration.matches(entry["hash"])
    )


def _hand_written(directory: MigrationsDir) -> list[str]:
    """Migrations holding SQL a person wrote: custom ones, and generated ones edited later."""
    return [
        m.name
        for entry, m in zip(directory.journal()["entries"], directory.migrations(), strict=True)
        if _edited(entry, m)
        or ((m.custom or entry["hash"] == _CUSTOM_HASH) and m.statements(directory.dialect))
    ]


def cmd_check(config: Config, args: Args) -> int:
    directory = MigrationsDir(config.out, config.dialect_name)
    if args.fix:
        fixes = directory.repair()
        for fix in fixes:
            print(f"fixed: {fix}")
        if not fixes:
            print("Nothing to fix.")
    problems: list[str] = []
    warnings: list[str] = []
    journal = directory.journal()
    names = [e["name"] for e in journal["entries"]]
    prev_id: str | None = None
    seen: set[str] = set()
    migrations = directory.migrations(unlisted_ok=True)  # reported below
    for entry, migration in zip(journal["entries"], migrations, strict=True):
        if not migration.sql_path.exists() or not migration.snapshot_path.exists():
            problems.append(f"{migration.name}: migration.sql or snapshot.json is missing")
            continue
        if _edited(entry, migration):
            warnings.append(f"{migration.name}: migration.sql was edited after generate")
        snapshot = migration.snapshot(directory.dialect)
        if snapshot["id"] in seen:
            problems.append(f"{migration.name}: duplicate snapshot id")
        seen.add(snapshot["id"])
        if snapshot["prev_id"] != prev_id:
            problems.append(
                f"{migration.name}: snapshot does not follow the previous migration "
                "(two branches generated migrations from the same parent?)"
            )
        prev_id = snapshot["id"]
    for name in directory.unlisted():  # migration-named folders only (K4-11)
        problems.append(f"{name}: folder is not in meta/journal.json")
    for w in warnings:
        print(f"warning: {w}")
    for p in problems:
        print(f"error: {p}")
    if problems:
        return 1
    print(f"{len(names)} migration(s) OK.")
    return 0


def _applied_now(config: Config) -> dict[str, str] | None:
    """The applied migrations, or ``None`` when there is no database URL to ask."""
    try:
        config.url()
    except MigrationError:
        return None

    async def load(driver: Driver, dialect: Dialect) -> dict[str, str]:
        # Read only: no migrations table (or schema) yet means nothing is applied.
        async with driver.acquire() as conn:
            try:
                return await dialect.applied_migrations(conn, config.migrations_schema)
            except DatabaseError as exc:
                if exc.sqlstate in ("42P01", "3F000"):  # undefined table / schema
                    return {}
                raise

    return asyncio.run(_with_driver(config, load))


def _stopped(config: Config) -> str | None:
    """The migration that stopped half way on MySQL: its folder must stay until it is done."""
    if config.dialect_name != "mysql":
        return None

    async def load(driver: Driver, _dialect: Dialect) -> str | None:
        from mizzle.dialects.mysql.migrations import partial

        async with driver.acquire() as conn:
            found = await partial(conn, config.migrations_schema)
        return found.name if found else None

    return asyncio.run(_with_driver(config, load))


def cmd_status(config: Config, args: Args) -> int:
    directory = MigrationsDir(config.out, config.dialect_name)
    migrations = directory.migrations()
    applied = _applied_now(config)
    if applied is not None:
        refuse_partial_squash(migrations, applied)
    superseded = superseded_names(migrations)

    rows: list[dict[str, object]] = []
    counts = {"applied": 0, "pending": 0, "unknown": 0}
    changed: list[str] = []  # applied, then edited on disk; still counted applied (K13)
    for migration in migrations:
        if applied is None:
            state = "unknown"
        elif migration.name in applied:
            state = "applied"
            if not migration.matches(applied[migration.name]):
                state = "changed"
                changed.append(migration.name)
        elif squash_adopted(migration, applied):
            state = "applied"  # a squash whose replaced history is applied
        else:
            state = "pending"
        counts["applied" if state == "changed" else state] += 1
        rows.append({"name": migration.name, "state": state})
    known = {m.name for m in migrations} | superseded
    missing = [name for name in (applied or {}) if name not in known]

    if args.json:
        print(
            json.dumps(
                {
                    "migrations": rows,
                    "applied": counts["applied"],
                    "pending": counts["pending"],
                    "changed": changed,
                    "missing": missing,
                }
            )
        )
    elif not migrations and not missing:
        print("No migrations.")
    else:
        # Also with no migrations on disk: applied ones missing there are shown (C29).
        width = max((len(n) for n in [*(m.name for m in migrations), *missing]), default=0)
        labels = {
            "unknown": "unknown (set the database URL to compare)",
            "pending": "pending",
            "changed": "applied (changed after it was applied)",
            "applied": "applied",
        }
        for row in rows:
            print(f"  {row['name']:<{width}}  {labels[cast(str, row['state'])]}")
        if applied is None:
            print(f"\n{len(migrations)} migration(s). Set ${config.url_env} to compare.")
        else:
            for name in missing:
                print(f"  {name:<{width}}  applied but missing on disk")
            print(f"\n{counts['applied']} applied, {counts['pending']} pending.")
    # An applied migration edited on disk is a failure, exactly as `migrate` treats it.
    failed = applied is None or counts["pending"] or changed or missing
    if args.check and failed:
        return 1
    return 0


def cmd_info(config: Config, args: Args) -> int:
    directory = MigrationsDir(config.out, config.dialect_name)
    migrations = directory.migrations()
    print("mizzle")
    print(f"  dialect:     {config.dialect_name}")
    print(f"  config:      {config.root}")
    print(f"  schema:      {', '.join(config.schema)} ({config.schema_file()})")
    print(f"  migrations:  {config.out} ({len(migrations)} on disk)")
    try:
        config.url()
    except MigrationError as exc:
        print(f"  database:    {exc}")
        print(f"  applied:     unknown (set ${config.url_env})")
        return 1 if args.command == "doctor" else 0

    async def inspect(driver: Driver, dialect: Dialect) -> tuple[str, dict[str, str], list[Step]]:
        async with driver.acquire() as conn:
            [row] = await conn.fetch_dicts(
                {
                    "sqlite": "SELECT sqlite_version() AS v",
                    "mysql": "SELECT VERSION() AS v",
                }.get(dialect.name, "SELECT pg_catalog.current_setting('server_version') AS v"),
                [],
            )
            latest = _latest(directory, dialect)
            try:
                applied = await dialect.applied_migrations(conn, config.migrations_schema)
            except DatabaseError as exc:
                if exc.sqlstate in ("42P01", "3F000"):  # undefined table / schema
                    applied = {}
                else:
                    raise
            live = await dialect.introspect(
                conn, _schemas(config, latest), list(latest.get("roles", {}))
            )
            desired, normalized = await _comparable(conn, dialect, latest)
            drift = diff(
                live, desired, no_renames, compare_expressions=False, normalized=normalized
            )
            return str(row["v"]), applied, drift

    version, applied, drift = asyncio.run(_with_driver(config, inspect))
    superseded = superseded_names(migrations)
    known = {m.name for m in migrations} | superseded
    missing = [name for name in applied if name not in known]
    changed = [m.name for m in migrations if m.name in applied and not m.matches(applied[m.name])]

    def in_effect(migration: Migration) -> bool:
        return migration.name in applied or squash_adopted(migration, applied)

    pending = sum(1 for m in migrations if not in_effect(m))
    try:
        refuse_partial_squash(migrations, applied)
        partial = None
    except MigrationError as exc:  # migrate refuses this state; say so here too (B62)
        partial = str(exc)
    engine = {"sqlite": "SQLite", "mysql": "MySQL"}.get(config.dialect_name, "PostgreSQL")
    print(f"  database:    {engine} {version}")
    print(f"  applied:     {len(migrations) - pending} applied, {pending} pending")
    if changed:
        print(f"  changed:     {len(changed)} applied migration(s) edited after they were applied")
    for name in missing:
        print(f"  missing:     {name} is applied but not on disk")
    if partial:
        print(f"  squash:      {partial}")
    if drift:
        print(f"  drift:       {len(drift)} change(s) between the database and the migrations")
        for step in drift[:10]:
            print(f"    - {step.describe()}")
    else:
        print("  drift:       none")
    if args.command == "doctor":
        return 1 if pending or drift or changed or missing or partial else 0
    return 0


def cmd_drop(config: Config, args: Args) -> int:
    directory = MigrationsDir(config.out, config.dialect_name)
    migrations = directory.migrations()
    if not migrations:
        raise MigrationError("there are no migrations to drop")
    latest = migrations[-1]
    # Read only, so a read-only role can check too (G22).
    if (done := _applied_now(config)) is not None:
        # A squash the database adopted is applied too, though its own name is not recorded:
        # dropping it deleted the only copy of the history (C21).
        if latest.name in done or squash_adopted(latest, done):
            raise MigrationError(f"{latest.name} is already applied; write a new migration instead")
        if _stopped(config) == latest.name:
            raise MigrationError(
                f"{latest.name} stopped half way, and MySQL cannot undo what ran. Fix the "
                "statement it stopped at and run `mizzle migrate`"
            )
    elif not args.force:
        raise MigrationError(
            f"cannot verify {latest.name} is unapplied: set {config.url_env} or pass --force"
        )
    directory.drop_latest()
    print(f"Dropped {latest.name}")
    return 0


def cmd_typegen(config: Config, args: Args) -> int:
    tables = config.load_tables()
    path = Path(args.out) if args.out else _types_path(config)
    path.write_text(render_types_module(tables), encoding="utf-8", newline="\n")
    print(f"Wrote {path}")
    return 0


def _schema_config(args: Args) -> Config | None:
    """The project's config, if it has one: .mizzle files work without."""
    if args.config or Path("mizzle.toml").exists():
        return load_config(args.config)
    if Path("pyproject.toml").exists():
        from mizzle.kit.config import load_toml

        tool = load_toml(Path("pyproject.toml")).get("tool")
        if isinstance(tool, dict) and "mizzle" in tool:
            return load_config()
    return None


def _schema_dialect(args: Args) -> str:
    if args.dialect:
        return args.dialect
    config = _schema_config(args)
    return config.dialect_name if config else "postgresql"


def _read_mizzle(path: Path | None) -> str:
    """The file, or stdin, with its own line ends."""
    try:
        return (sys.stdin.buffer.read() if path is None else path.read_bytes()).decode()
    except UnicodeDecodeError:
        name = path or "stdin.mizzle"
        raise MigrationError(f"{name}: a .mizzle file must be UTF-8") from None


def cmd_schema(args: Args) -> int:
    from mizzle.kit.dsl import to_python

    source = Path(args.file)
    if source.is_dir():
        raise MigrationError(f"{source} is a directory: name the .mizzle file")
    out = Path(args.out) if args.out else source.with_suffix(".py")
    config = _schema_config(args)
    text = to_python(
        _read_mizzle(source).replace("\r\n", "\n").replace("\r", "\n"),
        str(source),
        dialect=_schema_dialect(args),
        casing=config.casing if config else None,
    )
    out.write_text(text, encoding="utf-8", newline="\n")
    print(f"Wrote {out}")
    return 0


def cmd_format(args: Args) -> int:
    from mizzle.kit.dsl import format_mizzle

    if args.files == ["-"]:  # stdin to stdout, for editors
        text = _read_mizzle(None)
        lines = text.replace("\r\n", "\n").replace("\r", "\n")
        formatted = format_mizzle(lines, "stdin.mizzle", dialect=_schema_dialect(args))
        if args.check:
            if formatted != text:
                print("Would format stdin.mizzle")
            return int(formatted != text)
        sys.stdout.flush()
        sys.stdout.buffer.write(formatted.encode())  # UTF-8 like the file, not the locale's
        return 0
    changed: list[str] = []
    for name in args.files:
        path = Path(name)
        text = _read_mizzle(path)  # its own line ends too, to see that they change
        lines = text.replace("\r\n", "\n").replace("\r", "\n")
        formatted = format_mizzle(lines, name, dialect=_schema_dialect(args))
        if formatted != text:
            changed.append(name)
            if not args.check:
                path.write_text(formatted, encoding="utf-8", newline="\n")
    for name in changed:
        print(f"{'Would format' if args.check else 'Formatted'} {name}")
    return 1 if args.check and changed else 0


def cmd_lsp(_args: Args) -> int:
    from mizzle.kit.lsp import serve

    return serve(sys.stdin.buffer, sys.stdout.buffer)


INIT_SCHEMA = "db/schema.py"
INIT_URL = "DATABASE_URL"
VARIABLE = r"[A-Za-z_][A-Za-z0-9_]*"
# Without the answer: it can be a URL with a password.
BAD_VARIABLE = "enter the name of the variable, such as DATABASE_URL, not the URL"


def _ask_init(root: Path, args: Args, has_section: bool) -> None:
    """Ask for each setting that no option gives. Enter takes the default."""

    def bad_schema(answer: str) -> str | None:
        try:
            if Path(answer).suffix != suffix:
                return f"enter the name of a {suffix} file"
            module_name(root / answer, root)
        except MigrationError as exc:
            return str(exc).removeprefix("--")
        return None

    def bad_folder(answer: str) -> str | None:
        path = root / answer
        return f"{answer} is a file" if path.exists() and not path.is_dir() else None

    def bad_variable(answer: str) -> str | None:
        return None if re.fullmatch(VARIABLE, answer) else BAD_VARIABLE

    suffix = ".py"
    if args.dialect is None:
        dialects = ("postgresql", "sqlite", "mysql")
        options = (("PostgreSQL", ""), ("SQLite", ""), ("MySQL", ""))
        args.dialect = dialects[prompts.choose("Which database?", options)]
    if args.schema is None:
        kinds = (("Python", "db/schema.py"), (".mizzle", "shorter; mizzle writes the Python file"))
        suffix = (".py", ".mizzle")[prompts.choose("How do you want to write tables?", kinds)]
        default = str(Path(INIT_SCHEMA).with_suffix(suffix))
        args.schema = prompts.ask("Schema file", default, bad_schema)
    if args.out is None:
        args.out = prompts.ask("Migrations folder", "migrations", bad_folder)
    if args.url_env is None:
        args.url_env = prompts.ask("Variable with the database URL", INIT_URL, bad_variable)
    if not args.pyproject and not has_section and (root / "pyproject.toml").exists():
        files = (("mizzle.toml", ""), ("pyproject.toml", ""))
        args.pyproject = prompts.choose("Where do the settings go?", files) == 1


def cmd_init(args: Args) -> int:
    root = Path.cwd()
    asks = _interactive() and not args.yes
    if args.url_env is not None and not re.fullmatch(VARIABLE, args.url_env):
        raise MigrationError(f"--url-env: {BAD_VARIABLE}")
    if asks:
        has_section = check_new(root, args.force)  # before the questions
        prompts.intro("mizzle")
        _ask_init(root, args, has_section)
    url_env = args.url_env or INIT_URL
    schema = args.schema or INIT_SCHEMA
    lines = init_project(
        root,
        schema_file=Path(schema),
        out=args.out or "migrations",
        url_env=url_env,
        dialect=args.dialect or "postgresql",
        in_pyproject=args.pyproject,
        force=args.force,
    )
    example = {
        "sqlite": "sqlite:///app.db",
        "mysql": "mysql://user:password@localhost:3306/db",
    }.get(args.dialect or "", "postgresql://user:password@localhost:5432/db")
    commands = (
        (f"export {url_env}={example}", ""),
        *([(f"mizzle schema {schema}", "after each change to it")] if ".mizzle" in schema else []),
        ("mizzle generate", "write the first migration from your schema"),
        ("mizzle migrate", "apply it"),
    )
    width = max(len(command) for command, why in commands if why)
    steps = [f"{command:{width}}   # {why}" if why else command for command, why in commands]
    if asks:
        prompts.done(lines)
        prompts.outro("Next", steps)
    else:
        print("\n".join([*(f"  {line}" for line in lines), "\nNext:", *(f"  {s}" for s in steps)]))
    return 0


def cmd_studio(config: Config, args: Args) -> int:
    if args.download_ui:
        # Prefetch for offline use: this needs no Studio extra, only the standard library.
        from mizzle.studio.assets import ui_path

        print(f"Studio UI at {ui_path(args.ui_path)}")
        return 0
    try:
        from mizzle.studio.server import serve
    except ImportError as exc:
        raise MigrationError("Studio needs extra packages: pip install 'mizzle[studio]'") from exc
    serve(
        config,
        port=args.port,
        read_only=args.read_only,
        open_browser=not args.no_open,
        ui_dir=args.ui_path,
        host=args.host,
        token=args.token,
        auth=args.auth,
    )
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mizzle", description="mizzle migration kit")
    parser.add_argument("--config", type=Path, help="mizzle.toml or pyproject.toml to use")
    sub = parser.add_subparsers(dest="command", required=True)

    def renames(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--rename",
            action="append",
            metavar="OLD=NEW",
            help="table rename (users=people) or column rename (users.name=full_name)",
        )
        p.add_argument("--no-renames", action="store_true", help="treat changes as drop + create")
        p.add_argument("--allow-data-loss", action="store_true")

    p = sub.add_parser("init", help="set up mizzle in this project")
    p.add_argument("--dialect", choices=("postgresql", "sqlite", "mysql"))
    p.add_argument("--schema", help=f".py or .mizzle file to create ({INIT_SCHEMA})")
    p.add_argument("--out", help="migrations folder (migrations)")
    p.add_argument("--url-env", help=f"env var with the database URL ({INIT_URL})")
    p.add_argument("--pyproject", action="store_true", help="use [tool.mizzle] in pyproject.toml")
    p.add_argument("--force", action="store_true", help="replace an existing mizzle.toml")
    p.add_argument("--yes", "-y", action="store_true", help="ask nothing, use the defaults")
    p.set_defaults(func=None)

    p = sub.add_parser("generate", help="write a migration from schema changes")
    p.add_argument("--name")
    p.add_argument("--custom", action="store_true", help="empty migration for hand-written SQL")
    p.add_argument(
        "--sql", action="store_true", help="print the SQL instead of writing a migration"
    )
    p.add_argument("--template", help="file whose contents seed a --custom migration")
    p.add_argument(
        "--record-schema",
        action="store_true",
        help="with --custom: its SQL makes the schema changes, so record them as done",
    )
    renames(p)
    p.set_defaults(func=cmd_generate)

    p = sub.add_parser("migrate", help="apply pending migrations")
    p.add_argument("--lock-timeout", type=float, default=60.0)
    p.add_argument("--dry-run", action="store_true", help="print the SQL, apply nothing")
    p.add_argument("--to", help="apply only up to this migration (exact name or number)")
    p.set_defaults(func=cmd_migrate)

    p = sub.add_parser("reset", help="drop the schema and re-run every migration")
    p.add_argument("--force", action="store_true", help="do not ask (needs --database to confirm)")
    p.add_argument("--database", help="the database name, to confirm a destructive reset")
    p.add_argument("--lock-timeout", type=float, default=60.0)
    p.set_defaults(func=cmd_reset)

    p = sub.add_parser("squash", help="collapse the history into one migration")
    p.add_argument("--name", help="name for the squashed migration")
    p.set_defaults(func=cmd_squash)

    p = sub.add_parser("seed", help="run the seed scripts (seeds/*.sql)")
    p.set_defaults(func=cmd_seed)

    p = sub.add_parser("push", help="sync the schema to the database directly (development)")
    p.add_argument("--force", action="store_true", help="do not ask before applying")
    p.add_argument("--dry-run", action="store_true", help="only print the SQL")
    renames(p)
    p.set_defaults(func=cmd_push)

    p = sub.add_parser("pull", help="write a schema module from an existing database")
    p.add_argument(
        "--out",
        help="file to write (default: your schema module if it does not exist yet, "
        "otherwise pulled_schema.py next to it); a .mizzle file gets the schema language",
    )
    p.add_argument("--force", action="store_true", help="overwrite the output file")
    p.add_argument(
        "--update",
        action="store_true",
        help="the schema is owned by another app: rewrite your schema module and record "
        "the database's changes as a migration that runs nothing",
    )
    p.add_argument("--name", help="name of the recorded migration (with --update)")
    p.set_defaults(func=cmd_pull)

    p = sub.add_parser("check", help="validate the migrations folder")
    p.add_argument("--fix", action="store_true", help="repair journal and prev_id inconsistencies")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("status", help="show which migrations are applied and which are pending")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--check", action="store_true", help="exit 1 when migrations are pending")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("info", help="environment, connectivity, pending count and drift")
    p.set_defaults(func=cmd_info)

    p = sub.add_parser("doctor", help="like info, but exit 1 when something is wrong")
    p.set_defaults(func=cmd_info)

    p = sub.add_parser("drop", help="delete the latest (unapplied) migration")
    p.add_argument("--force", action="store_true", help="drop without checking the database")
    p.set_defaults(func=cmd_drop)

    p = sub.add_parser("typegen", help="write row/insert/update TypedDicts")
    p.add_argument("--out")
    p.set_defaults(func=cmd_typegen)

    p = sub.add_parser("schema", help="write a Python schema module from a .mizzle file")
    p.add_argument("--dialect", choices=("postgresql", "sqlite", "mysql"))
    p.add_argument("file", help="the .mizzle file")
    p.add_argument("--out", help="where to write it (default: the same name, .py)")
    p.set_defaults(func=cmd_schema)

    p = sub.add_parser("format", help="format .mizzle files")
    p.add_argument("--dialect", choices=("postgresql", "sqlite", "mysql"))
    p.add_argument("files", nargs="+", help="the .mizzle files; - reads stdin, writes stdout")
    p.add_argument("--check", action="store_true", help="change nothing; exit 1 if one would")
    p.set_defaults(func=cmd_format)

    p = sub.add_parser("lsp", help="run the .mizzle language server (an editor starts it)")
    p.set_defaults(func=cmd_lsp)

    p = sub.add_parser("studio", help="browse and edit data in the browser")
    p.add_argument("--port", type=int, default=4983)
    p.add_argument("--host", default="127.0.0.1", help="interface to bind (default: 127.0.0.1)")
    p.add_argument("--read-only", action="store_true")
    p.add_argument("--no-open", action="store_true", help="do not open a browser")
    p.add_argument(
        "--auth",
        metavar="USER:PASSWORD",
        help="also require HTTP Basic auth (needed to bind a non-loopback host)",
    )
    p.add_argument(
        "--token",
        help="bearer token (default: a random one, or $MIZZLE_STUDIO_TOKEN)",
    )
    p.add_argument(
        "--download-ui",
        action="store_true",
        help="download and verify the Studio UI, then exit (prefetch for offline use)",
    )
    p.add_argument(
        "--ui-path",
        help="folder with a built Studio UI (offline use; default: download on first run)",
    )
    p.set_defaults(func=cmd_studio)
    return parser


def _sqlite_reason(exc: BaseException | None) -> str:
    """What SQLite said, which DatabaseError leaves out: a trigger's own message may hold
    data. The CLI binds no values, and its user runs the SQL."""
    import sqlite3

    message, seen = str(exc), set[int]()
    while exc is not None and id(exc) not in seen:  # an error can be its own cause
        seen.add(id(exc))
        if isinstance(exc, DatabaseError) and isinstance(exc.original, sqlite3.Error):
            reason = str(exc.original)
            return "" if reason in message else f"\nSQLite: {reason}"
        exc = exc.__cause__
    return ""


def _shortened(message: str) -> str:
    """An error holds the statement that failed, and that can be megabytes of data."""
    if len(message) <= 5000:
        return message
    return (
        f"{message[:4000]}\n... ({len(message) - 4500} characters left out) ...\n{message[-500:]}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    # argparse sets these attributes dynamically; _parser defines them to match Args.
    args = cast(Args, cast(object, _parser().parse_args(argv)))
    try:
        if args.command == "init":  # runs before any config exists
            return cmd_init(args)
        if args.command == "schema":  # needs no config either
            return cmd_schema(args)
        if args.command == "format":
            return cmd_format(args)
        if args.command == "lsp":
            return cmd_lsp(args)
        config = load_config(args.config)
        return args.func(config, args)
    except (MizzleError, OSError) as exc:  # OSError: missing --config, unwritable --out (K10)
        print(f"error: {_shortened(str(exc))}{_sqlite_reason(exc)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
