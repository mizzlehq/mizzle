"""Random schemas through the MySQL migration engine.

A: empty -> schema: the database has exactly that schema.
B: schema S1 with rows -> random change S2: no drift, the same schema as a new database
   gets, and kept columns hold the same values.
C: a change the rows do not allow stops at a statement. Without those rows, the rest of the
   statements finish the change, as the next ``migrate`` does.
"""

import asyncio
import contextlib
import copy
import datetime as dt
import enum
import os
import re
import types
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import cast

import pytest
from hypothesis import HealthCheck, event, given, note, reject, settings
from hypothesis import strategies as st

from mizzle import Database, Table, check, desc, foreign_key, index, primary_key, sql, unique
from mizzle import mysql as my
from mizzle import unique_index as uindex
from mizzle.core.errors import DatabaseError, SchemaError
from mizzle.core.schema.column import ColumnBase, Computed, ReferentialAction
from mizzle.core.schema.constraints import Constraint
from mizzle.core.snapshot import Snapshot, empty_snapshot
from mizzle.core.steps import Statement
from mizzle.dialects.base import Connection
from mizzle.dialects.mysql.ddl import quote
from mizzle.kit.codegen import render_schema_module
from mizzle.kit.diff import RenameKind, diff
from mizzle.kit.dsl import to_mizzle, to_snapshot
from mizzle.kit.snapshot import build_snapshot

URL = os.environ.get("MIZZLE_TEST_MYSQL_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="MIZZLE_TEST_MYSQL_URL is not set")
NAMES = tuple(os.environ.get("MIZZLE_FUZZ_DB", "mizzle_evolve") + end for end in ("", "_new"))
dialect = my.MySQLDialect()
EMPTY = empty_snapshot("mysql")


class Mood(enum.StrEnum):
    SAD = "sad"
    OK = "it's ok"


class Moods(enum.StrEnum):
    OK = "it's ok"
    SAD = "sad"
    NEW = "a,b"


@dataclass(frozen=True)
class Kind:
    make: Callable[[], ColumnBase]
    defaults: tuple[object, ...]
    samples: tuple[str, str, str]  # SQL literals
    key: bool = True  # allowed in a key


KINDS: dict[str, Kind] = {
    "integer": Kind(my.integer, (0, -7, sql("(1 + 2)")), ("1", "2", "-3")),
    "bigint": Kind(my.bigint, (5,), ("1", "2", "3000000000")),
    "unsigned": Kind(lambda: my.integer(unsigned=True), (5,), ("1", "2", "3000000000")),
    "varchar": Kind(
        lambda: my.varchar(20), ("", "it's \\", sql("lower('X')")), ("'a'", "'7'", "'it''s'")
    ),
    "short": Kind(lambda: my.varchar(4), ("5",), ("'a'", "'7'", "'9'")),
    "binary": Kind(
        lambda: my.varchar(20).collate("utf8mb4_bin"), ("x",), ("'a'", "'A'", "'it''s'")
    ),
    "text": Kind(my.text, ("", "it's"), ("'a'", "'7'", "'it''s'"), key=False),
    "double": Kind(my.double_precision, (1.5, -0.25, 1e20), ("1.5", "2.0", "-3.25")),
    "numeric": Kind(lambda: my.numeric(8, 2), (Decimal("1.5"),), ("1.5", "2", "-3.25")),
    "boolean": Kind(my.boolean, (True, False), ("1", "0", "1")),
    "blob": Kind(my.blob, (b"\x00'\xff",), ("X'01'", "X'00'", "X''"), key=False),
    "date": Kind(my.date, (dt.date(2020, 1, 2),), ("'2020-01-01'", "'2021-02-03'", "'1999-12-31'")),
    "timestamp": Kind(
        my.timestamp,
        (dt.datetime(2020, 1, 2, 3, 4, 5), sql("now(6)")),
        ("'2020-01-01 10:00:00'", "'2021-02-03 11:00:00.5'", "'1999-12-31 23:59:59'"),
    ),
    "touched": Kind(
        lambda: my.timestamp(precision=0).on_update_now(),
        (sql("now()"),),
        ("'2020-01-01 10:00:00'", "'2021-02-03 11:00:00'", "'1999-12-31 23:59:59'"),
    ),
    "json": Kind(my.json[object], ({"a": "it's"}, [1]), ("'{\"a\":1}'", "'[1]'", "'5'"), key=False),
    "mood": Kind(lambda: my.mysql_enum(Mood), (Mood.OK,), ("'sad'", "'it''s ok'", "'sad'")),
    "moods": Kind(lambda: my.mysql_enum(Moods), (Moods.NEW,), ("'sad'", "'it''s ok'", "'a,b'")),
}
TABLE_NAMES = ["alpha", "Beta", "odd name", "select", "q`t"]
COLUMN_NAMES = ["a", "A", "b", "C d", "order", "é", "x`y"]
COLLATIONS = ["utf8mb4_unicode_ci", "utf8mb4_bin"]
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
    comment: str | None = None


@dataclass
class Idx:
    name: str
    cols: list[str]  # uids, as everywhere below
    unique: bool = False
    lower: bool = False
    desc: bool = False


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
    collate: str | None = None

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
    """Drop what a random edit left invalid, or what MySQL does not have."""
    for t in spec:
        t.cols = [
            c
            for i, c in enumerate(t.cols)
            if c.name.lower() not in [d.name.lower() for d in t.cols[:i]]
        ]
        plain = {c.uid for c in t.cols if c.source is None}
        for i, c in enumerate(t.cols):
            # MySQL: a generated column can read a generated one only when it is before it.
            if c.source is not None and c.source not in plain | {d.uid for d in t.cols[:i]}:
                c.source = None
            if c.source is not None:
                c.kind, c.default, c.not_null = "varchar", None, False
            if c.default is not None and c.default >= len(KINDS[c.kind].defaults):
                c.default = None
            c.unique = c.unique and KINDS[c.kind].key
        for c in t.cols:
            # MySQL: a generated column cannot read a later one with an expression as default.
            source = t.col(c.source) if c.source is not None else None
            if source:
                source.default = None
        plain = {c.uid for c in t.cols if c.source is None}
        keyed = {c.uid for c in t.cols if KINDS[c.kind].key}
        t.pk = t.pk if set(t.pk) <= plain & keyed else []
        for c in t.cols:
            c.not_null = c.not_null or c.uid in t.pk
        t.serial = t.serial and not t.pk
        t.checks = [u for u in t.checks if u in {c.uid for c in t.cols}]
        t.uniques = [u for u in t.uniques if set(u) <= keyed]
        names: set[str] = set()
        indexes: list[Idx] = []
        for i in t.indexes:
            if set(i.cols) <= keyed and i.name not in names:
                names.add(i.name)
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
        for f in t.fks:
            c = t.col(f.col)
            assert c is not None
            # MySQL refuses these actions on a column that something else reads.
            read = f.col in t.checks or f.col in [d.source for d in t.cols]
            if read or (c.not_null and "set null" in (f.on_delete, f.on_update)):
                f.on_delete = f.on_update = None
    return spec


def build(spec: Spec) -> list[type[Table]]:
    classes: dict[str, type[Table]] = {}

    def ref_id(f: Fk) -> Callable[[], list[ColumnBase]]:
        return lambda: [classes[f.ref].__table__.columns["id"]]

    def table(t: Tbl) -> type[Table]:
        attrs: dict[str, object] = {}
        if not t.pk:
            attrs["id"] = (my.serial() if t.serial else my.integer()).primary_key()
        for n, c in enumerate(t.cols):
            col = KINDS[c.kind].make()
            col.name, col.comment_text = c.name, c.comment
            col.nullable, col.is_unique = not c.not_null, c.unique
            if c.source is not None:
                text = f"concat(char_length({quote(t.name_of(c.source))}), '-- x''')"
                col.computed, col.generated = Computed(sql(text), stored=c.stored), True
            elif c.default is not None:
                col.default_value = KINDS[c.kind].defaults[c.default]
            attrs[f"c{n}"] = col

        def config(cls: type[Table]) -> list[Constraint]:
            cols = {c.uid: cls.__table__.columns[f"c{n}"] for n, c in enumerate(t.cols)}
            out: list[Constraint] = [primary_key(*(cols[u] for u in t.pk))] if t.pk else []
            out += [unique(*(cols[u] for u in us)) for us in t.uniques]
            # Numbered over all tables: a name goes from one table to another.
            first_check = sum(len(o.checks) for o in spec[: spec.index(t)])
            for n, u in enumerate(t.checks, first_check):
                text = f"char_length({quote(t.name_of(u))}) < 99"
                out.append(check(f"ck_{n}", sql(text)))
            for i in t.indexes:
                ix = uindex(i.name) if i.unique else index(i.name)
                first, *rest = (cols[u] for u in i.cols)
                if i.lower:
                    ix = ix.on(sql(f"(char_length({quote(t.name_of(i.cols[0]))}))"), *rest)
                else:
                    ix = ix.on(desc(first) if i.desc else first, *rest)
                out.append(ix)
            for f in t.fks:
                out.append(
                    foreign_key(
                        [cols[f.col]], ref_id(f), on_delete=f.on_delete, on_update=f.on_update
                    )
                )
            return out

        attrs["config"] = classmethod(config)
        options: dict[str, object] = {"name": t.name}
        if t.collate:
            options["storage"] = {"collate": t.collate}
        made = types.new_class(f"T_{t.uid}", (Table,), options, lambda ns: ns.update(attrs))
        return cast(type[Table], made)

    for t in spec:
        classes[t.uid] = table(t)
    return list(classes.values())


# -- strategies ------------------------------------------------------------------------


@st.composite
def columns(draw: st.DrawFn, uid: str) -> Col:
    return Col(
        draw(st.sampled_from(COLUMN_NAMES)),
        draw(st.sampled_from(sorted(KINDS))),
        uid,
        not_null=draw(st.booleans()),
        default=draw(st.none() | st.integers(0, 2)),
        unique=draw(st.integers(0, 5)) == 0,
        comment=draw(st.sampled_from([None, None, "it's \\ a\nb"])),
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
                    lower=draw(st.booleans()),
                    desc=draw(st.booleans()),
                )
            )
        case "check":
            t.checks = [*dict.fromkeys([*t.checks, some(draw, t)])]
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
    t.collate = draw(st.sampled_from([None, None, *COLLATIONS]))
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
    *("add", "drop", "change", "rename", "order", "object", "unobject", "unobject"),
    *("key", "collate", "serial", "table", "untable", "retable"),
]


@st.composite
def evolutions(draw: st.DrawFn) -> tuple[Spec, Spec]:
    before = draw(schemas())
    spec = copy.deepcopy(before)
    for step in range(draw(st.integers(1, 4))):
        t = draw(st.sampled_from(spec))
        used = {c.name.lower() for c in t.cols}
        free_col = [n for n in COLUMN_NAMES if n.lower() not in used]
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
            case "collate":
                t.collate = draw(st.sampled_from(COLLATIONS))
            case "serial":
                t.serial = draw(st.booleans())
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
            after = next(t for t in s2 if f"default.{t.name}" == scope)
            before = by_uid(s1, after.uid)
            cols = before.cols if before else []
            pairs = [(c.name, d.name) for c in cols if (d := after.col(c.uid))]
        return {old: new for old, new in pairs if old in removed and new in added}

    return resolve


async def table_names(conn: Connection) -> list[str]:
    return [str(name) for (name,) in await conn.fetch("SHOW TABLES", [])]


async def clear(conn: Connection, *, drop: bool) -> None:
    await conn.execute("SET foreign_key_checks = 0", [])
    for name in await table_names(conn):
        await conn.execute(f"{'DROP TABLE' if drop else 'DELETE FROM'} {quote(name)}", [])
    await conn.execute("SET foreign_key_checks = 1", [])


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
            rows = await conn.fetch(f"SELECT {', '.join(parts)} FROM {quote(t.name)}", [])
            out[t.uid] = sorted((tuple(r) for r in rows), key=repr)
    return out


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
        for c in a.cols:
            d = b.col(c.uid)
            if d is None or (c.kind, c.source) != (d.kind, d.source):
                continue
            if c.source and (c.source, d.source) != (None, None):
                x, y = a.col(c.source), b.col(c.source)
                assert x is not None and y is not None
                if x.source or y.source:
                    continue
                if x.kind != y.kind or (x.name != y.name and x.name in names[1]):
                    continue  # a generated column follows its source
                if x.name != y.name and y.name in names[0]:
                    continue
            if not c.not_null and d.not_null:
                continue
            if c.name != d.name and (d.name in names[0] or c.name in names[1]):
                continue
            parts.append(quote(d.name if after else c.name))
        return parts

    return columns_of


async def check_schema(conn: Connection, want: Snapshot) -> Snapshot:
    live = await dialect.introspect(conn, ["default"])
    left = diff(live, want, normalized=True)
    assert left == [], [s.describe() for s in left]
    assert diff(want, live, normalized=True) == []
    return live


def parts_of(statements: list[Statement]) -> list[list[str]]:
    """MySQL lists the unique keys first: the order is not the same."""
    return [sorted(re.split(r",\s+|\n\s+", s.sql)) for s in statements]


async def written_again(conn: Connection, live: Snapshot) -> None:
    """A pulled schema says the same, as Python and as a .mizzle file."""
    module: dict[str, object] = {}
    exec(render_schema_module(live), module)
    found = [t for t in module.values() if isinstance(t, type) and issubclass(t, Table)]
    tables = [t for t in found if t is not Table]
    assert len(tables) == len(live["tables"])
    text = to_mizzle(live)
    note(text)
    for again in (build_snapshot(tables, dialect), to_snapshot(text, dialect="mysql")):
        assert diff(live, again) == []
        printed = await dialect.normalize_snapshot(conn, again)
        assert diff(live, printed) == diff(printed, live) == []


async def evolve(s1: Spec, s2: Spec) -> None:
    written1 = build_snapshot(build(s1), dialect)
    written2 = build_snapshot(build(s2), dialect)
    try:
        diff(written1, written2, resolver(s1, s2))
    except SchemaError as exc:  # another table of the same name
        assert "cannot take back a table's collate" in str(exc)
        reject()
    url = re.sub(r"/[^/]*$", "/", URL)
    async with await Database.connect(URL) as db, db.driver.acquire() as conn:
        for name in NAMES:
            await conn.execute(f"CREATE DATABASE IF NOT EXISTS {name}", [])
    async with (
        await Database.connect(url + NAMES[0]) as db,
        await Database.connect(url + NAMES[1]) as new,
        db.driver.acquire() as conn,
        new.driver.acquire() as other,
    ):
        await clear(conn, drop=True)
        await clear(other, drop=True)
        snap1 = await dialect.normalize_snapshot(conn, written1)
        snap2 = await dialect.normalize_snapshot(conn, written2)
        for statement in dialect.render(diff(EMPTY, snap1, written=written1)):
            note(statement.sql)
            await conn.execute(statement.sql, [])
        await check_schema(conn, snap1)
        await fill(conn, s1)
        rows = await dump(conn, s1, kept(s1, s2, after=False))
        # generate compares the snapshots as they are written, push the ones MySQL printed.
        statements = dialect.render(diff(snap1, snap2, resolver(s1, s2), written=written2))
        generated = dialect.render(diff(written1, written2, resolver(s1, s2)))
        assert parts_of(generated) == parts_of(statements)
        note("-- change\n" + ";\n".join(s.sql for s in statements))
        refused = False
        for statement in statements:
            try:
                await conn.execute(statement.sql, [])
            except DatabaseError as exc:
                note(repr(exc))
                refused = True
                await clear(conn, drop=False)
                await conn.execute(statement.sql, [])
        event("the rows refused the change" if refused else "applied to rows")
        if not refused:
            assert await dump(conn, s2, kept(s1, s2, after=True)) == rows
        live = await check_schema(conn, snap2)
        await written_again(conn, live)
        for statement in dialect.render(diff(EMPTY, snap2, written=written2)):
            await other.execute(statement.sql, [])
        assert diff(live, await dialect.introspect(other, ["default"]), normalized=True) == []


@settings(
    max_examples=int(os.environ.get("MIZZLE_FUZZ_EXAMPLES", "60")),
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(evolution=evolutions())
def test_evolve_has_no_drift(evolution: tuple[Spec, Spec]) -> None:
    asyncio.run(evolve(*evolution))
