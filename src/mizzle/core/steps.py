"""Database-neutral migration steps, produced by the diff and rendered to SQL by a dialect."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, override

from mizzle.core.snapshot import (
    CheckSnap,
    ColumnSnap,
    EnumSnap,
    ForeignKeySnap,
    GeneratedSnap,
    IdentitySnap,
    IndexSnap,
    PolicySnap,
    PrimaryKeySnap,
    RoleSnap,
    TableSnap,
    UniqueSnap,
    ViewSnap,
)

type ConstraintKind = Literal["primary_key", "unique", "check", "foreign_key"]

_TEXT = ("text", "character varying")
_INTS = ("smallint", "integer", "bigint")
_SIZED = re.compile(r"(character varying|character|numeric)(?:\((\d+)(?:,(\d+))?\))?")


def widens(old: str, new: str) -> bool:
    """Whether every value of type ``old`` fits ``new`` unchanged (types as normalized in
    snapshots: ``character varying(40)``, ``numeric(10,2)``)."""
    if old.endswith("[]") and new.endswith("[]"):
        return widens(old[:-2], new[:-2])
    if new == "text":  # every value as its exact text
        return old in (*_TEXT, *_INTS, "boolean", "uuid") or old.startswith(
            ("character varying(", "character(", "numeric")
        )
    if old in _INTS and new in _INTS:
        return _INTS.index(old) <= _INTS.index(new)
    if (old in _INTS and new == "numeric") or (old, new) == ("real", "double precision"):
        return True
    a, b = _SIZED.fullmatch(old), _SIZED.fullmatch(new)
    if a is None or b is None or a.group(1) != b.group(1):
        return False
    # ``character`` without a length is ``character(1)``; only ``character varying`` and
    # ``numeric`` are unbounded when no length is written.
    if a.group(1) == "character":
        return int(b.group(2) or 1) >= int(a.group(2) or 1)
    if b.group(2) is None:  # unbounded
        return True
    if a.group(2) is None:
        return False
    scale_a, scale_b = int(a.group(3) or 0), int(b.group(3) or 0)
    # numeric(p, s): as many digits before the point, and the same scale (no rounding)
    return scale_a == scale_b and int(b.group(2)) >= int(a.group(2))


def _keeps_storage(old: str, new: str) -> bool:
    """Whether ALTER COLUMN TYPE keeps the stored values as they are, so PostgreSQL does not
    rewrite the table: a longer (or unbounded) varchar or text, or numeric with more digits.
    An array always rewrites (varchar(9)[] to text[] does, on PostgreSQL 18)."""
    if old in ("text", "character varying") and new in ("text", "character varying"):
        return True

    def family(t: str) -> str | None:
        if t == "text" or t.startswith("character varying"):
            return "text"
        return "numeric" if t.startswith("numeric") else None

    return family(old) is not None and family(old) == family(new) and widens(old, new)


# A default PostgreSQL computes for each row: ADD COLUMN then writes every row.
_VOLATILE = re.compile(
    r"\b(gen_random_uuid|uuid_generate_v\w*|uuidv[47]|random|nextval|clock_timestamp|timeofday)"
    r"\s*\(",
    re.IGNORECASE,
)
_SERIAL = ("smallserial", "serial", "bigserial")
_REWRITE = "rewrites the table while it blocks reads and writes"
_SCAN_ALL = "checks every row while it blocks reads and writes"
_SCAN_WRITES = "checks every row while it blocks writes"
_VALIDATE_LATER = "add it with not_valid=True, and remove not_valid=True in a later migration"
_INDEX_ALL = "builds an index while it blocks reads and writes"


@dataclass(frozen=True)
class Step:
    @property
    def data_loss(self) -> bool:
        """Whether the step can lose data (the CLI asks for --allow-data-loss)."""
        return False

    @property
    def lock_hint(self) -> str | None:
        """Why the step holds a PostgreSQL lock for as long as the table is big (``generate``
        warns when the table exists already, not on SQLite), or None."""
        return None

    def describe(self) -> str:
        return type(self).__name__


@dataclass(frozen=True)
class CreateSchema(Step):
    name: str

    @override
    def describe(self) -> str:
        return f"create schema {self.name}"


@dataclass(frozen=True)
class CreateEnum(Step):
    enum: EnumSnap

    @override
    def describe(self) -> str:
        return f"create enum {self.enum['name']}"


@dataclass(frozen=True)
class AddEnumValue(Step):
    schema: str
    name: str
    value: str
    after: str | None = None
    before: str | None = None

    @override
    def describe(self) -> str:
        return f"add value {self.value!r} to enum {self.name}"


@dataclass(frozen=True)
class RenameEnum(Step):
    """Move a dropped enum out of the way of a table or view that takes its name; the
    renamed type is dropped at the end."""

    schema: str
    name: str
    new: str

    @override
    def describe(self) -> str:
        return f"rename enum {self.name} to {self.new}"


@dataclass(frozen=True)
class RenameEnumValue(Step):
    schema: str
    name: str
    old: str
    new: str

    @override
    def describe(self) -> str:
        return f"rename value {self.old!r} of enum {self.name} to {self.new!r}"


@dataclass(frozen=True)
class ReplaceEnum(Step):
    """Values removed or reordered: the type is renamed to ``old_name`` and created again
    with the new values. Columns of it are converted (a row holding a removed value fails
    the migration), and the old type is dropped at the end."""

    enum: EnumSnap
    old_name: str
    removed: tuple[str, ...] = ()

    @property
    @override
    def data_loss(self) -> bool:
        return bool(self.removed)

    @override
    def describe(self) -> str:
        if self.removed:
            gone = ", ".join(repr(v) for v in self.removed)
            return f"remove values {gone} from enum {self.enum['name']}"
        return f"reorder the values of enum {self.enum['name']}"


@dataclass(frozen=True)
class DropEnum(Step):
    schema: str
    name: str

    @override
    def describe(self) -> str:
        return f"drop enum {self.name}"


@dataclass(frozen=True)
class CreateTable(Step):
    """Columns, primary key, uniques and checks. Indexes and foreign keys are separate steps."""

    table: TableSnap

    @override
    def describe(self) -> str:
        return f"create table {self.table['name']}"


@dataclass(frozen=True)
class DropTable(Step):
    schema: str
    name: str

    @property
    @override
    def data_loss(self) -> bool:
        return True

    @override
    def describe(self) -> str:
        return f"drop table {self.name}"


@dataclass(frozen=True)
class RenameTable(Step):
    schema: str
    old: str
    new: str

    @override
    def describe(self) -> str:
        return f"rename table {self.old} to {self.new}"


@dataclass(frozen=True)
class SetTableSchema(Step):
    """Move a table to another schema (its indexes, constraints and sequences go along)."""

    schema: str
    name: str
    new_schema: str

    @override
    def describe(self) -> str:
        return f"move table {self.name} from schema {self.schema} to {self.new_schema}"


@dataclass(frozen=True)
class AddColumn(Step):
    schema: str
    table: str
    column: ColumnSnap
    not_null_name: str | None = None  # when PostgreSQL's own is taken

    @property
    @override
    def lock_hint(self) -> str | None:
        c = self.column
        # A serial column fills every row from its sequence (G19).
        if "identity" in c or c.get("generated", {}).get("stored") or c["type"] in _SERIAL:
            return _REWRITE
        default = c["default"]
        return _REWRITE if default is not None and _VOLATILE.search(default) else None

    @override
    def describe(self) -> str:
        return f"add column {self.table}.{self.column['name']}"


@dataclass(frozen=True)
class DropColumn(Step):
    schema: str
    table: str
    name: str
    # Dropped to be added again (made generated...): refused at migrate time when objects
    # mizzle does not manage hang on it (K6-7).
    rebuilt: bool = False
    # Generated before and after: its values are computed again, so nothing is lost.
    computed: bool = False

    @property
    @override
    def data_loss(self) -> bool:
        return not self.computed

    @override
    def describe(self) -> str:
        return f"drop column {self.table}.{self.name}"


@dataclass(frozen=True)
class RenameColumn(Step):
    schema: str
    table: str
    old: str
    new: str

    @override
    def describe(self) -> str:
        return f"rename column {self.table}.{self.old} to {self.new}"


@dataclass(frozen=True)
class AlterColumnType(Step):
    schema: str
    table: str
    column: str
    old_type: str
    new_type: str
    generated: bool = False  # a generated column: recomputed, so no USING cast
    collation: str | None = None  # keep the column's COLLATE across the type change
    # Cast through text: there is no direct cast from an enum to another type (C23).
    via_text: bool = False
    # The column of an enum created again (ReplaceEnum): that step reports the change.
    enum_replaced: bool = False

    @property
    @override
    def data_loss(self) -> bool:
        """Casts can fail, round or truncate; widening (varchar(40) -> text, integer ->
        bigint...) keeps every value."""
        return not self.enum_replaced and not widens(self.old_type, self.new_type)

    @property
    @override
    def lock_hint(self) -> str | None:
        return None if _keeps_storage(self.old_type, self.new_type) else _REWRITE

    @override
    def describe(self) -> str:
        if self.enum_replaced:
            return f"convert {self.table}.{self.column} to the new {self.new_type}"
        return f"change type of {self.table}.{self.column} from {self.old_type} to {self.new_type}"


@dataclass(frozen=True)
class AlterColumnCollation(Step):
    """Change (or drop) a column's ``COLLATE``. ``sql_type`` is part of the ALTER: PostgreSQL
    spells a collation change as ``ALTER COLUMN c TYPE <type> COLLATE <name>``."""

    schema: str
    table: str
    column: str
    sql_type: str
    collation: str | None  # None: the collation the type uses by default

    @property
    @override
    def lock_hint(self) -> str | None:
        return "rebuilds the column's indexes while it blocks reads and writes"

    @override
    def describe(self) -> str:
        return f"change collation of {self.table}.{self.column} to {self.collation or 'default'}"


@dataclass(frozen=True)
class SetTableComment(Step):
    """``COMMENT ON TABLE``; ``None`` removes the comment."""

    schema: str
    table: str
    comment: str | None

    @override
    def describe(self) -> str:
        what = "comment" if self.comment is not None else "remove comment"
        return f"{what} on table {self.table}"


@dataclass(frozen=True)
class SetColumnComment(Step):
    """``COMMENT ON COLUMN``; ``None`` removes the comment."""

    schema: str
    table: str
    column: str
    comment: str | None

    @override
    def describe(self) -> str:
        what = "comment" if self.comment is not None else "remove comment"
        return f"{what} on {self.table}.{self.column}"


@dataclass(frozen=True)
class SetTableLogged(Step):
    """``ALTER TABLE ... SET LOGGED`` / ``SET UNLOGGED``."""

    schema: str
    table: str
    unlogged: bool

    @property
    @override
    def lock_hint(self) -> str | None:
        return _REWRITE

    @override
    def describe(self) -> str:
        return f"set {self.table} {'unlogged' if self.unlogged else 'logged'}"


@dataclass(frozen=True)
class FreeName(Step):
    """Rename what PostgreSQL named ``name`` by itself, because a later step takes that name:
    the sequence of a serial or identity column, or (with ``table``) a NOT NULL."""

    schema: str
    table: str | None
    name: str

    @override
    def describe(self) -> str:
        return f"free the name {self.name}"


@dataclass(frozen=True)
class AlterTableStorage(Step):
    """Change a table's storage parameters: ``SET (...)`` for the new or changed ones and
    ``RESET (...)`` for the removed ones."""

    schema: str
    table: str
    set_options: dict[str, str]
    reset_options: tuple[str, ...] = ()

    @override
    def describe(self) -> str:
        parts: list[str] = []
        if self.set_options:
            parts.append("set " + ", ".join(f"{k}={v}" for k, v in self.set_options.items()))
        if self.reset_options:
            parts.append("reset " + ", ".join(self.reset_options))
        return f"storage of {self.table}: {'; '.join(parts)}"


@dataclass(frozen=True)
class AlterColumnNullability(Step):
    schema: str
    table: str
    column: str
    not_null: bool

    @property
    @override
    def lock_hint(self) -> str | None:
        if not self.not_null:
            return None
        return f"{_SCAN_ALL}, unless a valid CHECK ({self.column} IS NOT NULL) exists"

    @override
    def describe(self) -> str:
        return f"{'set' if self.not_null else 'drop'} not null on {self.table}.{self.column}"


@dataclass(frozen=True)
class AlterColumnDefault(Step):
    schema: str
    table: str
    column: str
    default: str | None

    @override
    def describe(self) -> str:
        return f"change default of {self.table}.{self.column}"


@dataclass(frozen=True)
class AlterColumnIdentity(Step):
    """Add, drop or change ``GENERATED ... AS IDENTITY`` (``None``: not an identity)."""

    schema: str
    table: str
    column: str
    old: IdentitySnap | None
    new: IdentitySnap | None
    sql_type: str = "integer"  # the column's (for the sequence's default bounds)
    # The column's type before, when this runs ahead of a narrowing type change (H15).
    old_sql_type: str | None = None

    @property
    @override
    def lock_hint(self) -> str | None:
        return _SCAN_ALL if self.old is None and self.new is not None else None

    @override
    def describe(self) -> str:
        what = "add" if self.old is None else "drop" if self.new is None else "change"
        return f"{what} identity on {self.table}.{self.column}"


@dataclass(frozen=True)
class AlterColumnGenerated(Step):
    """Change or drop the expression of a generated column (``None``: a plain column)."""

    schema: str
    table: str
    column: str
    old: GeneratedSnap | None
    new: GeneratedSnap | None
    # The whole new column: servers without SET EXPRESSION (before PostgreSQL 17) add it again.
    definition: ColumnSnap | None = None

    @property
    @override
    def lock_hint(self) -> str | None:
        return _REWRITE if self.new is not None else None

    @override
    def describe(self) -> str:
        what = "add" if self.old is None else "drop" if self.new is None else "change"
        return f"{what} generated expression on {self.table}.{self.column}"


@dataclass(frozen=True)
class AddPrimaryKey(Step):
    schema: str
    table: str
    primary_key: PrimaryKeySnap

    @property
    @override
    def lock_hint(self) -> str | None:
        return _INDEX_ALL

    @override
    def describe(self) -> str:
        return f"add primary key on {self.table}"


@dataclass(frozen=True)
class AddUnique(Step):
    schema: str
    table: str
    unique: UniqueSnap

    @property
    @override
    def lock_hint(self) -> str | None:
        return _INDEX_ALL

    @override
    def describe(self) -> str:
        return f"add unique {self.unique['name']}"


@dataclass(frozen=True)
class AddCheck(Step):
    schema: str
    table: str
    check: CheckSnap

    @property
    @override
    def lock_hint(self) -> str | None:
        return None if self.check.get("not_valid") else f"{_SCAN_ALL}; {_VALIDATE_LATER}"

    @override
    def describe(self) -> str:
        return f"add check {self.check['name']}"


@dataclass(frozen=True)
class AddForeignKey(Step):
    schema: str
    table: str
    foreign_key: ForeignKeySnap

    @property
    @override
    def lock_hint(self) -> str | None:
        if self.foreign_key.get("not_valid"):
            return None
        return f"{_SCAN_WRITES}; {_VALIDATE_LATER}"

    @override
    def describe(self) -> str:
        return f"add foreign key {self.foreign_key['name']}"


@dataclass(frozen=True)
class DropConstraint(Step):
    schema: str
    table: str
    name: str
    kind: ConstraintKind
    if_exists: bool = False  # a UNIQUE that an older CREATE TABLE may have left out

    @override
    def describe(self) -> str:
        return f"drop {self.kind.replace('_', ' ')} {self.name}"


@dataclass(frozen=True)
class ValidateConstraint(Step):
    """``VALIDATE CONSTRAINT``: check the rows of a NOT VALID check or foreign key without
    blocking reads or writes."""

    schema: str
    table: str
    name: str

    @override
    def describe(self) -> str:
        return f"validate constraint {self.name}"


@dataclass(frozen=True)
class RenameConstraint(Step):
    schema: str
    table: str
    old: str
    new: str

    @override
    def describe(self) -> str:
        return f"rename constraint {self.old} to {self.new}"


@dataclass(frozen=True)
class CreateIndex(Step):
    schema: str
    table: str
    index: IndexSnap

    @property
    @override
    def lock_hint(self) -> str | None:
        return (
            "blocks writes while it builds; "
            "CREATE INDEX CONCURRENTLY in a custom migration does not"
        )

    @override
    def describe(self) -> str:
        return f"create index {self.index['name']}"


@dataclass(frozen=True)
class DropIndex(Step):
    schema: str
    name: str

    @override
    def describe(self) -> str:
        return f"drop index {self.name}"


@dataclass(frozen=True)
class RenameIndex(Step):
    schema: str
    old: str
    new: str

    @override
    def describe(self) -> str:
        return f"rename index {self.old} to {self.new}"


@dataclass(frozen=True)
class CreateRole(Step):
    role: RoleSnap

    @override
    def describe(self) -> str:
        return f"create role {self.role['name']}"


@dataclass(frozen=True)
class AlterRole(Step):
    role: RoleSnap

    @override
    def describe(self) -> str:
        return f"change options of role {self.role['name']}"


@dataclass(frozen=True)
class DropRole(Step):
    name: str

    @override
    def describe(self) -> str:
        return f"drop role {self.name}"


@dataclass(frozen=True)
class CreateView(Step):
    view: ViewSnap

    @override
    def describe(self) -> str:
        kind = "materialized view" if self.view["materialized"] else "view"
        return f"create {kind} {self.view['name']}"


@dataclass(frozen=True)
class DropView(Step):
    schema: str
    name: str
    materialized: bool

    @override
    def describe(self) -> str:
        return f"drop {'materialized view' if self.materialized else 'view'} {self.name}"


@dataclass(frozen=True)
class SaveGrants(Step):
    """Remember the privileges, owner and comment of a view about to be dropped and
    created again (they go with the view), for ``RestoreGrants``."""

    schema: str
    name: str

    @override
    def describe(self) -> str:
        return f"keep privileges of {self.name}"


@dataclass(frozen=True)
class RestoreGrants(Step):
    schema: str
    name: str
    materialized: bool

    @override
    def describe(self) -> str:
        return f"restore privileges of {self.name}"


@dataclass(frozen=True)
class SetRowLevelSecurity(Step):
    schema: str
    table: str
    enabled: bool
    force: bool

    @override
    def describe(self) -> str:
        return f"{'enable' if self.enabled else 'disable'} row level security on {self.table}"


@dataclass(frozen=True)
class CreatePolicy(Step):
    schema: str
    table: str
    policy: PolicySnap

    @override
    def describe(self) -> str:
        return f"create policy {self.policy['name']} on {self.table}"


@dataclass(frozen=True)
class AlterPolicy(Step):
    """Change the roles and expressions of a policy (its command and kind stay)."""

    schema: str
    table: str
    policy: PolicySnap

    @override
    def describe(self) -> str:
        return f"change policy {self.policy['name']} on {self.table}"


@dataclass(frozen=True)
class DropPolicy(Step):
    schema: str
    table: str
    name: str

    @override
    def describe(self) -> str:
        return f"drop policy {self.name} on {self.table}"


@dataclass(frozen=True)
class Statement:
    """One SQL statement of a migration. ``transactional=False`` statements must run alone
    (outside a transaction block), e.g. ``ALTER TYPE ... ADD VALUE``."""

    sql: str
    transactional: bool = True
