"""Diff two snapshots into an ordered list of migration steps."""

from __future__ import annotations

import copy
import dataclasses
import heapq
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol, cast

from mizzle.core.errors import MigrationError, SchemaError
from mizzle.core.snapshot import (
    CheckSnap,
    ColumnSnap,
    ForeignKeySnap,
    IndexSnap,
    PolicySnap,
    Snapshot,
    TableSnap,
    ViewSnap,
    constraint_names,
    key,
    keyword_default,
    not_null_name,
    repeated_uniques,
)
from mizzle.core.steps import (
    AddCheck,
    AddColumn,
    AddEnumValue,
    AddForeignKey,
    AddPrimaryKey,
    AddUnique,
    AlterColumnCollation,
    AlterColumnDefault,
    AlterColumnGenerated,
    AlterColumnIdentity,
    AlterColumnNullability,
    AlterColumnType,
    AlterPolicy,
    AlterRole,
    AlterTableStorage,
    ConstraintKind,
    CreateEnum,
    CreateIndex,
    CreatePolicy,
    CreateRole,
    CreateSchema,
    CreateTable,
    CreateView,
    DropColumn,
    DropConstraint,
    DropEnum,
    DropIndex,
    DropPolicy,
    DropRole,
    DropTable,
    DropView,
    FreeName,
    RenameColumn,
    RenameConstraint,
    RenameEnum,
    RenameEnumValue,
    RenameIndex,
    RenameTable,
    ReplaceEnum,
    RestoreGrants,
    SaveGrants,
    SetColumnComment,
    SetRowLevelSecurity,
    SetTableComment,
    SetTableLogged,
    SetTableSchema,
    Step,
    ValidateConstraint,
)
from mizzle.dialects.postgres.compiler import MAX_IDENTIFIER
from mizzle.dialects.postgres.ddl import SERIAL_TYPES, enum_type
from mizzle.kit.sqltext import expression_tokens, relations, selects_star

type RenameKind = Literal["table", "column", "value"]


class RenameResolver(Protocol):
    """Decide which removed names were renamed to which added names.

    ``scope`` is ``"schema"`` for tables and ``"schema.table"`` for columns. Returns
    ``{old: new}``; anything not in the result is a real drop/add. Scope ``"*"`` asks
    whether tables moved to another schema: names are then ``"schema.table"``.
    """

    def __call__(
        self, kind: RenameKind, scope: str, removed: list[str], added: list[str], /
    ) -> dict[str, str]: ...


@dataclass
class StrictRenames:
    """Non-interactive resolver: uses only explicit renames and refuses to guess.

    ``renames`` keys: ``"table_old"`` / ``"schema.table_old"`` for tables and
    ``"table.col_old"`` / ``"schema.table.col_old"`` for columns; values are new names.
    """

    renames: Mapping[str, str] = field(default_factory=dict[str, str])
    default_schema: str = "public"
    # Called for leftovers instead of raising (the CLI asks the user when on a terminal).
    ask: RenameResolver | None = None
    # The renames that matched something; any other was a typo or a stale flag (C20).
    used: set[str] = field(default_factory=set[str])

    def unused(self) -> list[str]:
        return [old for old in self.renames if old not in self.used]

    def _lookup(self, scope: str, old: str) -> str | None:
        if scope == "*":  # a move: "schema.table" names
            keys = [old]
        else:
            full = f"{scope}.{old}"
            prefix = f"{self.default_schema}."
            keys = [full, full.removeprefix(prefix)] if full.startswith(prefix) else [full]
        for k in keys:
            if k in self.renames:
                self.used.add(k)
                return self.renames[k]
        return None

    def __call__(
        self, kind: RenameKind, scope: str, removed: list[str], added: list[str]
    ) -> dict[str, str]:
        result: dict[str, str] = {}
        for old in removed:
            new = self._lookup(scope, old)
            if kind == "table" and scope != "*" and new is not None and "." in new:
                into, _, bare = new.rpartition(".")
                if into != scope:
                    continue  # "schema.table": a move, asked for with scope "*"
                new = bare  # app.posts=app.articles: a rename in its schema (H11-2)
            if new is not None:
                if new not in added:
                    raise MigrationError(
                        f"rename {scope}.{old} -> {new}: {new} is not a new {kind}"
                    )
                result[old] = new
        left_removed = [r for r in removed if r not in result]
        left_added = [a for a in added if a not in result.values()]
        if left_removed and left_added and self.ask is not None:
            return result | self.ask(kind, scope, left_removed, left_added)
        if left_removed and left_added:
            # The key _lookup takes: schema-qualified unless in the default schema (H11-2);
            # a move ("*") names "schema.table" already, and _lookup needs it whole (M2).
            key = left_removed[0]
            if scope != "*":
                key = f"{scope}.{key}".removeprefix(f"{self.default_schema}.")
            raise MigrationError(
                f"{kind}s {left_removed} were removed and {left_added} added in {scope}: "
                f"pass --rename {key}={left_added[0]} if it is a rename, or --no-renames"
            )
        return result


def no_renames(
    _kind: RenameKind, _scope: str, _removed: list[str], _added: list[str], /
) -> dict[str, str]:
    """Treat every removed/added pair as a real drop and create."""
    return {}


@dataclass
class _Plan:
    schemas: list[Step] = field(default_factory=list[Step])
    # ADD VALUE commits on its own (IF NOT EXISTS: it can run again). Before every other
    # step, so nothing that cannot run twice commits ahead of a later failure (G17).
    enum_values: list[Step] = field(default_factory=list[Step])
    enums: list[Step] = field(default_factory=list[Step])
    replaced_types: set[tuple[str, str]] = field(default_factory=set[tuple[str, str]])
    renames: list[Step] = field(default_factory=list[Step])
    drop_policies: list[Step] = field(default_factory=list[Step])
    drop_views: list[Step] = field(default_factory=list[Step])
    drop_fks: list[Step] = field(default_factory=list[Step])
    drop_constraints: list[Step] = field(default_factory=list[Step])
    drop_indexes: list[Step] = field(default_factory=list[Step])
    drop_expressions: list[Step] = field(default_factory=list[Step])
    drop_rebuilt: list[Step] = field(default_factory=list[Step])  # columns added again
    add_rebuilt: list[Step] = field(default_factory=list[Step])  # after the type changes
    drop_early: list[Step] = field(default_factory=list[Step])  # tables whose names are reused
    late_renames: list[Step] = field(default_factory=list[Step])  # onto names drops free
    create_enums: list[Step] = field(default_factory=list[Step])  # after drops free names (F05)
    create_tables: list[Step] = field(default_factory=list[Step])
    add_columns: list[Step] = field(default_factory=list[Step])
    alter_columns: list[Step] = field(default_factory=list[Step])
    table_options: list[Step] = field(default_factory=list[Step])
    drop_columns: list[Step] = field(default_factory=list[Step])
    add_constraints: list[Step] = field(default_factory=list[Step])
    create_indexes: list[Step] = field(default_factory=list[Step])
    add_fks: list[Step] = field(default_factory=list[Step])
    # After a constraint that has the name PostgreSQL gives the NOT NULL (not_null_name).
    set_not_null: list[Step] = field(default_factory=list[Step])
    drop_replaced: list[Step] = field(default_factory=list[Step])  # tables a view replaces
    create_views: list[Step] = field(default_factory=list[Step])
    rls: list[Step] = field(default_factory=list[Step])
    create_policies: list[Step] = field(default_factory=list[Step])
    comments: list[Step] = field(default_factory=list[Step])
    drop_tables: list[Step] = field(default_factory=list[Step])
    drop_enums: list[Step] = field(default_factory=list[Step])
    roles: list[Step] = field(default_factory=list[Step])
    drop_roles: list[Step] = field(default_factory=list[Step])

    def steps(self) -> list[Step]:
        # Order matters: renames first (later steps use new names), drops of dependent
        # objects before what they depend on, foreign keys after every table exists.
        # Types -> tables -> views -> policies; the reverse when dropping.
        return [
            *self.enum_values,
            *self.roles,  # before the policies that name them
            *self.schemas,
            *self.enums,
            *self.renames,
            *self.drop_policies,
            *self.drop_views,
            *self.drop_fks,
            *self.drop_constraints,
            *self.drop_indexes,
            *self.drop_expressions,
            *self.drop_rebuilt,
            *self.drop_early,
            *self.late_renames,
            *self.create_enums,
            *self.create_tables,
            *self.add_columns,
            *self.alter_columns,
            *self.add_rebuilt,
            *self.table_options,
            *self.drop_columns,
            *self.add_constraints,
            *self.create_indexes,
            *self.add_fks,
            *self.set_not_null,
            *self.drop_replaced,
            *self.create_views,
            *self.rls,
            *self.create_policies,
            *self.comments,
            *self.drop_tables,
            *self.drop_enums,
            *self.drop_roles,  # after the policies that named them are gone
        ]


def _without_name(item: Mapping[str, object]) -> dict[str, object]:
    return {k: v for k, v in item.items() if k != "name"}


def _without_not_valid(item: Mapping[str, object]) -> dict[str, object]:
    return {k: v for k, v in item.items() if k != "not_valid"}


def _diff_enums(
    old: Snapshot, new: Snapshot, plan: _Plan, resolve: RenameResolver
) -> dict[str, str]:
    """Enum steps. Returns the enums that are created again (values removed or reordered),
    as {type name as columns spell it: the name the old type is renamed to}."""
    replaced: dict[str, str] = {}
    taken = {
        k
        for snapshot in (old, new)
        for group in (snapshot["enums"], snapshot["tables"], snapshot.get("views", {}))
        for k in group
    }
    for k, enum in new["enums"].items():
        before = old["enums"].get(k)
        if before is None:
            plan.create_enums.append(CreateEnum(enum))
            continue
        schema, name = enum["schema"], enum["name"]
        old_values, new_values = before["values"], enum["values"]
        removed = [v for v in old_values if v not in new_values]
        added = [v for v in new_values if v not in old_values]
        renames: dict[str, str] = {}
        if removed and added:  # a rename keeps the rows' values (RENAME VALUE)
            renames = resolve("value", f"{schema}.{name}", removed, added)
            plan.enums += [RenameEnumValue(schema, name, o, n) for o, n in renames.items()]
            old_values = [renames.get(v, v) for v in old_values]
            removed = [v for v in old_values if v not in new_values]
        if removed or [v for v in new_values if v in old_values] != old_values:
            # PostgreSQL cannot drop or move an enum value: the type is made again and its
            # columns converted through text.
            old_name = _temporary_enum_name(schema, name, taken)
            taken.add(key(schema, old_name))
            plan.enums.append(ReplaceEnum(enum, old_name, tuple(removed)))
            plan.replaced_types.add((schema, name))
            plan.drop_enums.append(DropEnum(schema, old_name))
            replaced[enum_type(schema, name)] = enum_type(schema, old_name)
            continue
        # Added before the renames run: anchored on the values' old names.
        original = {n: o for o, n in renames.items()}
        for i, value in enumerate(new_values):
            if value in old_values:
                continue
            after = new_values[i - 1] if i > 0 else None
            # Anchor a value added first on an existing one: later new values follow it.
            before_value = (
                next((v for v in new_values[i + 1 :] if v in old_values), None)
                if after is None
                else None
            )
            plan.enum_values.append(
                AddEnumValue(
                    schema,
                    name,
                    value,
                    original.get(after, after) if after is not None else None,
                    original.get(before_value, before_value) if before_value is not None else None,
                )
            )
    for k, enum in old["enums"].items():
        if k in new["enums"]:
            continue
        schema, name = enum["schema"], enum["name"]
        if k in new["tables"] or k in new.get("views", {}):  # its name is taken (F05)
            old_name = _temporary_enum_name(schema, name, taken)
            taken.add(key(schema, old_name))
            plan.enums.append(RenameEnum(schema, name, old_name))
            name = old_name
        plan.drop_enums.append(DropEnum(schema, name))
    return replaced


def _temporary_enum_name(schema: str, name: str, taken: set[str]) -> str:
    """Leave space for the suffix in PostgreSQL's byte limit (S45)."""
    suffix = "__mizzle_old"
    n = 1
    while True:
        prefix = name.encode()[: MAX_IDENTIFIER - len(suffix)].decode(errors="ignore")
        if key(schema, prefix + suffix) not in taken:
            return prefix + suffix
        n += 1
        suffix = f"__mizzle_old_{n}"


def _retype_replaced(
    tables: Mapping[str, TableSnap], replaced: Mapping[str, str], plan: _Plan
) -> None:
    """Type the old ``tables``' columns of re-created enums as the renamed old type, so the
    table diff converts them. Checks and indexes that use such a column are dropped here
    and created again by the diff (their stored text names the old type), and so are the
    foreign keys on either side of one (the two sides differ while one is converted).
    ``tables`` are the old ones after renames, so the drops use the new names."""
    if not replaced:
        return
    moved: dict[tuple[str, str], set[str]] = {}
    for table in tables.values():
        for cname, column in table["columns"].items():
            base = column["type"].removesuffix("[]")
            if base in replaced:
                column["type"] = replaced[base] + column["type"][len(base) :]
                moved.setdefault((table["schema"], table["name"]), set()).add(cname)
    for table in tables.values():
        schema, name = table["schema"], table["name"]
        mine = moved.get((schema, name), set())
        for fname, fk in list(table["foreign_keys"].items()):
            theirs = moved.get((fk["ref_schema"], fk["ref_table"]), set())
            if mine & set(fk["columns"]) or theirs & set(fk["ref_columns"]):
                plan.drop_fks.append(DropConstraint(schema, name, fname, "foreign_key"))
                del table["foreign_keys"][fname]
        # An expression can cast a literal to an enum even when no column
        # in this table has that type (S51).
        for cname, check in list(table["checks"].items()):
            if _mentions(check["expression"], mine, plan.replaced_types):
                plan.drop_constraints.append(DropConstraint(schema, name, cname, "check"))
                del table["checks"][cname]
        for iname, index in list(table["indexes"].items()):
            texts = (index.get("expression"), index["where"])
            if any(_mentions(t, mine, plan.replaced_types) for t in texts):
                plan.drop_indexes.append(DropIndex(schema, iname))
                del table["indexes"][iname]


def _rename_columns_in(table: TableSnap, mapping: Mapping[str, str]) -> None:
    def rn(cols: list[str]) -> list[str]:
        return [mapping.get(c, c) for c in cols]

    table["columns"] = {
        mapping.get(n, n): {**c, "name": mapping.get(n, n)} for n, c in table["columns"].items()
    }
    if table["primary_key"]:
        table["primary_key"]["columns"] = rn(table["primary_key"]["columns"])
    for u in table["uniques"].values():
        u["columns"] = rn(u["columns"])
    for i in table["indexes"].values():
        i["columns"] = rn(i["columns"])
    for fk in table["foreign_keys"].values():
        fk["columns"] = rn(fk["columns"])


def _apply_renames(
    old: Snapshot, new: Snapshot, resolve: RenameResolver, plan: _Plan
) -> dict[str, TableSnap]:
    """Return old tables keyed and named as in ``new``, with renames recorded as steps."""
    tables = copy.deepcopy(old["tables"])

    schemas = {t["schema"] for t in [*tables.values(), *new["tables"].values()]}
    for schema in sorted(schemas):
        removed = [
            t["name"] for k, t in tables.items() if t["schema"] == schema and k not in new["tables"]
        ]
        added = [
            t["name"] for k, t in new["tables"].items() if t["schema"] == schema and k not in tables
        ]
        for old_name, new_name in resolve("table", schema, removed, added).items():
            plan.renames.append(RenameTable(schema, old_name, new_name))
            table = tables.pop(key(schema, old_name))
            table["name"] = new_name
            tables[key(schema, new_name)] = table
            _follow(tables, schema, old_name, schema, new_name)

    # Tables that left one schema for another (maybe renamed, maybe with other columns):
    # every leftover pair across schemas is offered, so an explicit "schema.table" rename
    # is honoured and an unresolved pair is asked about, not dropped and created (C20).
    # Same-schema pairs were settled above, so only a table with a partner in another
    # schema is offered.
    gone_all = [k for k in tables if k not in new["tables"]]
    came_all = [k for k in new["tables"] if k not in tables]
    gone_schemas = {tables[k]["schema"] for k in gone_all}
    came_schemas = {new["tables"][k]["schema"] for k in came_all}
    gone = [k for k in gone_all if came_schemas - {tables[k]["schema"]}]
    came = [k for k in came_all if gone_schemas - {new["tables"][k]["schema"]}]
    if gone and came:
        moves = resolve("table", "*", gone, came)
        for old_key, new_key in moves.items():
            moved, dest = tables.pop(old_key), new["tables"][new_key]
            old_schema, old_name = moved["schema"], moved["name"]
            plan.renames.append(SetTableSchema(old_schema, old_name, dest["schema"]))
            if dest["name"] != old_name:
                plan.renames.append(RenameTable(dest["schema"], old_name, dest["name"]))
            moved["schema"], moved["name"] = dest["schema"], dest["name"]
            tables[new_key] = moved
            _follow(tables, old_schema, old_name, dest["schema"], dest["name"])

    for k, table in tables.items():
        target = new["tables"].get(k)
        if target is None:
            continue
        scope = f"{table['schema']}.{table['name']}"
        removed = [c for c in table["columns"] if c not in target["columns"]]
        added = [c for c in target["columns"] if c not in table["columns"]]
        mapping = resolve("column", scope, removed, added)
        if not mapping:
            continue
        for old_name, new_name in mapping.items():
            plan.renames.append(RenameColumn(table["schema"], table["name"], old_name, new_name))
        _rename_columns_in(table, mapping)
        for other in tables.values():
            for fk in other["foreign_keys"].values():
                if fk["ref_schema"] == table["schema"] and fk["ref_table"] == table["name"]:
                    fk["ref_columns"] = [mapping.get(c, c) for c in fk["ref_columns"]]
    return tables


def _follow(
    tables: dict[str, TableSnap], schema: str, name: str, new_schema: str, new_name: str
) -> None:
    """Foreign keys follow a renamed or moved table automatically."""
    for other in tables.values():
        for fk in other["foreign_keys"].values():
            if fk["ref_schema"] == schema and fk["ref_table"] == name:
                fk["ref_schema"], fk["ref_table"] = new_schema, new_name


def _default(text: str | None) -> str | None:
    return None if text is None else keyword_default(text)


def _relation_names(*tables: TableSnap) -> set[str]:
    """Names of the indexes the tables have (their own, and their keys')."""
    names: set[str] = set()
    for t in tables:
        names |= set(t["indexes"]) | set(t["uniques"])
        if t["primary_key"]:
            names.add(t["primary_key"]["name"])
    return names


def _rebuilt(before: ColumnSnap, after: ColumnSnap) -> bool:
    """Whether a column must be dropped and added again: PostgreSQL cannot make a column
    generated, switch STORED/VIRTUAL, or make a VIRTUAL column a plain one."""
    old, new = before.get("generated"), after.get("generated")
    if old is None:
        return new is not None
    return (new is None and not old["stored"]) or (
        new is not None and old["stored"] != new["stored"]
    )


def _without_columns(table: TableSnap, names: list[str]) -> TableSnap:
    """``table`` as it is after DROP COLUMN ``names``: the indexes and constraints that use
    them go too."""
    out = copy.deepcopy(table)

    def uses(columns: list[str], *texts: str | None) -> bool:
        return any(c in names for c in columns) or any(_mentions(t, names) for t in texts)

    out["columns"] = {n: c for n, c in out["columns"].items() if n not in names}
    if (pk := out["primary_key"]) and uses(pk["columns"]):
        out["primary_key"] = None
    out["uniques"] = {n: u for n, u in out["uniques"].items() if not uses(u["columns"])}
    out["foreign_keys"] = {n: f for n, f in out["foreign_keys"].items() if not uses(f["columns"])}
    out["checks"] = {n: c for n, c in out["checks"].items() if not uses([], c["expression"])}
    out["indexes"] = {
        n: i
        for n, i in out["indexes"].items()
        if not uses(i["columns"], i.get("expression"), i["where"])
    }
    return out


def _drop_constraint(table: TableSnap, name: str, kind: ConstraintKind) -> DropConstraint:
    maybe = kind == "unique" and name in [u["name"] for u in repeated_uniques(table)]
    return DropConstraint(table["schema"], table["name"], name, kind, if_exists=maybe)


def _diff_named[T: Mapping[str, object]](
    old: Mapping[str, T],
    new: Mapping[str, T],
    same: Callable[[T, T], bool],
    on_drop: Callable[[str], None],
    on_add: Callable[[T], None],
    on_rename: Callable[[str, str], None],
) -> None:
    """Diff name -> definition maps. A drop and an add with the same definition is a rename."""
    removed = [n for n in old if n not in new]
    added = [n for n in new if n not in old]
    for name in old:
        if name in new and not same(old[name], new[name]):
            on_drop(name)
            on_add(new[name])
    for name in removed:
        match = next((a for a in added if same(old[name], new[a])), None)
        if match is not None:
            added.remove(match)
            on_rename(name, match)
        else:
            on_drop(name)
    for name in added:
        on_add(new[name])


def _nullable_serial(plain: ColumnSnap, serial: ColumnSnap) -> bool:
    """Whether ``plain`` is a serial column made nullable, as introspection reads it: an
    integer with its nextval() default. It is no change of type from ``serial``."""
    return (
        plain["type"] == SERIAL_TYPES.get(serial["type"])
        and not plain["not_null"]
        and (plain["default"] or "").startswith("nextval(")
    )


_INTEGER_SIZE = {"smallint": 2, "integer": 4, "bigint": 8}

# A type's size or precision: ``(40)``, ``(10, 2)``.
_TYPMOD = re.compile(r"\(\s*\d+\s*(?:,\s*-?\d+\s*)?\)")


def _diff_table(
    old: TableSnap,
    new: TableSnap,
    plan: _Plan,
    compare_expressions: bool,
    enums: frozenset[str] | None = None,
    normalized: bool = False,
    pulled: bool = False,
) -> None:
    schema, name = new["schema"], new["name"]
    declared = old["uniques"]  # before the ones of a rebuilt column are taken out
    # Checks, index predicates and generated expressions are compared when both sides are as
    # the database prints them (normalized), even with compare_expressions off (C24).
    expressions = compare_expressions or normalized
    # DROP EXPRESSION keeps the stored values and frees the source for ALTER
    # without a destructive rebuild (S50). The old tables are private copies.
    for cname, column in new["columns"].items():
        before = old["columns"].get(cname)
        if before is None or "generated" in column:
            continue
        generated = before.get("generated")
        if generated is not None and generated["stored"]:
            plan.drop_expressions.append(
                AlterColumnGenerated(schema, name, cname, generated, None, column)
            )
            del before["generated"]

    # A generated column blocks a type change of a column it uses (H11-1): it is dropped,
    # and added again after the change (its values are computed: nothing is lost).
    retyped = [
        c
        for c, col in new["columns"].items()
        if c in old["columns"]
        and (
            old["columns"][c]["type"] != col["type"]
            or old["columns"][c].get("collation") != col.get("collation")
        )
    ]
    # Old expressions still spell a renamed source by its original name (S52).
    old_sources = set(retyped)
    old_sources.update(
        step.old
        for step in plan.renames
        if isinstance(step, RenameColumn)
        and (step.schema, step.table) == (schema, name)
        and step.new in retyped
    )
    if rebuilt := [
        c
        for c, col in new["columns"].items()
        if c in old["columns"]
        and (
            _rebuilt(old["columns"][c], col)
            or (
                # Also when its own type changes with the source's (B10): ALTER of the
                # source fails while the generated column still uses it.
                (generated := old["columns"][c].get("generated")) is not None
                and _mentions(generated["expression"], old_sources - {c}, plan.replaced_types)
            )
        )
    ]:
        plan.drop_rebuilt += [
            DropColumn(
                schema,
                name,
                c,
                rebuilt=True,
                computed="generated" in old["columns"][c] and "generated" in new["columns"][c],
            )
            for c in rebuilt
        ]
        # The comment goes with the column; a changed one is set by _diff_comments (K7-4).
        plan.comments += [
            SetColumnComment(schema, name, c, comment)
            for c in rebuilt
            if (comment := new["columns"][c].get("comment"))
            and comment == old["columns"][c].get("comment")
        ]
        kept = _without_columns(old, rebuilt)
        # Dropped explicitly (DROP COLUMN would take them silently): keys other foreign keys
        # use are then re-created around it, and the rest is added again by the diff below.
        if (pk := old["primary_key"]) and kept["primary_key"] is None:
            plan.drop_constraints.append(DropConstraint(schema, name, pk["name"], "primary_key"))
        groups: list[tuple[ConstraintKind, Mapping[str, object], Mapping[str, object]]] = [
            ("unique", old["uniques"], kept["uniques"]),
            ("check", old["checks"], kept["checks"]),
            ("foreign_key", old["foreign_keys"], kept["foreign_keys"]),
        ]
        for kind, was, now in groups:
            bucket = plan.drop_fks if kind == "foreign_key" else plan.drop_constraints
            bucket += [_drop_constraint(old, n, kind) for n in was if n not in now]
        plan.drop_indexes += [
            DropIndex(schema, n) for n in old["indexes"] if n not in kept["indexes"]
        ]
        old = kept

    for cname, column in new["columns"].items():
        before = old["columns"].get(cname)
        if before is None:
            # A newly generated column can block the same ALTER as an existing one, and can
            # use columns added in this migration (F03): it is added after both.
            late = cname in rebuilt or "generated" in column
            (plan.add_rebuilt if late else plan.add_columns).append(
                AddColumn(schema, name, column, not_null_name(new, cname))
            )
            continue
        if _nullable_serial(before, column) or _nullable_serial(column, before):
            before = copy.copy(before)
            before["type"], before["default"] = column["type"], column["default"]
        old_default = before["default"]
        old_identity, new_identity = before.get("identity"), column.get("identity")
        if old_identity is not None and new_identity is None:  # before DROP NOT NULL
            plan.alter_columns.append(
                AlterColumnIdentity(schema, name, cname, old_identity, None, column["type"])
            )
        # A narrower type fails while the sequence's bounds or value are out of its range:
        # they are set first, on the old type (G40), even with the same options (H15). A
        # wider one may need its range: set after.
        identity_first = (
            old_identity is not None
            and new_identity is not None
            and _INTEGER_SIZE.get(column["type"], 0) < _INTEGER_SIZE.get(before["type"], 0)
        )
        if identity_first:
            plan.alter_columns.append(
                AlterColumnIdentity(
                    schema, name, cname, old_identity, new_identity, column["type"], before["type"]
                )
            )
        if before["type"] != column["type"]:
            if old_default is not None:  # it may not cast to the new type; set it again after
                plan.alter_columns.append(AlterColumnDefault(schema, name, cname, None))
                old_default = None
            plan.alter_columns.append(
                AlterColumnType(
                    schema,
                    name,
                    cname,
                    before["type"],
                    column["type"],
                    generated="generated" in before,
                    collation=column.get("collation"),
                    via_text=before["type"].removesuffix("[]") in (enums or ()),
                )
            )
        old_generated, new_generated = before.get("generated"), column.get("generated")
        if old_generated != new_generated and (
            expressions  # else only whether it is generated, and how, counts
            or old_generated is None
            or new_generated is None
            or old_generated["stored"] != new_generated["stored"]
        ):
            plan.alter_columns.append(
                AlterColumnGenerated(schema, name, cname, old_generated, new_generated, column)
            )
        # A constraint added with the name of the column's NOT NULL: that is set after it, and
        # PostgreSQL then picks another. Not for an identity or key column, which needs its
        # NOT NULL all the time.
        renamed = (
            column["not_null"]
            and new_identity is None
            and cname not in (new["primary_key"] or {"columns": []})["columns"]
            and not_null_name(new, cname) is not None
            and f"{name}_{cname}_not_null" not in dict(constraint_names(old))
        )
        if before["not_null"] != (column["not_null"] and not renamed):
            plan.alter_columns.append(
                AlterColumnNullability(schema, name, cname, not before["not_null"])
            )
        if renamed:
            plan.set_not_null.append(AlterColumnNullability(schema, name, cname, True))
        same_default = _default(old_default) == _default(column["default"]) or (
            # Text the database reformats: only whether there is one counts (M6).
            not expressions and old_default is not None and column["default"] is not None
        )
        if not same_default or _mentions(old_default, (), plan.replaced_types):
            plan.alter_columns.append(AlterColumnDefault(schema, name, cname, column["default"]))
        if before.get("collation") != column.get("collation") and before["type"] == column["type"]:
            plan.alter_columns.append(
                AlterColumnCollation(schema, name, cname, column["type"], column.get("collation"))
            )
        if new_identity is not None and old_identity != new_identity and not identity_first:
            # After SET NOT NULL.
            plan.alter_columns.append(
                AlterColumnIdentity(schema, name, cname, old_identity, new_identity, column["type"])
            )
    for cname, previous in old["columns"].items():
        if cname not in new["columns"]:
            # Before the columns it uses: a retyped one, or one dropped as well (F02).
            early = "generated" in previous
            (plan.drop_rebuilt if early else plan.drop_columns).append(
                DropColumn(schema, name, cname)
            )

    if bool(old.get("unlogged")) != bool(new.get("unlogged")):
        plan.table_options.append(SetTableLogged(schema, name, bool(new.get("unlogged"))))
    old_options, new_options = old.get("options", {}), new.get("options", {})
    changed_options = {k: v for k, v in new_options.items() if old_options.get(k) != v}
    removed_options = tuple(k for k in old_options if k not in new_options)
    if changed_options or removed_options:
        plan.table_options.append(AlterTableStorage(schema, name, changed_options, removed_options))

    def drop(kind: ConstraintKind) -> Callable[[str], None]:
        bucket = plan.drop_fks if kind == "foreign_key" else plan.drop_constraints
        return lambda n: bucket.append(_drop_constraint(old, n, kind))

    # A type change makes PostgreSQL store the checks and index expressions using the column
    # with casts (`(c)::numeric >= (0)::numeric`): drop them first and add them again after
    # it, as written (K4-21). Not when only the size changes (varchar(40) -> varchar(64)):
    # the expression reads the same, and adding a check again scans the whole table.
    if retyped := [
        c
        for c, col in new["columns"].items()
        if c in old["columns"]
        and _TYPMOD.sub("", old["columns"][c]["type"]) != _TYPMOD.sub("", col["type"])
    ]:
        old = copy.copy(old)
        stale = [n for n, c in old["checks"].items() if _mentions(c["expression"], retyped)]
        plan.drop_constraints += [DropConstraint(schema, name, n, "check") for n in stale]
        old["checks"] = {n: c for n, c in old["checks"].items() if n not in stale}
        stale = [
            n
            for n, i in old["indexes"].items()
            if _mentions(f"{i.get('expression') or ''} {i['where'] or ''}", retyped)
        ]
        plan.drop_indexes += [DropIndex(schema, n) for n in stale]
        old["indexes"] = {n: i for n, i in old["indexes"].items() if n not in stale}

    def validated(
        cname: str, was: CheckSnap | ForeignKeySnap, now: CheckSnap | ForeignKeySnap
    ) -> None:
        if was.get("not_valid") and not now.get("not_valid"):
            plan.add_fks.append(ValidateConstraint(schema, name, cname))

    def rename(old_name: str, new_name: str) -> None:
        plan.renames.append(RenameConstraint(schema, name, old_name, new_name))
        # Renamed, and not_valid removed with it (F08).
        was = old["checks"].get(old_name) or old["foreign_keys"].get(old_name)
        now = new["checks"].get(new_name) or new["foreign_keys"].get(new_name)
        if was is not None and now is not None:
            validated(new_name, was, now)

    def same(a: Mapping[str, object], b: Mapping[str, object]) -> bool:
        return _without_name(a) == _without_name(b)

    # not_valid is no reason to add a constraint again: dropping it validates the
    # constraint in place (below), and PostgreSQL cannot un-validate one.
    def same_fk(a: ForeignKeySnap, b: ForeignKeySnap) -> bool:
        return same(_without_not_valid(a), _without_not_valid(b))

    def same_check(a: CheckSnap, b: CheckSnap) -> bool:
        # Text that cannot be compared is taken as equal under the same name only: another
        # name was read as a rename, and kept the old expression (M6).
        return a["expression"] == b["expression"] or (not expressions and a["name"] == b["name"])

    old_pk = {old["primary_key"]["name"]: old["primary_key"]} if old["primary_key"] else {}
    new_pk = {new["primary_key"]["name"]: new["primary_key"]} if new["primary_key"] else {}
    _diff_named(
        old_pk,
        new_pk,
        same,
        drop("primary_key"),
        lambda pk: plan.add_constraints.append(AddPrimaryKey(schema, name, pk)),
        rename,
    )

    # CREATE TABLE of an older version left out a UNIQUE that repeats the primary key or an
    # earlier UNIQUE: a database it made may lack it. While the first one stays, that is no
    # difference. Else the repeated one is made again, whether it is there or not.
    old_uniques, new_uniques = dict(old["uniques"]), dict(new["uniques"])
    repeated = {u["name"] for u in repeated_uniques(old)}

    def first_stays(columns: list[str]) -> bool:
        if (pk := old["primary_key"]) and pk["columns"] == columns:
            return (now := new["primary_key"]) is not None and now["columns"] == columns
        first = next(u for u in old["uniques"].values() if u["columns"] == columns)
        return any(same(first, u) for n, u in new["uniques"].items() if n not in repeated)

    for n in repeated:
        was = old_uniques.pop(n)
        if n in new["uniques"] and same(was, new["uniques"][n]) and first_stays(was["columns"]):
            del new_uniques[n]
        else:
            drop("unique")(n)
    if (
        not pulled  # else the new side is the database: it has what it has
        and (pk := new["primary_key"])
        and old["primary_key"]
        and pk["columns"] == old["primary_key"]["columns"]
        # One was dropped: a new one is its new name or definition, so it is made.
        and all(
            n in old["uniques"] and n in new["uniques"] and same(u, new["uniques"][n])
            for n, u in declared.items()
            if u["columns"] == pk["columns"]
        )
    ):
        for n, u in new["uniques"].items():
            # Next to a deferrable key, a plain UNIQUE is what a foreign key needs.
            useful = pk.get("deferrable") and not u.get("deferrable")
            if u["columns"] == pk["columns"] and n not in declared and not useful:
                del new_uniques[n]
    _diff_named(
        old_uniques,
        new_uniques,
        same,
        drop("unique"),
        lambda u: plan.add_constraints.append(AddUnique(schema, name, u)),
        rename,
    )
    _diff_named(
        old["checks"],
        new["checks"],
        same_check,
        drop("check"),
        lambda c: plan.add_constraints.append(AddCheck(schema, name, c)),
        rename,
    )
    _diff_named(
        old["foreign_keys"],
        new["foreign_keys"],
        same_fk,
        drop("foreign_key"),
        lambda fk: plan.add_fks.append(AddForeignKey(schema, name, fk)),
        rename,
    )

    for cname, check in old["checks"].items():
        if (new_check := new["checks"].get(cname)) is not None and same_check(check, new_check):
            validated(cname, check, new_check)
    for cname, fk in old["foreign_keys"].items():
        if (new_fk := new["foreign_keys"].get(cname)) is not None and same_fk(fk, new_fk):
            validated(cname, fk, new_fk)

    _diff_named(
        old["indexes"],
        new["indexes"],
        lambda a, b: _same_index(a, b, expressions),
        _index_drop(schema, old["indexes"], new["indexes"], plan),
        lambda i: plan.create_indexes.append(CreateIndex(schema, name, i)),
        lambda a, b: plan.renames.append(RenameIndex(schema, a, b)),
    )


def _index_drop(
    schema: str, old: Mapping[str, IndexSnap], new: Mapping[str, IndexSnap], plan: _Plan
) -> Callable[[str], None]:
    def drop(name: str) -> None:
        if _invalid(old[name]) != "building":
            plan.drop_indexes.append(DropIndex(schema, name))
        elif name in new:  # else it is left alone: introspect has warned about it
            raise MigrationError(
                f"index {name} is being built by another session, with another definition than "
                "the schema's; run this again when that has finished"
            )

    return drop


def _invalid(index: IndexSnap) -> object:
    """ "failed" or "building" for an index introspect found INVALID, else None."""
    return cast(Mapping[str, object], index).get("invalid")


def diff(
    old: Snapshot,
    new: Snapshot,
    resolve: RenameResolver = no_renames,
    *,
    compare_expressions: bool = True,
    normalized: bool = False,
    written: Snapshot | None = None,
    pulled: bool = False,
) -> list[Step]:
    """Steps that turn the ``old`` schema into the ``new`` one.

    ``compare_expressions=False`` ignores the text a database reformats (checks, defaults,
    views, policies, index and generated expressions) of what both sides have; use it when
    ``old`` comes from introspection (``push``). ``normalized=True`` says ``new`` went through
    ``normalize_snapshot``, so that text is compared after all. ``written`` is ``new`` before
    that: normalized text is for the tables as they are, and only good to compare, so the
    steps hold the text as written, as ``generate`` has it (M1). ``pulled=True`` says
    ``new`` comes from introspection (``pull --update``).
    """
    if new["dialect"] == "sqlite":
        from mizzle.dialects.sqlite.migrations import plan as sqlite_plan

        return sqlite_plan(old, new, resolve, pulled=pulled)
    plan = _Plan()
    if new["dialect"] == "mysql":
        from mizzle.dialects.mysql.migrations import plan as mysql_plan

        tables = _apply_renames(old, new, resolve, plan)
        schemas = [s for s in new["schemas"] if s not in old["schemas"]]
        return mysql_plan(tables, new, written or new, schemas, plan.renames)
    plan.schemas = [CreateSchema(s) for s in new["schemas"] if s not in old["schemas"]]
    remade = _diff_enums(old, new, plan, resolve)
    # Match the SQL spelling of the type, including quotes and schema (S38).
    enum_names = (
        frozenset(old["enums"])
        | frozenset(enum_type(e["schema"], e["name"]) for e in old["enums"].values())
        | frozenset(remade.values())
    )
    old_tables = _apply_renames(old, new, resolve, plan)
    _retype_replaced(old_tables, remade, plan)

    for k, table in new["tables"].items():
        before = old_tables.get(k)
        if before is None:
            plan.create_tables.append(CreateTable(table))
            plan.create_indexes += [
                CreateIndex(table["schema"], table["name"], i) for i in table["indexes"].values()
            ]
            plan.add_constraints += [
                AddCheck(table["schema"], table["name"], c)
                for c in table["checks"].values()
                if c.get("not_valid")  # CREATE TABLE cannot declare it NOT VALID
            ]
            plan.add_fks += [
                AddForeignKey(table["schema"], table["name"], fk)
                for fk in table["foreign_keys"].values()
            ]
        else:
            _diff_table(before, table, plan, compare_expressions, enum_names, normalized, pulled)
        _diff_comments(before if before is not None else _empty_like(table), table, plan)

    for k, table in old_tables.items():
        if k not in new["tables"]:
            # Its foreign keys would block changes to the tables they reference.
            plan.drop_fks += [
                DropConstraint(table["schema"], table["name"], n, "foreign_key")
                for n in table["foreign_keys"]
            ]
            # A view of the same name takes its place: the table must go first.
            replaced = k in new.get("views", {})
            drops = plan.drop_replaced if replaced else plan.drop_tables
            if k in new["enums"]:  # an enum takes its name: CreateEnum runs after drop_early (F05)
                drops = plan.drop_early
            drops.append(DropTable(table["schema"], table["name"]))
            plan.drop_policies += [
                DropPolicy(table["schema"], table["name"], n) for n in table.get("policies", {})
            ]
    if remade:
        # Exempt from the data-loss check only the conversion from the renamed old enum to
        # its replacement, same array shape: ReplaceEnum reports that one. A column moved to
        # another type in the same migration (varchar(3)) can lose data (B02).
        original = {renamed: name for name, renamed in remade.items()}

        def converts_back(step: AlterColumnType) -> bool:
            base = step.old_type.removesuffix("[]")
            target = original.get(base)
            return target is not None and step.new_type == target + step.old_type[len(base) :]

        plan.alter_columns = [
            dataclasses.replace(step, enum_replaced=True)
            if isinstance(step, AlterColumnType) and converts_back(step)
            else step
            for step in plan.alter_columns
        ]
    _recreate_dependent_fks(old_tables, new, plan)
    _order_logged(new, plan)
    _diff_roles(old, new, plan, drop_unlisted=compare_expressions)
    touched = _changed_tables(plan)
    expressions = compare_expressions or normalized
    touched |= _diff_views(old, new, plan, touched, expressions, written or new)
    renamed_to = {
        key(s.schema, s.new) if isinstance(s, RenameTable) else key(s.new_schema, s.name)
        for s in plan.renames
        if isinstance(s, RenameTable | SetTableSchema)
    }
    if renamed_to & set(old.get("views", {})):  # a table renamed to a dropped view's name (F05)
        plan.renames[:0], plan.drop_views = plan.drop_views, []
    for k, table in new["tables"].items():
        if (before := old_tables.get(k)) is not None:
            _diff_security(before, table, plan, touched, expressions)
        else:
            _diff_security(_empty_like(table), table, plan, touched, expressions)
    _order_reused_names(old, old_tables, plan)
    _order_sequence_names(plan)
    steps = plan.steps()
    if compare_expressions or written is not None:  # generate or push: a declared schema
        _check_sequence_names(old, new, steps)
    if old["tables"]:
        steps = _free_names(steps)
    return steps if written is None else [_as_written(s, written) for s in steps]


def _as_written(step: Step, written: Snapshot) -> Step:
    """``step`` with its SQL text from ``written`` (M1). Every step that holds an expression
    is here."""

    def table(schema: str, name: str) -> TableSnap:
        return written["tables"][key(schema, name)]

    match step:
        case CreateTable(table=t):
            return CreateTable(table(t["schema"], t["name"]))
        case AddColumn(schema=schema, table=name, column=c):
            return dataclasses.replace(step, column=table(schema, name)["columns"][c["name"]])
        case AlterColumnDefault(schema=schema, table=name, column=c) if step.default is not None:
            return dataclasses.replace(step, default=table(schema, name)["columns"][c]["default"])
        case AlterColumnGenerated(schema=schema, table=name, column=c):
            column = table(schema, name)["columns"][c]
            new = column.get("generated")
            return dataclasses.replace(step, new=new, definition=column)
        case AddCheck(schema=schema, table=name, check=check):
            return AddCheck(schema, name, table(schema, name)["checks"][check["name"]])
        case CreateIndex(schema=schema, table=name, index=index):
            k = key(schema, name)
            owner = written["tables"].get(k) or written.get("views", {})[k]
            return CreateIndex(schema, name, owner.get("indexes", {})[index["name"]])
        case CreateView(view=v):
            return CreateView(written.get("views", {})[key(v["schema"], v["name"])])
        case (
            CreatePolicy(schema=schema, table=name, policy=p)
            | AlterPolicy(schema=schema, table=name, policy=p)
        ):
            policy = table(schema, name).get("policies", {})[p["name"]]
            return dataclasses.replace(step, policy=policy)
        case _:
            return step


def _own_names(table: TableSnap) -> set[tuple[str, str]]:
    return {(table["schema"], n) for n in {table["name"], *_relation_names(table)}}


def _creates(step: Step) -> set[tuple[str, str]]:
    """``(schema, name)`` of the tables, views and indexes a step creates."""
    match step:
        case CreateTable(table=table):  # its indexes are steps of their own
            return _own_names({**table, "indexes": {}})
        case CreateView(view=view):
            return {(view["schema"], view["name"])}
        case CreateIndex(schema=schema, index=named) | AddUnique(schema=schema, unique=named):
            return {(schema, named["name"])}
        case AddPrimaryKey(schema=schema, primary_key=pk):
            return {(schema, pk["name"])}
        case _:
            return set()


def _sequences(step: Step) -> dict[tuple[str, str], str]:
    """The sequences a step makes, for a serial or identity column, and that column.
    PostgreSQL picks another name (``..._seq1``) when a relation has this one already."""

    def counts(column: ColumnSnap) -> bool:
        return column["type"] in SERIAL_TYPES or "identity" in column

    match step:
        case CreateTable(table=made):
            schema, table = made["schema"], made["name"]
            columns = [n for n, c in made["columns"].items() if counts(c)]
        case AddColumn(schema=schema, table=table, column=added) if counts(added):
            columns = [added["name"]]
        case AlterColumnIdentity(schema=schema, table=table, column=altered, old=None):
            columns = [altered]
        case _:
            return {}
    return {
        (schema, name): f"{table}.{c}"
        for c in columns
        if len((name := f"{table}_{c}_seq").encode()) <= MAX_IDENTIFIER
    }


def _order_sequence_names(plan: _Plan) -> None:
    """A new table with the name of another's sequence is created before that one, which then
    gets another sequence name. The longest first: its own sequences have longer names."""
    names = {n for s in plan.create_tables for n in _sequences(s)}
    first = [s for s in plan.create_tables if _creates(s) & names]
    first.sort(key=lambda s: -len(s.table["name"]) if isinstance(s, CreateTable) else 0)
    plan.create_tables = first + [s for s in plan.create_tables if s not in first]


def _free_names(steps: Sequence[Step]) -> list[Step]:
    """A new relation can have the name of a sequence that an earlier migration made, and a new
    constraint that of a NOT NULL (PostgreSQL 18)."""
    out = list[Step]()
    handled = {(s.table["schema"], s.table["name"]) for s in steps if isinstance(s, CreateTable)}
    later = {
        (s.schema, s.table, f"{s.table}_{s.column}_not_null")
        for s in steps
        if isinstance(s, AlterColumnNullability)
    }
    for step in steps:
        renamed = (_names(step) or ((), (), ()))[2]
        relations = _creates(step) | {(n[1], n[2]) for n in renamed if n[0] == "rel"}
        out += [
            FreeName(schema, None, name)
            for schema, name in sorted(relations)
            if re.search(r"_seq\d*$", name)
        ]
        match step:
            case (
                AddCheck(schema=schema, table=table, check={"name": name})
                | AddUnique(schema=schema, table=table, unique={"name": name})
                | AddForeignKey(schema=schema, table=table, foreign_key={"name": name})
                | AddPrimaryKey(schema=schema, table=table, primary_key={"name": name})
                | RenameConstraint(schema=schema, table=table, new=name)
            ) if re.search(r"_not_null\d*$", name) and (
                (schema, table) not in handled and (schema, table, name) not in later
            ):
                out.append(FreeName(schema, table, name))
            case _:
                pass
        out.append(step)
    return out


def _check_sequence_names(old: Snapshot, new: Snapshot, steps: Sequence[Step]) -> None:
    """Refuse a relation created after a sequence of its name, and an enum of that name. Only
    what surely fails: a relation that had the name before gives the sequence another."""
    taken = {n for t in old["tables"].values() for n in _own_names(t)}
    for view in old.get("views", {}).values():
        taken |= {(view["schema"], n) for n in (view["name"], *view.get("indexes", {}))}
    for step in steps:
        if (names := _names(step)) is not None:
            taken |= {(n[1], n[2]) for n in names[2] if n[0] == "rel"}
    enums = {(e["schema"], e["name"]) for e in new["enums"].values()}
    made: dict[tuple[str, str], str] = {}
    for step in steps:
        made |= {n: c for n, c in _sequences(step).items() if n not in taken}
        created = _creates(step)
        for schema, name in sorted((created | enums) & made.keys()):
            raise SchemaError(
                f"{made[schema, name]} makes a sequence named {name!r} in schema {schema!r}, and "
                "something else there has that name; PostgreSQL needs a name for each: rename one"
            )
        taken |= created


def _order_reused_names(old: Snapshot, old_tables: Mapping[str, TableSnap], plan: _Plan) -> None:
    """Tables, views, indexes and materialized views share one name space per schema (F05,
    G38). A table whose drop frees a name the migration takes is dropped early, before the
    creates; when the name is one of its indexes or keys, only that goes early (H13, H14).
    An index or key renamed onto a freed name is renamed after the drops, and so is a
    constraint renamed onto a dropped constraint's name (H16)."""

    taken: set[tuple[str, str]] = set()
    freed: set[tuple[str, str]] = set()
    dropped: set[tuple[str, str, str]] = set()  # checks and foreign keys, per table
    for step in plan.steps():
        taken |= _creates(step)
        match step:
            case DropTable(schema=schema, name=name):
                freed |= _own_names(old_tables[key(schema, name)])
            case DropView(schema=schema, name=name):
                indexes = old.get("views", {})[key(schema, name)].get("indexes", {})
                freed |= {(schema, n) for n in {name, *indexes}}
            case DropIndex(schema=schema, name=name):
                freed.add((schema, name))
            case DropConstraint(schema=schema, table=table_name, name=name, kind=dropped_kind):
                was = old_tables[key(schema, table_name)]
                # Not a foreign key renamed, then dropped by its new name to be added again.
                if name in {*was["checks"], *was["foreign_keys"]}:
                    dropped.add((schema, table_name, name))
                if dropped_kind in ("primary_key", "unique"):
                    freed.add((schema, name))
            case _:
                pass
    late = [
        s
        for s in plan.renames
        if isinstance(s, RenameIndex | RenameConstraint)
        and (
            (s.schema, s.new) in freed
            or (isinstance(s, RenameConstraint) and (s.schema, s.table, s.new) in dropped)
        )
    ]
    # A rename onto a name a late rename vacates is late too (H17).
    while more := [
        s
        for s in plan.renames
        if isinstance(s, RenameIndex | RenameConstraint)
        and s not in late
        and (s.schema, s.new) in {(t.schema, t.old) for t in late}
    ]:
        late += more
    taken |= {(s.schema, s.new) for s in late}
    plan.renames = _order_renames([s for s in plan.renames if s not in late])
    plan.late_renames = _order_renames(late)
    for drops in (plan.drop_tables, plan.drop_replaced):
        for step in list(drops):
            if not isinstance(step, DropTable):
                continue
            table = old_tables[key(step.schema, step.name)]
            # A replaced table's own name goes to the view that is created after its drop.
            if drops is plan.drop_tables and (step.schema, step.name) in taken:
                drops.remove(step)
                plan.drop_early.append(step)
                continue
            # The table can still be in use until its drop (a default naming its sequence).
            for n in sorted(_relation_names(table)):
                if (step.schema, n) not in taken:
                    continue
                if n in table["indexes"]:
                    plan.drop_early.append(DropIndex(step.schema, n))
                else:
                    kind: ConstraintKind = "unique" if n in table["uniques"] else "primary_key"
                    plan.drop_early.append(_drop_constraint(table, n, kind))


type _Name = tuple[str, ...]
type _Names = tuple[set[_Name], set[_Name], set[_Name]]


def _names(step: Step) -> _Names | None:
    """What a rename needs to exist (a table under its new name), the names it vacates and
    the names it takes; ``None`` for a step that keeps its place among the others."""
    match step:
        case RenameTable(schema=schema, old=old, new=new):
            return (
                {("table", schema, old)},
                {("rel", schema, old)},
                {
                    ("rel", schema, new),
                    ("table", schema, new),
                },
            )
        case SetTableSchema(schema=schema, name=name, new_schema=new_schema):
            return (
                {("table", schema, name)},
                {("rel", schema, name)},
                {
                    ("rel", new_schema, name),
                    ("table", new_schema, name),
                    ("schema", new_schema),  # its indexes are there now
                },
            )
        case RenameColumn(schema=schema, table=table):
            return {("table", schema, table)}, set(), set()
        case RenameConstraint(schema=schema, table=table, old=old, new=new):
            # A key's index is renamed with it; a check or foreign key has none, and only
            # its order among the renames is fixed by counting it.
            return (
                {("table", schema, table)},
                {("con", schema, table, old), ("rel", schema, old)},
                {("con", schema, table, new), ("rel", schema, new)},
            )
        case RenameIndex(schema=schema, old=old, new=new):
            return {("schema", schema)}, {("rel", schema, old)}, {("rel", schema, new)}
        case _:
            return None


def _order_renames(steps: Sequence[Step]) -> list[Step]:
    """Each rename after the ones that vacate its new name (H17), and after the ones that
    give the table it names its name; otherwise as listed. A cycle (two indexes swapping
    names) goes through a temporary name."""
    pending: list[tuple[Step, _Names | None]] = [(s, _names(s)) for s in steps]
    out: list[Step] = []
    taken = {
        key(s.schema, n)
        for s in steps
        if isinstance(s, RenameIndex | RenameConstraint)
        for n in (s.old, s.new)
    }

    def before(i: int, a: _Names | None, j: int, b: _Names | None) -> bool:
        if a is None or b is None:
            return i < j
        if i < j and a[2] & b[0]:
            return True
        # The name b takes is the one a vacates, unless b made what a renames (a move,
        # then a rename in the new schema).
        return bool(a[1] & b[2]) and not (j < i and b[2] & a[0])

    while pending:
        after = [
            [j for j, (_, b) in enumerate(pending) if j != i and before(i, a, j, b)]
            for i, (_, a) in enumerate(pending)
        ]
        waiting = [0] * len(pending)
        for js in after:
            for j in js:
                waiting[j] += 1
        ready = [j for j, n in enumerate(waiting) if n == 0]
        heapq.heapify(ready)
        done: set[int] = set()
        while ready:
            i = heapq.heappop(ready)
            out.append(pending[i][0])
            done.add(i)
            for j in after[i]:
                waiting[j] -= 1
                if waiting[j] == 0:
                    heapq.heappush(ready, j)
        pending = [p for j, p in enumerate(pending) if j not in done]
        for j, (step, _) in enumerate(pending):
            if not isinstance(step, RenameIndex | RenameConstraint):
                continue
            aside = _temporary_enum_name(step.schema, step.old, taken)
            first = dataclasses.replace(step, new=aside)
            names = _names(first)
            if not any(before(i, a, j, names) for i, (_, a) in enumerate(pending) if i != j):
                taken.add(key(step.schema, aside))
                out.append(first)
                rest = dataclasses.replace(step, old=aside)
                pending[j] = (rest, _names(rest))
                break
        else:
            if pending:
                raise MigrationError(f"cannot order {[s.describe() for s, _ in pending]}")
    return out


# -- views, policies ----------------------------------------------------------------


def _identifier(token: str) -> str:
    return token[1:-1].replace('""', '"') if token.startswith('"') else token


def _mentions(
    text: str | None, names: Iterable[str], types: set[tuple[str, str]] | None = None
) -> bool:
    """Match SQL identifiers, ignoring comments and literal contents. A type can
    share its name with an unrelated column, so check the cast context too."""
    targets = set(names)
    if not text or not (targets or types):
        return False
    tokens = list(expression_tokens(text))
    # A regtype/regclass constant stores an object ID, so its quoted text
    # can also name a dependency. Allow schema prefixes and escaped names.
    for kind, candidates in (
        ("regtype", {t for _, t in types} if types else set[str]()),
        ("regclass", targets),
    ):
        if candidates and (kind in tokens or f'"{kind}"' in tokens):
            unescaped = text.replace('""', '"').replace("''", "'").lower()
            if any(name.lower() in unescaped for name in candidates):
                return True
    for i, token in enumerate(tokens):
        name = _identifier(token)
        if name in targets:
            return True
        if not types:
            continue
        # ::schema.type, CAST(x AS type), type 'literal' and type(x).
        qualified = i >= 2 and tokens[i - 1] == "."
        start = i - 2 if qualified else i
        if not (
            (start and tokens[start - 1] in ("::", "as"))
            or (i + 1 < len(tokens) and tokens[i + 1] in ("'", "("))
        ):
            continue
        if qualified:
            if (_identifier(tokens[start]), name) in types:
                return True
        elif any(name == t for _, t in types):
            return True
    return False


def _empty_like(table: TableSnap) -> TableSnap:
    return TableSnap(
        schema=table["schema"],
        name=table["name"],
        columns={},
        primary_key=None,
        uniques={},
        checks={},
        foreign_keys={},
        indexes={},
    )


def _diff_comments(before: TableSnap, after: TableSnap, plan: _Plan) -> None:
    """``COMMENT ON`` for the table and every column whose comment changed (a new column has
    no old comment, so its comment is set too). Comments on dropped objects go with them."""
    schema, name = after["schema"], after["name"]
    if (before.get("comment") or None) != (after.get("comment") or None):  # '' removes one
        plan.comments.append(SetTableComment(schema, name, after.get("comment")))
    for cname, column in after["columns"].items():
        old = before["columns"].get(cname)
        old_comment = old.get("comment") if old is not None else None
        if (old_comment or None) != (column.get("comment") or None):
            plan.comments.append(SetColumnComment(schema, name, cname, column.get("comment")))


def _diff_roles(old: Snapshot, new: Snapshot, plan: _Plan, drop_unlisted: bool) -> None:
    before, after = old.get("roles", {}), new.get("roles", {})
    for name, role in after.items():
        prev = before.get(name)
        if prev is None:
            plan.roles.append(CreateRole(role))
        elif prev != role:
            plan.roles.append(AlterRole(role))
    # A live database lists every role on the server: only roles a previous snapshot
    # managed are ever dropped. Not one a policy still names, nor one now declared
    # existing=True: something else manages it (F06).
    named = {
        r
        for t in new["tables"].values()
        for p in t.get("policies", {}).values()
        for r in p["roles"]
    }
    named.update(new.get("existing_roles", []))
    if drop_unlisted:
        plan.drop_roles += [DropRole(n) for n in before if n not in after and n not in named]


def _changed_tables(plan: _Plan) -> set[str]:
    """Names of tables and columns whose drop or type change a view (or a policy) that
    uses them would block."""
    names: set[str] = set()
    for step in [
        *plan.drop_tables,
        *plan.drop_replaced,
        *plan.drop_early,
        *plan.drop_columns,
        *plan.drop_rebuilt,
        *plan.alter_columns,
    ]:
        match step:
            case DropTable(name=name):
                names.add(name)
            case DropColumn(table=table, name=name):
                names |= {table, name}
            case AlterColumnType(table=table, column=column):
                names |= {table, column}
            # A COLLATE change is a type change to PostgreSQL: a view blocks it too (B12).
            case AlterColumnCollation(table=table, column=column):
                names |= {table, column}
            # Before PostgreSQL 17 a new expression drops the column and adds it again (K7-5).
            case AlterColumnGenerated(table=table, column=column) if step.old and step.new:
                names |= {table, column}
            case _:
                pass
    # Old snapshots still use the names from before a rename.
    for step in plan.renames:
        match step:
            case RenameColumn(table=table, old=old, new=new) if {table, new} & names:
                names.add(old)
            case RenameTable(old=old, new=new) if new in names:
                names.add(old)
            case _:
                pass
    return names


def _view_key(v: ViewSnap, expressions: bool) -> tuple[str, bool, bool, bool, str | None]:
    # Options too (K6): a change re-creates the view with them.
    return (
        v["definition"] if expressions else "",
        v["materialized"],
        v.get("security_invoker", False),
        v.get("security_barrier", False),
        v.get("check_option"),
    )


def _diff_views(
    old: Snapshot,
    new: Snapshot,
    plan: _Plan,
    touched: set[str],
    expressions: bool,
    written: Snapshot,
) -> set[str]:
    """Views are dropped and created again, never altered: CREATE OR REPLACE VIEW cannot
    remove or retype columns. Their privileges, owner and comment are kept across that.
    Returns the names of views that are dropped."""
    before, after = old.get("views", {}), new.get("views", {})
    redo = {
        k
        for k, v in before.items()
        if k not in after or _view_key(after[k], expressions) != _view_key(v, expressions)
    }
    # PostgreSQL expands * once, when it creates the view: a column its table gains (or
    # renames) is not in the view until that is made again (M4).
    wider = {
        s.table
        for s in [*plan.add_columns, *plan.add_rebuilt, *plan.renames]
        if isinstance(s, AddColumn | RenameColumn)
    }
    redo |= {
        k
        for k, v in written.get("views", {}).items()
        if k in before and selects_star(v["definition"]) and _mentions(v["definition"], wider)
    }
    names = set(touched)
    # A view can depend on a replaced enum directly, without reading a table (S46).
    for step in plan.enums:
        if isinstance(step, ReplaceEnum):
            replaced = enum_type(step.enum["schema"], step.enum["name"])
            redo.update(
                k
                for k, view in before.items()
                if any(c["type"].removesuffix("[]") == replaced for c in view["columns"].values())
            )
    while True:  # views using what changes, and views using those
        names |= {before[k]["name"] for k in redo}
        more = {
            k
            for k, v in before.items()
            if k not in redo and _mentions(v["definition"], names, plan.replaced_types)
        }
        if not more:
            break
        redo |= more
    for k in reversed(_view_order(before, [k for k in before if k in redo])):
        v = before[k]
        if k in after:
            plan.drop_views.append(SaveGrants(v["schema"], v["name"]))
        plan.drop_views.append(DropView(v["schema"], v["name"], v["materialized"]))
    for k in _view_order(after, [k for k in after if k in redo or k not in before]):
        v = after[k]
        plan.create_views.append(CreateView(v))
        plan.create_views += [
            CreateIndex(v["schema"], v["name"], i) for i in v.get("indexes", {}).values()
        ]
        if k in before:
            plan.create_views.append(RestoreGrants(v["schema"], v["name"], v["materialized"]))
    for k, v in after.items():
        prev = before.get(k)
        if prev is not None and k not in redo:
            _diff_view_indexes(prev, v, plan, expressions)
    return {before[k]["name"] for k in redo}


def _view_order(views: Mapping[str, ViewSnap], keys: Iterable[str]) -> list[str]:
    """``keys`` of views, those another one uses first (K4-9). Stable; a cycle keeps the
    given order. Any mention of a view's name counts as a use, unless that makes a cycle (a
    column can have a view's name): then only the relations the queries read do."""

    def reads(k: str, other: str) -> bool:
        schema, name = views[other]["schema"], views[other]["name"]
        return bool({(None, name), (schema, name)} & relations(views[k]["definition"]))

    pending, done = list(keys), list[str]()
    while pending:
        names = {k: views[k]["name"] for k in pending}
        ready = [
            k
            for k in pending
            if not _mentions(views[k]["definition"], [n for o, n in names.items() if o != k])
        ]
        ready = (
            ready
            or [k for k in pending if not any(reads(k, o) for o in pending if o != k)]
            or pending[:1]
        )
        done += ready
        pending = [k for k in pending if k not in ready]
    return done


_IDENT = r'(?:"(?:[^"]|"")+"|[^\W\d][\w$]*)'
# In an index's key list: what is kept as it is (a string, a COLLATE name, a quoted name), a
# bracket, or an operator class with its schema, right after the key it is for.
_OPCLASS = re.compile(
    rf"""'(?:[^']|'')*'|\bCOLLATE\s+{_IDENT}(?:\.{_IDENT})?|(?P<bracket>[()\[\]])"""
    rf"""|(?<=[\w)"$]\s){_IDENT}\.(?P<name>{_IDENT})|{_IDENT}""",
    re.IGNORECASE,
)


def _bare_opclasses(index: IndexSnap) -> IndexSnap:
    """``index`` with its operator classes named without their schema."""
    depth = 0

    def bare(match: re.Match[str]) -> str:
        nonlocal depth
        if match["bracket"]:
            depth += 1 if match[0] in "([" else -1
        return match["name"] if match["name"] and depth == 0 else match[0]

    index = copy.copy(index)
    if "opclasses" in index:
        ops = index["opclasses"]
        index["opclasses"] = [op and _OPCLASS.sub(bare, f"c {op}")[2:] for op in ops]
    if "expression" in index:
        index["expression"] = _OPCLASS.sub(bare, index["expression"])
    return index


def _same_index(a: IndexSnap, b: IndexSnap, expressions: bool) -> bool:
    if _invalid(a) == "failed":  # there, but not doing its work: made again
        return False
    if any(a.get(k) != b.get(k) for k in ("unique", "method", "options", "nulls_not_distinct")):
        return False
    text = ("columns", "opclasses", "expression", "where")
    # An older mizzle pulled an operator class without its schema: no difference from the
    # same name with one.
    if any(
        all(x.get(k) == y.get(k) for k in text)
        for x, y in ((a, b), (_bare_opclasses(a), b), (a, _bare_opclasses(b)))
    ):
        return True
    if expressions or a["name"] != b["name"]:
        return False
    # The database reformats expressions, writes a key that is a plain column as one and
    # leaves out a default operator class: compare only what cannot differ by that (M6).
    return (a["where"] is None) == (b["where"] is None) and (
        "expression" in a or "expression" in b or a["columns"] == b["columns"]
    )


def _diff_view_indexes(old: ViewSnap, new: ViewSnap, plan: _Plan, expressions: bool) -> None:
    schema, name = new["schema"], new["name"]
    # As a table's indexes (M2): the database reformats predicates and expressions.
    _diff_named(
        old.get("indexes", {}),
        new.get("indexes", {}),
        lambda a, b: _same_index(a, b, expressions),
        _index_drop(schema, old.get("indexes", {}), new.get("indexes", {}), plan),
        lambda i: plan.create_indexes.append(CreateIndex(schema, name, i)),
        lambda a, b: plan.renames.append(RenameIndex(schema, a, b)),
    )


def _same_policy(a: PolicySnap, b: PolicySnap, expressions: bool) -> bool:
    if expressions:
        return a == b
    # The database reformats the conditions: only whether they are there counts.
    return (a["using"] is None, a["with_check"] is None) == (
        b["using"] is None,
        b["with_check"] is None,
    ) and a == {**b, "using": a["using"], "with_check": a["with_check"]}


def _diff_security(
    old: TableSnap, new: TableSnap, plan: _Plan, touched: set[str], expressions: bool
) -> None:
    """Row-level security and policies of a table."""
    schema, name = new["schema"], new["name"]
    off = {"enabled": False, "force": False}
    old_rls, new_rls = old.get("rls", off), new.get("rls", off)
    if old_rls != new_rls:
        plan.rls.append(SetRowLevelSecurity(schema, name, new_rls["enabled"], new_rls["force"]))

    old_policies, new_policies = old.get("policies", {}), new.get("policies", {})
    for pname, policy in new_policies.items():
        prev = old_policies.get(pname)
        if prev is None:
            plan.create_policies.append(CreatePolicy(schema, name, policy))
            continue
        blocked = _mentions(f"{prev['using']} {prev['with_check']}", touched, plan.replaced_types)
        if _same_policy(prev, policy, expressions) and not blocked:
            continue
        if (
            not blocked
            and (prev["command"], prev["permissive"]) == (policy["command"], policy["permissive"])
            # ALTER POLICY can change an expression, but not remove it
            and (prev["using"] is None or policy["using"] is not None)
            and (prev["with_check"] is None or policy["with_check"] is not None)
        ):
            plan.create_policies.append(AlterPolicy(schema, name, policy))
        else:
            plan.drop_policies.append(DropPolicy(schema, name, pname))
            plan.create_policies.append(CreatePolicy(schema, name, policy))
    plan.drop_policies += [
        DropPolicy(schema, name, n) for n in old_policies if n not in new_policies
    ]


def _order_logged(new: Snapshot, plan: _Plan) -> None:
    """A logged table cannot reference an unlogged one (F04): SET UNLOGGED a table after
    the tables that reference it, SET LOGGED one after the tables it references."""
    refs = {
        (t["schema"], t["name"], fk["ref_schema"], fk["ref_table"])
        for t in new["tables"].values()
        for fk in t["foreign_keys"].values()
    }

    def waits(a: SetTableLogged, b: SetTableLogged) -> bool:
        if a.unlogged != b.unlogged or (a.schema, a.table) == (b.schema, b.table):
            return False
        pair = (
            (b.schema, b.table, a.schema, a.table)
            if a.unlogged
            else (a.schema, a.table, b.schema, b.table)
        )
        return pair in refs

    pending = [s for s in plan.table_options if isinstance(s, SetTableLogged)]
    done: list[Step] = []
    while pending:  # a cycle keeps the given order
        ready = [a for a in pending if not any(waits(a, b) for b in pending)] or pending[:1]
        done += ready
        pending = [a for a in pending if a not in ready]
    plan.table_options = done + [s for s in plan.table_options if not isinstance(s, SetTableLogged)]


def _recreate_dependent_fks(old_tables: dict[str, TableSnap], new: Snapshot, plan: _Plan) -> None:
    """A foreign key depends on the key it references: dropping that primary key or unique
    (or a column of it) fails while the key is in use, so drop the foreign key first and
    add it back after.
    Keys match by column set, in any order, as PostgreSQL matches them."""
    dropped: set[tuple[str, str, frozenset[str]]] = set()
    for step in plan.drop_constraints:
        if not isinstance(step, DropConstraint) or step.kind not in ("primary_key", "unique"):
            continue
        table = old_tables[key(step.schema, step.table)]
        pk = table["primary_key"]
        cols = pk["columns"] if step.kind == "primary_key" and pk else []
        if step.kind == "unique":
            cols = table["uniques"][step.name]["columns"]
        dropped.add((step.schema, step.table, frozenset(cols)))
    # A standalone unique index can back a foreign key too: DROP INDEX fails while one
    # uses it (B11). Partial and expression indexes cannot.
    for step in plan.drop_indexes:
        if not isinstance(step, DropIndex):
            continue
        for table in old_tables.values():
            index = table["indexes"].get(step.name)
            if (
                table["schema"] == step.schema
                and index is not None
                and index["unique"]
                and index["where"] is None
                and "expression" not in index
            ):
                dropped.add((table["schema"], table["name"], frozenset(index["columns"])))
    # Columns dropped and added again (made generated...): DROP COLUMN fails while a foreign
    # key references them.
    rebuilt = {(s.schema, s.table, s.name) for s in plan.drop_rebuilt if isinstance(s, DropColumn)}
    # Columns of another type (text -> uuid): a foreign key between that and the old type of
    # the other side cannot be implemented while both are converted (F01).
    rebuilt |= {
        (s.schema, s.table, s.column)
        for s in plan.alter_columns
        if isinstance(s, AlterColumnType)
        and _TYPMOD.sub("", s.old_type) != _TYPMOD.sub("", s.new_type)
    }
    # And of another collation, which is part of the type (G39).
    rebuilt |= {
        (table["schema"], table["name"], c)
        for k, table in new["tables"].items()
        if (before := old_tables.get(k)) is not None
        for c, column in table["columns"].items()
        if c in before["columns"]
        and before["columns"][c].get("collation") != column.get("collation")
    }
    added = {
        (s.schema, s.table, s.foreign_key["name"])
        for s in plan.add_fks
        if isinstance(s, AddForeignKey)
    }
    for k, table in new["tables"].items():
        before = old_tables.get(k)
        for name, fk in table["foreign_keys"].items():
            ref = (fk["ref_schema"], fk["ref_table"], frozenset(fk["ref_columns"]))
            uses_rebuilt = any(
                (fk["ref_schema"], fk["ref_table"], c) in rebuilt for c in fk["ref_columns"]
            ) or any((table["schema"], table["name"], c) in rebuilt for c in fk["columns"])
            if before is None:
                continue
            # Renamed (RENAME CONSTRAINT runs first) still counts as existing, and so does
            # one whose not_valid changes (G36): it is added again in its new state.
            same = _without_not_valid(_without_name(fk))
            if not any(
                _without_not_valid(_without_name(f)) == same
                for f in before["foreign_keys"].values()
            ):
                continue
            if ref not in dropped and not uses_rebuilt:
                continue
            if (table["schema"], table["name"], name) in added:
                continue
            plan.drop_fks.append(
                DropConstraint(table["schema"], table["name"], name, "foreign_key")
            )
            plan.add_fks = [  # ADD validates it, or keeps it NOT VALID (G36)
                s
                for s in plan.add_fks
                if s != ValidateConstraint(table["schema"], table["name"], name)
            ]
            plan.add_fks.append(AddForeignKey(table["schema"], table["name"], fk))
