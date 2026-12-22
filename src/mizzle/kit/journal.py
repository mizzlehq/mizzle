"""The migrations folder: one sub-folder per migration plus ``meta/journal.json``.

migrations/
  0001_create_users/migration.sql
  0001_create_users/snapshot.json
  meta/journal.json
"""

from __future__ import annotations

import codecs
import datetime
import hashlib
import json
import re
import shutil
import tempfile
import types
import typing
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import NotRequired, TypedDict, cast

from mizzle.core.errors import MigrationError
from mizzle.core.snapshot import SNAPSHOT_VERSION, Snapshot, empty_snapshot
from mizzle.core.steps import Statement
from mizzle.kit.sqltext import (
    first_token,
    split_statements,
    standalone_comments,
    transaction_control,
)

CUSTOM_HEADER = "-- Custom migration. Separate statements with: -- mizzle:breakpoint\n"
BREAKPOINT = "-- mizzle:breakpoint"
NO_TRANSACTION = "-- mizzle:no-transaction"
# A baseline from `pull`: run only on a database that does not have its objects yet (K7).
BASELINE = "-- mizzle:baseline"
# A record from `pull --update`: run only on a database migrate builds from the start (M3).
PULLED = "-- mizzle:pulled"
# How an older mizzle began one, with every statement commented out.
_PULLED_COMMENTED = "-- Pulled from the database: another app already applied these changes."
JOURNAL_VERSION = 1
_INDEX = re.compile(r"^(\d+)_")
_FOLDER = re.compile(r"\d+_[\w-]+")


class JournalEntry(TypedDict):
    index: int
    name: str
    hash: str
    created_at: str
    # A hand-written (or templated) migration: its SQL is expected to change after generate.
    custom: NotRequired[bool]
    # A squashed migration: the names it replaces, so a database that applied them already
    # treats this migration as applied instead of failing "missing on disk".
    supersedes: NotRequired[list[str]]


class Journal(TypedDict):
    version: int
    dialect: str
    entries: list[JournalEntry]


def format_sql(statements: list[Statement], header: str = "") -> str:
    chunks = [
        (f"{NO_TRANSACTION}\n" if not s.transactional else "") + s.sql.rstrip().rstrip(";") + ";"
        for s in statements
    ]
    return header + f"\n{BREAKPOINT}\n".join(chunks) + "\n"


def comment(text: str) -> str:
    """``-- text`` on one line: a name with a newline (or another control character) ended
    the comment, and the rest of it ran as SQL (K8-5). Such characters are escaped (\\n)."""
    return "-- " + "".join(
        c if c.isprintable() else c.encode("unicode_escape").decode() for c in text
    )


def decode_sql(data: bytes, path: Path) -> str:
    try:
        text = data.decode("utf-8-sig").replace("\r\n", "\n")  # a BOM is not SQL
    except UnicodeDecodeError:
        raise MigrationError(f"{path}: SQL must be UTF-8") from None
    if "\0" in text:
        raise MigrationError(f"{path}: SQL cannot contain NUL")
    return text


def parse_sql(text: str, dialect: str = "postgresql") -> list[Statement]:
    statements: list[Statement] = []
    start, transactional = 0, True

    def nothing(chunk: str) -> bool:
        """Only comments and semicolons. The x is what is left then: an unterminated comment
        swallows it, and is an error for the server to report."""
        return [s[first_token(s) :] for s in split_statements(f"{chunk}\nx")] == ["x"]

    # A directive inside a stored literal must never change transaction boundaries (B31).
    comments, empty = standalone_comments, nothing
    if dialect == "sqlite":
        from mizzle.dialects.sqlite.introspect import standalone_comments as sqlite_comments
        from mizzle.dialects.sqlite.migrations import split_sql

        def nothing_sqlite(chunk: str) -> bool:
            return not split_sql(chunk)

        comments, empty = sqlite_comments, nothing_sqlite
    elif dialect == "mysql":
        from mizzle.dialects.mysql.text import standalone_comments as mysql_comments

        comments = mysql_comments

    def append(chunk: str) -> None:
        if dialect == "mysql":  # it takes one statement at a time
            from mizzle.dialects.mysql.text import split_sql

            statements.extend(map(Statement, split_sql(chunk)))
        elif not empty(chunk):
            statements.append(Statement(chunk.strip(), transactional))

    for left, right in comments(text):
        marker = text[left:right].strip()
        if marker == BREAKPOINT:
            append(text[start:left])
            start, transactional = right, True
        elif marker == NO_TRANSACTION:
            transactional = False
    append(text[start:])
    if dialect == "sqlite" and any(not s.transactional for s in statements):
        raise MigrationError("SQLite migrations must be transactional")
    return statements


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:50] or "migration"


@dataclass(frozen=True)
class Migration:
    index: int
    name: str  # folder name, e.g. "0001_create_users"; also the id stored in the database
    path: Path
    custom: bool = False  # a hand-written migration may be edited after generate
    supersedes: tuple[str, ...] = ()  # names of the migrations a squash replaced

    @property
    def sql_path(self) -> Path:
        return self.path / "migration.sql"

    @property
    def snapshot_path(self) -> Path:
        return self.path / "snapshot.json"

    def sql(self) -> str:
        # LF line endings, as hash() reads them: a CRLF checkout must not put \r into
        # function bodies (K4-7).
        return decode_sql(self._read(self.sql_path), self.sql_path)

    def hash(self) -> str:
        # A CRLF checkout hashes as the LF file did, so it does not look edited (K12). Nor
        # does a file an editor gave a BOM.
        data = self._read(self.sql_path).removeprefix(codecs.BOM_UTF8)
        return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()

    def matches(self, digest: str) -> bool:
        """Whether a stored hash is this file's: the LF hash, or the raw-bytes hash an older
        mizzle stored for a CRLF file (K4-16)."""
        return (
            digest == self.hash() or digest == hashlib.sha256(self._read(self.sql_path)).hexdigest()
        )

    def statements(self, dialect: str = "postgresql") -> list[Statement]:
        return parse_sql(self.sql(), dialect)

    def pulled(self) -> bool:
        """Whether this is a record of changes another app applied (``pull --update``)."""
        return self.sql().startswith((PULLED, _PULLED_COMMENTED))

    def commented_out(self) -> bool:
        """Whether this is an older mizzle's record, which cannot build anything (M2, M3)."""
        return self.sql().startswith(_PULLED_COMMENTED) and not self.statements()

    def transaction_control(self, dialect: str = "postgresql") -> str | None:
        """The first COMMIT, BEGIN... in the migration. Each statement is read on its own:
        a breakpoint ends one even without a ';' before it (K4-17)."""
        if dialect == "sqlite":
            from mizzle.dialects.sqlite.migrations import forbidden_command, split_sql

            return next(
                (
                    w
                    for s in self.statements(dialect)
                    for sql in split_sql(s.sql)
                    if (w := forbidden_command(sql))
                ),
                None,
            )
        find: Callable[[str], str | None] = transaction_control
        if dialect == "mysql":
            from mizzle.dialects.mysql.text import transaction_control as mysql_control

            find = mysql_control
        return next((w for s in self.statements(dialect) if (w := find(s.sql))), None)

    def snapshot(self, dialect: str | None = None) -> Snapshot:
        return self.read_snapshot(dialect)[0]

    def read_snapshot(self, dialect: str | None) -> tuple[Snapshot, JournalEntry | None]:
        """Keep journal recovery data out of the schema used by diff and generate."""
        path = self.snapshot_path
        raw = load_json(path, self._read(path))
        if not _matches_json(raw, Snapshot):
            raise MigrationError(f"{path}: malformed snapshot, restore it from version control")
        data = cast(dict[str, object], raw)
        saved = _parse_entry(data.pop("_migration"), path) if "_migration" in data else None
        snapshot = cast(Snapshot, raw)
        if snapshot["version"] != SNAPSHOT_VERSION or not snapshot["id"]:
            raise MigrationError(f"{path}: invalid snapshot id or unsupported version")
        if dialect is not None and snapshot["dialect"] != dialect:
            raise MigrationError(f"{path} is for dialect {snapshot['dialect']!r}, not {dialect!r}")
        return snapshot, saved

    def _read(self, path: Path) -> bytes:
        try:
            return path.read_bytes()
        except FileNotFoundError:  # a MigrationError, not a traceback (B61)
            raise MigrationError(
                f"{self.name}/{path.name} is missing; restore it from version control"
            ) from None


@cache
def _fields(kind: type) -> dict[str, object]:
    # With postponed annotations __required_keys__ includes NotRequired fields.
    return cast(dict[str, object], typing.get_type_hints(kind, include_extras=True))


def _matches_json(value: object, kind: object) -> bool:
    """Check the JSON types used by Snapshot and JournalEntry, including nested objects.
    Extra keys are allowed for backwards-compatible additions to the file format.
    """
    if typing.is_typeddict(kind):
        if not isinstance(value, dict):
            return False
        obj = cast(dict[str, object], value)
        for key, hint in _fields(kind).items():
            if typing.get_origin(hint) is NotRequired:
                if key not in obj:
                    continue
                hint = cast(object, typing.get_args(hint)[0])
            if key not in obj or not _matches_json(obj[key], hint):
                return False
        return True
    origin = typing.get_origin(kind)
    args = cast(tuple[object, ...], typing.get_args(kind))
    if origin is dict:
        return isinstance(value, dict) and all(
            _matches_json(v, args[1]) for v in cast(dict[str, object], value).values()
        )
    if origin is list:
        return isinstance(value, list) and all(
            _matches_json(v, args[0]) for v in cast(list[object], value)
        )
    if origin is types.UnionType:
        return any(_matches_json(value, arg) for arg in args)
    if origin is typing.Literal:
        return value in args
    return kind is type(value)


def _parse_entry(raw: object, source: Path) -> JournalEntry:
    if _matches_json(raw, JournalEntry):
        entry = cast(JournalEntry, raw)
        name = entry["name"]
        # Squash and drop delete this folder, so it must be a plain name under migrations/.
        if (
            len(name) <= 255
            and _FOLDER.fullmatch(name)
            and int(name.partition("_")[0]) == entry["index"]
        ):
            return entry
    raise MigrationError(f"{source}: malformed journal entry {raw!r}")


def load_json(path: Path, data: bytes) -> object:
    """JSON from a migrations file; a broken one (a merge conflict left in it) is a clean
    MigrationError naming the file, not a traceback (C27)."""
    try:
        return cast(object, json.loads(data))
    except (ValueError, RecursionError) as exc:
        raise MigrationError(
            f"{path} is not valid JSON ({exc}); fix it (look for merge conflict markers)"
        ) from None


def _write_snapshot(path: Path, snapshot: Snapshot, entry: JournalEntry) -> None:
    data = {**snapshot, "_migration": entry}
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _schema(snapshot: Snapshot) -> dict[str, object]:
    """A snapshot without its identity: what the schema is, not where it sits."""
    return {k: v for k, v in snapshot.items() if k not in ("id", "prev_id")}


def _hand_written_folder(
    snapshot: Snapshot, snapshots: Mapping[str, Snapshot], empty: Snapshot
) -> bool:
    """Recognize legacy custom migrations that kept their parent's schema.
    An unknown parent also counts as hand-written so squash preserves the SQL."""
    claimed = snapshot["prev_id"]
    parent = snapshots.get(claimed) if claimed is not None else empty
    return parent is None or _schema(parent) == _schema(snapshot)


class MigrationsDir:
    root: Path
    dialect: str

    def __init__(self, root: Path, dialect: str) -> None:
        self.root = root
        self.dialect = dialect

    @property
    def journal_path(self) -> Path:
        return self.root / "meta" / "journal.json"

    def journal(self) -> Journal:
        if not self.journal_path.exists():
            return Journal(version=JOURNAL_VERSION, dialect=self.dialect, entries=[])
        raw = load_json(self.journal_path, self.journal_path.read_bytes())
        if not isinstance(raw, dict):
            raise MigrationError(f"{self.journal_path}: expected a JSON object")
        data = cast(dict[str, object], raw)  # JSON object: string keys
        dialect = data.get("dialect")
        if dialect != self.dialect:
            raise MigrationError(
                f"{self.journal_path} is for dialect {dialect!r}, not {self.dialect!r}"
            )
        version, entries = data.get("version"), data.get("entries")
        if type(version) is not int or version != JOURNAL_VERSION:
            raise MigrationError(f"{self.journal_path}: unsupported journal version {version!r}")
        if not isinstance(entries, list):
            raise MigrationError(f"{self.journal_path}: expected a list of entries")
        parsed = [_parse_entry(e, self.journal_path) for e in cast(list[object], entries)]
        if len({e["index"] for e in parsed}) != len(parsed):
            raise MigrationError(f"{self.journal_path}: duplicate migration number")
        return Journal(version=version, dialect=self.dialect, entries=parsed)

    def _save_journal(self, journal: Journal) -> None:
        self.journal_path.parent.mkdir(parents=True, exist_ok=True)
        # A short write (e.g. disk full) must not truncate the existing journal.
        with tempfile.TemporaryDirectory(
            dir=self.journal_path.parent, ignore_cleanup_errors=True
        ) as tmp:
            staged = Path(tmp) / "journal.json"
            staged.write_text(json.dumps(journal, indent=2) + "\n", encoding="utf-8")
            staged.replace(self.journal_path)

    def _publish(self, journal: Journal, removed: list[JournalEntry]) -> None:
        """Retire folders only after their replacement journal has been written."""
        if not removed:
            self._save_journal(journal)
            return
        # Keep the old folders on the same filesystem for reversible renames.
        # Never auto-delete this backup if restoring a folder itself fails.
        backup = Path(tempfile.mkdtemp(prefix=".mizzle-old-", dir=self.root))
        try:
            for entry in removed:
                folder = self.root / entry["name"]
                if not folder.is_dir() or folder.is_symlink():
                    raise MigrationError(f"expected a migration folder at {folder}")
                folder.rename(backup / folder.name)
            self._save_journal(journal)
        except BaseException:
            for folder in backup.iterdir():
                folder.rename(self.root / folder.name)
            backup.rmdir()
            raise
        shutil.rmtree(backup, ignore_errors=True)

    def migrations(self, *, unlisted_ok: bool = False) -> list[Migration]:
        # (K5) a folder merged without its journal entry was skipped silently.
        if not unlisted_ok and (unlisted := self.unlisted()):
            raise MigrationError(
                f"{', '.join(unlisted)} is not in the journal; run `mizzle check --fix` "
                "(or remove the folder)"
            )
        return [
            Migration(
                e["index"],
                e["name"],
                self.root / e["name"],
                bool(e.get("custom")),
                tuple(e.get("supersedes", ())),
            )
            for e in self.journal()["entries"]
        ]

    def latest_snapshot(self) -> Snapshot:
        migrations = self.migrations()
        return migrations[-1].snapshot(self.dialect) if migrations else empty_snapshot(self.dialect)

    def write(
        self,
        name: str,
        statements: list[Statement],
        snapshot: Snapshot,
        header: str = "",
        custom: bool = False,
        supersedes: Sequence[str] = (),
    ) -> Migration:
        if self.dialect == "sqlite":
            from mizzle.dialects.sqlite.introspect import loses_carriage_return

            if lost := next((s.sql for s in statements if loses_carriage_return(s.sql)), None):
                raise MigrationError(
                    "a migration file cannot hold a carriage return and a newline in a string: "
                    "write them as char(13, 10), as in sql(\"('a' || char(13, 10) || 'b')\")\n"
                    f"SQL: {lost}"
                )
        journal = self.journal()
        removed: list[JournalEntry] = []
        if supersedes:
            # Squash builds its replacement before retiring the old history.
            removed = journal["entries"]
            if any(entry["name"] not in supersedes for entry in removed):
                raise MigrationError("migration history changed during squash, retry")
            journal["entries"] = []
        index = journal["entries"][-1]["index"] + 1 if journal["entries"] else 1
        # A name a squash replaced may be applied somewhere: reused, it read as applied (F11).
        taken = {old for e in journal["entries"] for old in e.get("supersedes", ())}
        base = slug = slugify(name)
        n = 1
        while f"{index:04d}_{slug}" in taken:
            n += 1
            slug = f"{base}_{n}"
        folder = f"{index:04d}_{slug}"
        migration = Migration(index, folder, self.root / folder, custom, tuple(supersedes))
        migration.path.mkdir(parents=True, exist_ok=False)
        try:
            migration.sql_path.write_text(format_sql(statements, header), encoding="utf-8")
            entry = JournalEntry(
                index=index,
                name=folder,
                hash=migration.hash(),
                created_at=datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
            )
            if custom:
                entry["custom"] = True
            if supersedes:
                entry["supersedes"] = list(supersedes)
            # A merged branch can lose just the journal entry. The schema alone cannot
            # distinguish --custom --record-schema, edits, or a squashed history.
            _write_snapshot(migration.snapshot_path, snapshot, entry)
            journal["entries"].append(entry)
            self._publish(journal, removed)
        except BaseException:
            # mkdir above succeeded, so only this new migration is ours.
            shutil.rmtree(migration.path, ignore_errors=True)
            raise
        return migration

    def drop_latest(self) -> Migration:
        journal = self.journal()
        if not journal["entries"]:
            raise MigrationError("there are no migrations to drop")
        entry = journal["entries"].pop()
        migration = Migration(
            entry["index"], entry["name"], self.root / entry["name"], bool(entry.get("custom"))
        )
        self._publish(journal, [entry])
        return migration

    def unlisted(self) -> list[str]:
        """Migration folders on disk that the journal does not list (a branch merged in)."""
        if not self.root.exists():
            return []
        listed = {e["name"] for e in self.journal()["entries"]}
        return sorted(
            p.name
            for p in self.root.iterdir()
            # Only migration-named folders: .cache or __pycache__ is not one (K4-11).
            if p.is_dir() and _INDEX.match(p.name) and p.name not in listed
        )

    def clear(self) -> None:
        """Remove the journal's migration folders and empty the journal. A folder the
        journal does not list is left alone: it may hold SQL nothing else has (B54)."""
        empty = Journal(version=JOURNAL_VERSION, dialect=self.dialect, entries=[])
        self._publish(empty, self.journal()["entries"])

    def repair(self) -> list[str]:
        """Reconcile the journal with the folders on disk: add folders it is missing, drop
        entries whose folder is gone and re-link the ``prev_id`` chain. Returns the fixes
        applied (empty when nothing changed).

        It never replaces an entry with a different folder that reuses its number: that
        branch is ambiguous and refusing keeps an applied migration from being swapped out.
        It never refreshes a recorded hash, so ``check`` keeps reporting SQL edited after
        generate. It re-links a snapshot only when the parent it was generated on has the
        same schema as the migration before it; otherwise the snapshot is stale (another
        branch) and the migration must be generated again.
        """
        if not self.root.exists():
            return []
        journal = self.journal()
        known = {e["index"]: e for e in journal["entries"]}
        on_disk: dict[int, list[str]] = {}
        for folder in sorted(p for p in self.root.iterdir() if p.is_dir() and p.name != "meta"):
            match = _INDEX.match(folder.name)
            if match is not None:
                if _FOLDER.fullmatch(folder.name) is None:  # the journal cannot hold it (F16)
                    raise MigrationError(
                        f"{folder.name} is not a valid migration folder name (a number, '_', "
                        "then letters, digits, '_' or '-'); rename it before --fix"
                    )
                on_disk.setdefault(int(match.group(1)), []).append(folder.name)
        for index, names in sorted(on_disk.items()):
            if len(names) > 1:
                raise MigrationError(
                    f"two migrations share number {index:04d}: {', '.join(names)}; "
                    "rename one of them before --fix"
                )
        snapshots: dict[str, Snapshot] = {}
        by_name: dict[str, Snapshot] = {}
        recovery: dict[str, JournalEntry] = {}
        for index, names in on_disk.items():
            name = names[0]
            migration = Migration(index, name, self.root / name)
            if migration.snapshot_path.exists():
                snap, saved = migration.read_snapshot(self.dialect)
                if snap["id"] in snapshots:
                    raise MigrationError(f"{migration.snapshot_path}: duplicate snapshot id")
                snapshots[snap["id"]] = by_name[name] = snap
                if saved is not None:
                    recovery[name] = saved
        empty = empty_snapshot(self.dialect)
        no_snapshot: list[str] = []  # folders whose snapshot.json is gone
        fixes: list[str] = []
        entries: list[JournalEntry] = []
        relinked: list[tuple[Migration, Snapshot, JournalEntry]] = []
        prev_id: str | None = None
        prev_name = "the empty schema"
        for index in sorted(on_disk):
            name = on_disk[index][0]
            migration = Migration(index, name, self.root / name)
            old = known.get(index)
            if old is not None and old["name"] != name:
                raise MigrationError(
                    f"journal entry {index:04d} is {old['name']!r} but the folder is {name!r}; "
                    "refusing to rewrite an entry that may be applied"
                )
            if not migration.snapshot_path.exists():
                no_snapshot.append(name)
            if not migration.sql_path.exists() or not migration.snapshot_path.exists():
                # Do not remove the entry: `check` reports the missing file, and dropping it
                # here would silently re-link the chain and hide a migration that may be
                # applied. Keep what the journal already knows.
                if old is not None:
                    entries.append(old)
                    fixes.append(f"{name}: left as is; migration.sql or snapshot.json is missing")
                    if migration.snapshot_path.exists():
                        prev_id, prev_name = by_name[name]["id"], name
                else:
                    fixes.append(f"{name}: ignored; migration.sql or snapshot.json is missing")
                continue  # `check` reports the missing file as an error
            snapshot = by_name[name]
            saved = old if old is not None else recovery.get(name)
            if saved is not None:
                # A merged folder may have been renumbered. Keep its original SQL hash.
                entry = saved.copy()
                entry["index"], entry["name"] = index, name
            else:
                created = datetime.datetime.fromtimestamp(
                    migration.path.stat().st_mtime, datetime.UTC
                ).isoformat(timespec="seconds")
                entry = JournalEntry(
                    index=index, name=name, hash=migration.hash(), created_at=created
                )
                # Legacy snapshots have no recovery metadata (B53).
                if _hand_written_folder(snapshot, snapshots, empty) or migration.sql().startswith(
                    CUSTOM_HEADER
                ):
                    entry["custom"] = True
            if old is None:
                suffix = " as a custom migration" if entry.get("custom") else ""
                fixes.append(f"{name}: added to the journal{suffix}")
            entries.append(entry)
            if (claimed := snapshot["prev_id"]) != prev_id:
                parent = snapshots.get(claimed) if claimed is not None else empty
                expected = snapshots[prev_id] if prev_id is not None else empty
                if parent is None and no_snapshot:
                    # The parent is unknown because a snapshot file is gone, not because of a
                    # branch: deleting this migration would be the wrong fix (B58).
                    raise MigrationError(
                        f"snapshot.json is missing in {', '.join(no_snapshot)}, so the chain "
                        f"before {name} cannot be checked; restore it from version control "
                        "and run `mizzle check --fix` again"
                    )
                if parent is None or _schema(parent) != _schema(expected):
                    raise MigrationError(
                        f"{name} was generated on top of another migration than {prev_name} "
                        "(two branches?), so its snapshot lacks the changes before it and the "
                        f"next generate would repeat them. Delete {name} and run `mizzle "
                        "generate` again on the merged history (keep any SQL you wrote by hand)"
                    )
                snapshot["prev_id"] = prev_id
                relinked.append((migration, snapshot, entry))
                fixes.append(f"{name}: prev_id re-linked")
            prev_id, prev_name = snapshot["id"], name
        for index, old in known.items():
            if index not in on_disk:
                fixes.append(f"{old['name']}: dropped from the journal (folder is gone)")
        journal["entries"] = entries
        if relinked:
            self._save_relinks(journal, relinked)
        elif fixes:
            self._save_journal(journal)
        return fixes

    def _save_relinks(
        self, journal: Journal, relinked: list[tuple[Migration, Snapshot, JournalEntry]]
    ) -> None:
        """Keep byte-for-byte backups until every snapshot and the journal are published."""
        backup = Path(tempfile.mkdtemp(prefix=".mizzle-repair-", dir=self.root))
        replaced: list[tuple[Path, Path]] = []
        try:
            staged = backup / "snapshot.json"
            for migration, snapshot, entry in relinked:
                original = backup / str(migration.index)
                path = migration.snapshot_path
                _write_snapshot(staged, snapshot, entry)
                shutil.copy2(path, original)
                staged.replace(path)
                replaced.append((original, path))
            self._save_journal(journal)
        except BaseException:
            for original, path in replaced:
                original.replace(path)
            shutil.rmtree(backup, ignore_errors=True)
            raise
        shutil.rmtree(backup, ignore_errors=True)
