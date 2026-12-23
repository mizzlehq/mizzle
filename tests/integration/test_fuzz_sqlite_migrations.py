"""Random schemas through the SQLite migration engine.

A: empty -> schema: the database has exactly that schema.
B: schema S1 with rows -> random change S2: no drift, the same schema as a new database
   gets, kept columns hold the same values, and no row lost the row it refers to.
C: a change the rows do not allow is refused, and leaves the database as it was.
"""

import asyncio
import contextlib
import copy
import datetime as dt
import os
import types
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import cast

from hypothesis import HealthCheck, event, example, given, note, reject, settings
from hypothesis import strategies as st

from mizzle import Database, Table, check, foreign_key, index, primary_key, sql, unique
from mizzle import sqlite as lite
from mizzle import unique_index as uindex
from mizzle.core.errors import DatabaseError, MigrationError
from mizzle.core.schema.column import ColumnBase, Computed, ReferentialAction
from mizzle.core.schema.constraints import Constraint
from mizzle.core.snapshot import Snapshot, empty_snapshot
from mizzle.dialects.base import Connection
from mizzle.dialects.sqlite.ddl import quote
from mizzle.kit.diff import RenameKind, diff
from mizzle.kit.migrate import apply_statements, migration_lock
from mizzle.kit.snapshot import build_snapshot

dialect = lite.SQLiteDialect()
EMPTY = empty_snapshot("sqlite")


@dataclass(frozen=True)
class Kind:
    make: Callable[[], ColumnBase]
    defaults: tuple[object, ...]
    samples: tuple[str, str, str]  # SQL literals
    strict: bool = True  # allowed in a STRICT table


KINDS: dict[str, Kind] = {
    "integer": Kind(lite.integer, (0, -7, sql("(1 + 2)")), ("1", "2", "-3")),
    "text": Kind(lite.text, ("", "it's", "5", sql("lower('X')")), ("'a'", "'7'", "'it''s'")),
    "real": Kind(lite.real, (1.5, -0.25), ("1.5", "2.0", "-3.25")),
    "boolean": Kind(lite.boolean, (True, False), ("1", "0", "1"), strict=False),
    "blob": Kind(lite.blob, (b"\x00\xff",), ("X'01'", "X'00'", "X''")),
    "date": Kind(
        lite.date,
        (dt.date(2020, 1, 2), sql("CURRENT_DATE")),
        ("'2020-01-01'", "'2021-02-03'", "'1999-12-31'"),
        strict=False,
    ),
    "timestamp": Kind(
        lite.timestamp,
        (dt.datetime(2020, 1, 2, 3, 4, 5), sql("CURRENT_TIMESTAMP")),
        ("'2020-01-01 10:00:00'", "'2021-02-03 11:00:00.500000'", "'1999-12-31 23:59:59'"),
        strict=False,
    ),
    "json": Kind(
        lite.json[object], ({"a": 1}, [1, "x"]), ("'{\"a\":1}'", "'[1]'", "'5'"), strict=False
    ),
    "untyped": Kind(lite.untyped, (3, "x"), ("1", "'a'", "X'02'"), strict=False),
}
TABLE_NAMES = ["alpha", "Beta", "odd name", "select", 'q"t']
COLUMN_NAMES = ["a", "b", "C d", "order", "rowid", "é"]
ACTIONS: list[ReferentialAction | None] = [None, "cascade", "restrict", "set null", "no action"]


# -- the schema as plain data ----------------------------------------------------------


@dataclass
class Col:
    name: str
    kind: str
    uid: str  # stays the same when the column is renamed
    not_null: bool = False
    default: int | None = None
    unique: bool = False
    source: str | None = None  # uid: a generated column that reads this one
    stored: bool = True


@dataclass
class Idx:
    name: str
    cols: list[str]  # uids, as everywhere below
    unique: bool = False
    where: str | None = None
    lower: bool = False


@dataclass
class Fk:
    col: str
    ref: str  # table uid
    on_delete: ReferentialAction | None
    on_update: ReferentialAction | None


@dataclass
class Tbl:
    name: str
    uid: str
    cols: list[Col]
    pk: list[str] = field(default_factory=list[str])  # [] : the "id" column
    serial: bool = False
    checks: list[str] = field(default_factory=list[str])
    uniques: list[list[str]] = field(default_factory=list[list[str]])
    indexes: list[Idx] = field(default_factory=list[Idx])
    fks: list[Fk] = field(default_factory=list[Fk])
    strict: bool = False
    without_rowid: bool = False

    def col(self, uid: str) -> Col | None:
        return next((c for c in self.cols if c.uid == uid), None)

    def name_of(self, uid: str) -> str:
        found = self.col(uid)
        assert found is not None
        return found.name


type Spec = list[Tbl]


def by_uid(spec: Spec, uid: str) -> Tbl | None:
    return next((t for t in spec if t.uid == uid), None)


def sanitize(spec: Spec) -> Spec:
    """Drop what a random edit left invalid."""
    index_names: set[str] = set()
    for t in spec:
        t.cols = [c for i, c in enumerate(t.cols) if c.name not in [d.name for d in t.cols[:i]]]
        plain = {c.uid for c in t.cols if c.source is None}
        for c in t.cols:
            if c.source is not None and c.source not in plain:
                c.source = None
            if c.source is not None:
                c.kind, c.default, c.not_null = "text", None, False
            if c.default is not None and c.default >= len(KINDS[c.kind].defaults):
                c.default = None
        plain = {c.uid for c in t.cols if c.source is None}
        every = {c.uid for c in t.cols}
        t.pk = t.pk if set(t.pk) <= plain else []
        for c in t.cols:
            c.not_null = c.not_null or c.uid in t.pk
        t.serial = t.serial and not t.pk
        t.without_rowid = t.without_rowid and not t.serial
        t.strict = t.strict and all(KINDS[c.kind].strict for c in t.cols)
        t.checks = [u for u in t.checks if u in every]
        t.uniques = [u for u in t.uniques if set(u) <= every]
        indexes: list[Idx] = []
        for i in t.indexes:
            if i.where not in every:
                i.where = None
            if set(i.cols) <= every and i.name not in index_names:
                index_names.add(i.name)
                indexes.append(i)
        t.indexes = indexes
        t.fks = [
            f
            for n, f in enumerate(t.fks)
            if f.col in plain
            and (c := t.col(f.col)) is not None
            and c.kind == "integer"
            and (target := by_uid(spec, f.ref)) is not None
            and not target.pk
            and f.col not in [g.col for g in t.fks[:n]]
        ]
    return spec


def build(spec: Spec) -> list[type[Table]]:
    classes: dict[str, type[Table]] = {}

    def ref_id(f: Fk) -> Callable[[], list[ColumnBase]]:
        return lambda: [classes[f.ref].__table__.columns["id"]]

    def table(t: Tbl) -> type[Table]:
        attrs: dict[str, object] = {}
        if not t.pk:
            attrs["id"] = (lite.serial() if t.serial else lite.integer()).primary_key()
        for n, c in enumerate(t.cols):
            col = KINDS[c.kind].make()
            col.name = c.name
            col.nullable, col.is_unique = not c.not_null, c.unique
            if c.source is not None:
                text = f"typeof({quote(t.name_of(c.source))}) || '-- x'"
                col.computed, col.generated = Computed(sql(text), stored=c.stored), True
            elif c.default is not None:
                col.default_value = KINDS[c.kind].defaults[c.default]
            attrs[f"c{n}"] = col

        def config(cls: type[Table]) -> list[Constraint]:
            cols = {c.uid: cls.__table__.columns[f"c{n}"] for n, c in enumerate(t.cols)}
            out: list[Constraint] = [primary_key(*(cols[u] for u in t.pk))] if t.pk else []
            out += [unique(*(cols[u] for u in us)) for us in t.uniques]
            for u in t.checks:
                out.append(check(f"{t.uid}_{u}_ck", sql(f"length({quote(t.name_of(u))}) < 99")))
            for i in t.indexes:
                ix = uindex(i.name) if i.unique else index(i.name)
                first = quote(t.name_of(i.cols[0]))
                ix = ix.on(sql(f"lower({first})")) if i.lower else ix.on(*(cols[u] for u in i.cols))
                if i.where is not None:
                    ix = ix.where(sql(f"{quote(t.name_of(i.where))} IS NOT NULL"))
                out.append(ix)
            for f in t.fks:
                out.append(
                    foreign_key(
                        [cols[f.col]], ref_id(f), on_delete=f.on_delete, on_update=f.on_update
                    )
                )
            return out

        attrs["config"] = classmethod(config)
        options = {"strict": t.strict, "without_rowid": t.without_rowid}
        kwargs = {"name": t.name, "storage": {k: v for k, v in options.items() if v}}
        made = types.new_class(f"T_{t.uid}", (Table,), kwargs, lambda ns: ns.update(attrs))
        return cast(type[Table], made)

    for t in spec:
        classes[t.uid] = table(t)
    return list(classes.values())


def snapshot_of(spec: Spec) -> Snapshot:
    return build_snapshot(build(spec), dialect)


# -- strategies ------------------------------------------------------------------------


@st.composite
def columns(draw: st.DrawFn, uid: str) -> Col:
    return Col(
        draw(st.sampled_from(COLUMN_NAMES)),
        draw(st.sampled_from(sorted(KINDS))),
        uid,
        not_null=draw(st.booleans()),
        default=draw(st.none() | st.integers(0, 3)),
        unique=draw(st.integers(0, 5)) == 0,
    )


def some(draw: st.DrawFn, t: Tbl) -> str:
    return draw(st.sampled_from([c.uid for c in t.cols]))


def add_object(draw: st.DrawFn, spec: Spec, t: Tbl) -> None:
    match draw(st.sampled_from(["index", "index", "check", "unique", "fk", "fk", "generated"])):
        case "index":
            cols = draw(st.lists(st.sampled_from([c.uid for c in t.cols]), min_size=1, unique=True))
            t.indexes.append(
                Idx(
                    f"ix {draw(st.integers(0, 4))}",
                    cols,
                    unique=draw(st.integers(0, 3)) == 0,
                    where=draw(st.none() | st.sampled_from(cols)),
                    lower=draw(st.booleans()),
                )
            )
        case "check":
            t.checks = [*{*t.checks, some(draw, t)}]
        case "unique":
            pair = [some(draw, t), some(draw, t)]
            if len(set(pair)) == 2 and pair not in t.uniques:
                t.uniques.append(pair)
        case "fk":
            col = t.col(some(draw, t))
            assert col is not None
            col.kind, col.source = "integer", None
            ref = draw(st.sampled_from([o.uid for o in spec]))
            t.fks.append(
                Fk(col.uid, ref, draw(st.sampled_from(ACTIONS)), draw(st.sampled_from(ACTIONS)))
            )
        case _:
            col = t.col(some(draw, t))
            assert col is not None
            col.source, col.stored = some(draw, t), draw(st.booleans())


@st.composite
def tables(draw: st.DrawFn, name: str, uid: str) -> Tbl:
    count = draw(st.integers(1, 4))
    t = Tbl(name, uid, [draw(columns(f"{uid}{i}")) for i in range(count)])
    if draw(st.integers(0, 3)) == 0:
        t.pk = draw(st.lists(st.sampled_from([c.uid for c in t.cols]), max_size=2, unique=True))
    t.serial = draw(st.booleans())
    t.strict = draw(st.integers(0, 3)) == 0
    t.without_rowid = draw(st.integers(0, 4)) == 0
    return t


@st.composite
def schemas(draw: st.DrawFn) -> Spec:
    names = draw(st.lists(st.sampled_from(TABLE_NAMES), min_size=1, max_size=3, unique=True))
    spec = [draw(tables(name, f"t{i}")) for i, name in enumerate(names)]
    for t in spec:
        for _ in range(draw(st.integers(0, 4))):
            add_object(draw, spec, t)
    return sanitize(spec)


EDITS = [
    "add",
    "drop",
    "change",
    "rename",
    "order",
    "object",
    "unobject",
    "unobject",
    "key",
    "options",
    "table",
    "untable",
    "retable",
]


@st.composite
def evolutions(draw: st.DrawFn) -> tuple[Spec, Spec]:
    before = draw(schemas())
    spec = copy.deepcopy(before)
    for step in range(draw(st.integers(1, 4))):
        t = draw(st.sampled_from(spec))
        used = {c.name for c in t.cols}
        free_col = [n for n in COLUMN_NAMES if n not in used]
        free_table = [n for n in TABLE_NAMES if n not in [o.name for o in spec]]
        i = draw(st.integers(0, len(t.cols) - 1))
        match draw(st.sampled_from(EDITS)):
            case "add" if free_col:
                new = replace(draw(columns(f"n{step}")), name=draw(st.sampled_from(free_col)))
                t.cols.insert(draw(st.integers(0, len(t.cols))), new)
            case "drop" if len(t.cols) > 1:
                del t.cols[i]
            case "change":
                t.cols[i] = replace(
                    draw(columns(t.cols[i].uid)), name=t.cols[i].name, source=t.cols[i].source
                )
            case "rename" if free_col:
                t.cols[i].name = draw(st.sampled_from(free_col))
            case "order":
                t.cols = draw(st.permutations(t.cols))
            case "object":
                add_object(draw, spec, t)
            case "unobject":
                lists = [x for x in (t.indexes, t.checks, t.uniques, t.fks) if x]
                if lists:
                    draw(st.sampled_from(lists)).pop()
            case "key":
                t.pk = draw(st.sampled_from([[], [some(draw, t)]]))
            case "options":
                t.serial, t.strict = draw(st.booleans()), draw(st.booleans())
                t.without_rowid = draw(st.booleans())
            case "table" if free_table:
                spec.append(draw(tables(draw(st.sampled_from(free_table)), f"n{step}")))
            case "untable" if len(spec) > 1:
                spec.remove(t)
            case "retable" if free_table:
                t.name = draw(st.sampled_from(free_table))
            case _:
                pass
        sanitize(spec)
    return before, spec


# -- the database ----------------------------------------------------------------------


def resolver(
    s1: Spec, s2: Spec
) -> Callable[[RenameKind, str, list[str], list[str]], dict[str, str]]:
    def resolve(
        kind: RenameKind, scope: str, removed: list[str], added: list[str]
    ) -> dict[str, str]:
        if kind == "table":
            pairs = [(t.name, o.name) for t in s1 if (o := by_uid(s2, t.uid))]
        else:
            after = next(t for t in s2 if f"main.{t.name}" == scope)
            before = by_uid(s1, after.uid)
            cols = before.cols if before else []
            pairs = [(c.name, d.name) for c in cols if (d := after.col(c.uid))]
        return {old: new for old, new in pairs if old in removed and new in added}

    return resolve


async def apply(conn: Connection, old: Snapshot, new: Snapshot, s1: Spec, s2: Spec) -> None:
    statements = dialect.render(diff(old, new, resolver(s1, s2)))
    note("\n".join(s.sql for s in statements))
    async with migration_lock(conn, dialect, 5):
        await apply_statements(conn, statements)


async def fill(conn: Connection, spec: Spec) -> None:
    for turn in range(2):  # the second time, foreign keys refer to rows of the first
        for t in spec if turn == 0 else [t for t in spec if t.fks]:
            cols = [c for c in t.cols if c.source is None]
            for i in range(4):  # the last one is NULL wherever it can be
                values = [
                    KINDS[c.kind].samples[i % 3] if i < 3 or c.not_null else "NULL" for c in cols
                ]
                if turn == 0:
                    values = [
                        "NULL" if c.uid in [f.col for f in t.fks] else v
                        for c, v in zip(cols, values, strict=True)
                    ]
                names = ", ".join(quote(c.name) for c in cols)
                key = "" if t.pk or t.serial else "id, "
                value = f"{turn * 4 + i + 1}, " if key else ""
                with contextlib.suppress(DatabaseError):  # a constraint can refuse a row
                    await conn.execute(
                        f"INSERT INTO {quote(t.name)} ({key}{names}) "
                        f"VALUES ({value}{', '.join(values)})",
                        [],
                    )


type Rows = dict[str, list[tuple[object, ...]]]


async def dump(conn: Connection, spec: Spec, keep: Callable[[Tbl], list[str]]) -> Rows:
    out: Rows = {}
    for t in spec:
        if parts := keep(t):
            picked = ", ".join(f"quote({p})" for p in parts)
            rows = await conn.fetch(f"SELECT {picked} FROM {quote(t.name)}", [])
            out[t.uid] = sorted((tuple(r) for r in rows), key=repr)
    return out


def value_kind(t: Tbl, uid: str) -> str:
    found = t.col(uid)
    assert found is not None
    return found.kind


def kept(s1: Spec, s2: Spec, *, after: bool) -> Callable[[Tbl], list[str]]:
    """The columns of a table that must hold the same values before and after."""

    def columns_of(t: Tbl) -> list[str]:
        a, b = by_uid(s1, t.uid), by_uid(s2, t.uid)
        # A name that another table had is no rename to mizzle: it cannot be seen.
        if a is None or b is None:
            return []
        if a.name != b.name and (b.name in [o.name for o in s1] or a.name in [o.name for o in s2]):
            return []
        names = {c.name for c in a.cols}, {c.name for c in b.cols}
        parts = ["id"] if not a.pk and not b.pk else []

        def unseen(c: Col, d: Col) -> bool:  # a rename that mizzle cannot see
            return c.name != d.name and (d.name in names[0] or c.name in names[1])

        for c in a.cols:
            d = b.col(c.uid)
            if d is None or (c.kind, c.source) != (d.kind, d.source):
                continue
            if c.source and value_kind(a, c.source) != value_kind(b, c.source):
                continue  # a generated column follows its source
            old, new = (a.col(c.source), b.col(c.source)) if c.source else (None, None)
            if old and new and unseen(old, new):
                continue
            if unseen(c, d):
                continue
            parts.append(quote(d.name if after else c.name))
        return parts

    return columns_of


async def contents(conn: Connection) -> list[object]:
    """The whole database: definitions and rows."""
    found = await conn.fetch("SELECT type, name, sql FROM sqlite_schema ORDER BY 1, 2", [])
    out: list[object] = [tuple(r) for r in found]
    for kind, name, _ in found:
        if kind == "table":
            rows = await conn.fetch(f"SELECT * FROM {quote(str(name))}", [])
            out.append(sorted((tuple(r) for r in rows), key=repr))
    return out


SETTINGS = settings(
    max_examples=int(os.environ.get("MIZZLE_FUZZ_EXAMPLES", "200")),
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)


def one(*cols: Col, pk: str = "") -> Spec:
    return [Tbl("alpha", "t", list(cols), pk=[pk] if pk else [])]


@SETTINGS
@given(evolution=evolutions())
# SQLite 3.54 refuses ADD COLUMN "rowid".
@example((one(Col("a", "text", "a")), one(Col("a", "text", "a"), Col("rowid", "blob", "b"))))
# A NULL that becomes an INTEGER PRIMARY KEY must not turn into a new id.
@example((one(Col("a", "integer", "a")), one(Col("a", "integer", "a", not_null=True), pk="a")))
# "a" becomes "c" next to a new "a": no rename to mizzle, so "b" reads an empty "c".
@example(
    (
        one(Col("a", "blob", "a"), Col("b", "text", "b", source="a", stored=False)),
        one(Col("a", "blob", "n"), Col("c", "blob", "a"), Col("b", "text", "b", source="a")),
    )
)
def test_evolve_has_no_drift(evolution: tuple[Spec, Spec]) -> None:
    s1, s2 = evolution
    snap1, snap2 = snapshot_of(s1), snapshot_of(s2)

    try:
        dialect.render(diff(snap1, snap2, resolver(s1, s2)))
    except MigrationError as exc:  # a WITHOUT ROWID table that keeps no column
        assert "has no columns to copy" in str(exc)
        reject()

    async def check_schema(conn: Connection, want: Snapshot) -> Snapshot:
        live = await dialect.introspect(conn, ["main"])
        left = diff(live, want)
        assert left == [], [s.describe() for s in left]
        assert diff(want, live) == []
        return live

    async def scenario() -> None:
        async with (
            await Database.connect("sqlite:///:memory:") as db,
            await Database.connect("sqlite:///:memory:") as fresh,
            db.driver.acquire() as conn,
            fresh.driver.acquire() as other,
        ):
            await apply(conn, EMPTY, snap1, [], s1)
            await check_schema(conn, snap1)
            await fill(conn, s1)
            before = await contents(conn)
            rows = await dump(conn, s1, kept(s1, s2, after=False))
            try:
                await apply(conn, snap1, snap2, s1, s2)
            except (DatabaseError, MigrationError) as exc:
                event("the rows refused the change")
                note(repr(exc))
                assert await contents(conn) == before
                for t in s1:  # without rows, it must work
                    await conn.execute("PRAGMA foreign_keys = OFF", [])
                    await conn.execute(f"DELETE FROM {quote(t.name)}", [])
                    await conn.execute("PRAGMA foreign_keys = ON", [])
                await apply(conn, snap1, snap2, s1, s2)
            else:
                event("applied to rows")
                assert await dump(conn, s2, kept(s1, s2, after=True)) == rows
            assert await conn.fetch("PRAGMA foreign_key_check", []) == []
            live = await check_schema(conn, snap2)
            await apply(other, EMPTY, snap2, [], s2)
            assert diff(live, await dialect.introspect(other, ["main"])) == []

    asyncio.run(scenario())
