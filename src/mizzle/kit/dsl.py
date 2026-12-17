"""The ``.mizzle`` schema language: a short way to write tables.

``mizzle schema app.mizzle`` turns it into a normal Python schema module, so queries stay
typed. The file is read into mizzle's own column builders, which check it and name its
constraints as for a schema written in Python::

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
"""

from __future__ import annotations

import enum
import inspect
import re
import types
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import cast, final

from mizzle import pg
from mizzle.core.errors import SchemaError
from mizzle.core.schema.column import Column, ColumnBase, ReferentialAction
from mizzle.core.schema.constraints import Constraint, index, primary_key, unique, unique_index
from mizzle.core.schema.table import Table
from mizzle.core.snapshot import Snapshot, TableSnap
from mizzle.core.sql.nodes import ExprBase
from mizzle.core.sql.raw import sql
from mizzle.dialects.postgres import PostgresDialect
from mizzle.kit.codegen import render_schema_module
from mizzle.kit.snapshot import build_snapshot

_TOKEN = re.compile(
    r"""(?P<nl>\n)|(?P<ws>[ \t\r]+)|(?P<comment>//[^\n]*)
    |(?P<str>"(?:[^"\\\n]|\\.)*"|'(?:[^'\n]|'')*')
    |(?P<num>\d+(?:\.\d+)?)|(?P<name>[A-Za-z_][A-Za-z0-9_]*)
    |(?P<op>->|@@|::|[@{}()\[\],?.:;=+*/<>!|%#~&^$-])""",
    re.VERBOSE,
)
# Common short names for the builders in mizzle.pg.
_ALIASES = {
    "int": "integer",
    "int2": "smallint",
    "int4": "integer",
    "int8": "bigint",
    "bool": "boolean",
    "float4": "real",
    "float8": "double_precision",
    "double": "double_precision",
    "decimal": "numeric",
}
_ACTIONS: dict[str, ReferentialAction] = {
    "cascade": "cascade",
    "restrict": "restrict",
    "no_action": "no action",
    "set_null": "set null",
    "set_default": "set default",
}
_RESERVED = frozenset(dir(Table))


@dataclass
class _Tok:
    kind: str
    text: str
    line: int
    start: int
    end: int


@dataclass
class _Column:
    name: str
    line: int
    type: str
    args: list[int]
    array: bool = False
    nullable: bool = False
    attrs: dict[str, str | None] = field(default_factory=dict[str, str | None])
    ref: tuple[str | None, str, str] | None = None  # (schema, table, column)


@dataclass
class _Directive:
    kind: str  # id, unique or index
    keys: str  # the text inside ( ): columns, or for an index any key list
    line: int
    attrs: dict[str, str | None] = field(default_factory=dict[str, str | None])


@dataclass
class _Table:
    name: str
    schema: str | None
    line: int
    columns: list[_Column] = field(default_factory=list[_Column])
    directives: list[_Directive] = field(default_factory=list[_Directive])


@final
class _Parser:
    def __init__(self, text: str, path: str) -> None:
        self.text, self.path, self.pos = text, path, 0
        self.toks: list[_Tok] = []
        line, at = 1, 0
        while at < len(text):
            m = _TOKEN.match(text, at)
            if m is None:
                raise self.error(line, f"unexpected character {text[at]!r}")
            kind = cast(str, m.lastgroup)
            if kind not in ("ws", "comment"):
                self.toks.append(_Tok(kind, m.group(), line, m.start(), m.end()))
            line += kind == "nl"
            at = m.end()
        self.toks.append(_Tok("eof", "", line, len(text), len(text)))

    def error(self, line: int, message: str) -> SchemaError:
        return SchemaError(f"{self.path}:{line}: {message}")

    def peek(self) -> _Tok:
        return self.toks[self.pos]

    def next(self) -> _Tok:
        tok = self.toks[self.pos]
        self.pos += tok.kind != "eof"
        return tok

    def accept(self, text: str) -> bool:
        if self.peek().text == text and self.peek().kind != "str":
            self.pos += 1
            return True
        return False

    def expect(self, text: str) -> _Tok:
        tok = self.next()
        if tok.text != text or tok.kind == "str":
            found = "end of line" if tok.kind == "nl" else repr(tok.text) or "end of file"
            raise self.error(tok.line, f"expected {text!r}, found {found}")
        return tok

    def name(self, what: str) -> _Tok:
        tok = self.next()
        if tok.kind != "name":
            raise self.error(tok.line, f"expected {what}, found {tok.text!r}")
        return tok

    def skip_lines(self) -> None:
        while self.peek().kind == "nl":
            self.pos += 1

    def raw(self) -> str:
        """The source text between balanced ( ), after the opening one."""
        depth, first = 1, self.peek()
        while True:
            tok = self.next()
            if tok.kind == "eof":
                raise self.error(first.line, "missing ')'")
            if tok.kind != "str":
                depth += (tok.text == "(") - (tok.text == ")")
            if depth == 0:
                return self.text[first.start : tok.start].strip()

    def attrs(self, into: dict[str, str | None]) -> None:
        while self.accept("@"):
            attr = self.name("an attribute")
            if attr.text in into:
                raise self.error(attr.line, f"@{attr.text} is given twice")
            into[attr.text] = self.raw() if self.accept("(") else None

    def parse(self) -> tuple[dict[str, list[str]], list[_Table]]:
        enums: dict[str, list[str]] = {}
        tables: list[_Table] = []
        while True:
            self.skip_lines()
            tok = self.next()
            if tok.kind == "eof":
                return enums, tables
            if tok.text == "enum":
                enum_name = self.name("an enum name")
                if enum_name.text in enums:
                    raise self.error(enum_name.line, f"enum {enum_name.text!r} is defined twice")
                enums[enum_name.text] = self.enum_values()
            elif tok.text == "table":
                tables.append(self.table(tok.line))
            else:
                raise self.error(tok.line, f"expected 'table' or 'enum', found {tok.text!r}")

    def enum_values(self) -> list[str]:
        self.expect("{")
        values: list[str] = []
        while True:
            tok = self.next()
            if tok.text == "}" or tok.kind == "eof":
                if not values:
                    raise self.error(tok.line, "an enum needs at least one value")
                return values
            if tok.kind == "name":
                values.append(tok.text)
            elif tok.kind == "str" and tok.text.startswith('"'):
                values.append(_unquote(tok.text))
            elif tok.kind != "nl" and tok.text != ",":
                raise self.error(tok.line, f"unexpected {tok.text!r} in an enum")

    def table(self, line: int) -> _Table:
        first = self.name("a table name").text
        schema, name = (
            (first, self.name("a table name").text) if self.accept(".") else (None, first)
        )
        table = _Table(name, schema, line)
        self.expect("{")
        while True:
            self.skip_lines()
            tok = self.peek()
            if tok.kind == "eof":
                raise self.error(line, f"table {name!r} has no closing '}}'")
            if self.accept("}"):
                return table
            if self.accept("@@"):
                kind = self.name("id, unique or index")
                if kind.text not in ("id", "unique", "index"):
                    raise self.error(
                        kind.line, f"unknown @@{kind.text}: use @@id, @@unique or @@index"
                    )
                self.expect("(")
                directive = _Directive(kind.text, self.raw(), kind.line)
                self.attrs(directive.attrs)
                table.directives.append(directive)
            else:
                table.columns.append(self.column())
            self.end_of_line()

    def end_of_line(self) -> None:
        tok = self.peek()
        if tok.kind != "nl" and tok.text != "}":
            raise self.error(tok.line, f"unexpected {tok.text!r}")

    def column(self) -> _Column:
        name = self.name("a column name")
        type_name = self.name("a type")
        column = _Column(name.text, name.line, type_name.text, [])
        if self.accept("("):
            column.args.append(self.number())
            while self.accept(","):
                column.args.append(self.number())
            self.expect(")")
        if self.accept("["):
            self.expect("]")
            column.array = True
        column.nullable = self.accept("?")
        while True:
            if self.accept("->"):
                parts = [self.name("a table").text]
                while self.accept("."):
                    parts.append(self.name("a column").text)
                if len(parts) not in (2, 3):
                    raise self.error(name.line, "write a reference as -> table.column")
                column.ref = (parts[0] if len(parts) == 3 else None, parts[-2], parts[-1])
            elif self.peek().text == "@":
                self.attrs(column.attrs)
            else:
                return column

    def number(self) -> int:
        tok = self.next()
        if tok.kind != "num" or "." in tok.text:
            raise self.error(tok.line, f"expected a whole number, found {tok.text!r}")
        return int(tok.text)


def _unquote(text: str) -> str:
    return re.sub(r"\\(.)", r"\1", text[1:-1])


def _sql_string(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


@final
class _Builder:
    def __init__(self, path: str, enums: dict[str, list[str]], tables: list[_Table]) -> None:
        self.path = path
        self.enums: dict[str, type[enum.StrEnum]] = {
            n: cast(type[enum.StrEnum], enum.StrEnum(n, {f"V{i}": v for i, v in enumerate(values)}))
            for n, values in enums.items()
        }
        self.specs: dict[str, _Table] = {}
        for t in tables:
            key = _key(t.schema, t.name)
            if key in self.specs:
                raise self.error(t.line, f"table {key!r} is defined twice")
            self.specs[key] = t
        self.classes: dict[str, type[Table]] = {}

    def error(self, line: int, message: str) -> SchemaError:
        return SchemaError(f"{self.path}:{line}: {message}")

    def build(self) -> list[type[Table]]:
        for key, spec in self.specs.items():
            self.classes[key] = self.table(spec)
        return list(self.classes.values())

    def table(self, spec: _Table) -> type[Table]:
        attr_of: dict[str, str] = {}  # column -> Python attribute
        attrs: dict[str, object] = {}
        for column in spec.columns:
            if column.name in attr_of:
                raise self.error(column.line, f"column {column.name!r} is defined twice")
            attr = _attr(column.name)
            attr_of[column.name] = attr
            attrs[attr] = self.column(column, None if attr == column.name else column.name)
        directives = [(d, self.directive(spec, d, attr_of)) for d in spec.directives]

        def config(cls: type[Table]) -> list[Constraint]:
            found: list[Constraint] = []
            for d, (columns, name) in directives:
                cols = [cast(ColumnBase, getattr(cls, attr_of[c])) for c in columns]
                if d.kind == "id":
                    found.append(primary_key(*cols, name=name))
                elif d.kind == "unique":
                    found.append(unique(*cols, name=name))
                else:
                    item = (unique_index if "unique" in d.attrs else index)(cast(str, name))
                    if using := d.attrs.get("using"):
                        item = item.using(using)
                    item = item.on(*cols) if cols else item.on(sql(d.keys))
                    if where := d.attrs.get("where"):
                        item = item.where(sql(where))
                    found.append(item)
            return found

        if directives:
            attrs["config"] = classmethod(config)
        kwargs: dict[str, object] = {"name": spec.name}
        if spec.schema is not None:
            kwargs["schema"] = spec.schema
        return types.new_class(
            "".join(w.capitalize() for w in spec.name.split("_")) or "T",
            (Table,),
            kwargs,
            lambda ns: ns.update(attrs),
        )

    def directive(
        self, spec: _Table, d: _Directive, attr_of: dict[str, str]
    ) -> tuple[list[str], str | None]:
        """The columns of @@id/@@unique/@@index (none: an index on expressions), and its
        name (None: the default)."""
        allowed = {
            "id": {"name"},
            "unique": {"name"},
            "index": {"name", "unique", "using", "where"},
        }
        if unknown := [a for a in d.attrs if a not in allowed[d.kind]]:
            raise self.error(d.line, f"unknown attribute @{unknown[0]} on @@{d.kind}")
        keys = [k.strip() for k in d.keys.split(",")]
        columns = keys if all(re.fullmatch(r"\w+", k) for k in keys) else []
        if missing := [c for c in columns if c not in attr_of]:
            raise self.error(d.line, f"@@{d.kind}: no column {missing[0]!r} in {spec.name!r}")
        if not columns and d.kind != "index":
            raise self.error(d.line, f"@@{d.kind} takes column names only")
        name = d.attrs.get("name")
        if name is not None:
            name = _unquote(name) if name.startswith('"') else name
        elif d.kind == "index":
            if not columns:
                raise self.error(d.line, '@@index on expressions needs @name("...")')
            suffix = "key" if "unique" in d.attrs else "idx"
            name = f"{spec.name}_{'_'.join(columns)}_{suffix}"
        return columns, name

    def column(self, c: _Column, name: str | None) -> ColumnBase:
        col: Column[object] = self.base_type(c, None if c.array else name)
        if c.array:
            col = cast(Column[object], pg.array(col, name))
        attrs = dict(c.attrs)
        if "id" in attrs:
            attrs.pop("id")
            col = col.primary_key()
        elif not c.nullable:
            col = col.not_null()
        if "unique" in attrs:
            attrs.pop("unique")
            col = col.unique()
        if "default" in attrs:
            raw = attrs.pop("default")
            if not raw:
                raise self.error(c.line, "@default needs a value, like @default(0)")
            col = col.default(self.default(c, raw))
        on_delete = self.action(c, attrs.pop("on_delete", None), "on_delete")
        on_update = self.action(c, attrs.pop("on_update", None), "on_update")
        if c.ref is not None:
            col = col.references(self.target(c), on_delete=on_delete, on_update=on_update)
        elif on_delete or on_update:
            raise self.error(c.line, "@on_delete and @on_update need a reference: -> table.column")
        if attrs:
            raise self.error(c.line, f"unknown attribute @{next(iter(attrs))}")
        return col

    def base_type(self, c: _Column, name: str | None) -> Column[object]:
        if c.type in self.enums:
            if c.args:
                raise self.error(c.line, f"enum {c.type!r} takes no size")
            return cast(Column[object], pg.pg_enum(self.enums[c.type], name, type_name=c.type))
        tz = c.type in ("timestamptz", "timetz")
        kind = {"timestamptz": "timestamp", "timetz": "time"}.get(c.type, c.type)
        kind = _ALIASES.get(kind, kind)
        builder = cast(object, getattr(pg, kind, None)) if kind in pg.__all__ else None
        if builder is None or kind in ("array", "custom", "pg_enum") or not callable(builder):
            sized = f"{c.type}({', '.join(map(str, c.args))})" if c.args else c.type
            return cast(Column[object], pg.custom(sized, name))  # citext, a domain: as given
        make = cast(Callable[..., Column[object]], builder)
        if kind in ("timestamp", "time"):
            if len(c.args) > 1:
                raise self.error(c.line, f"{c.type} takes one size (the precision)")
            return make(name, tz=tz, precision=c.args[0] if c.args else None)
        first = next(iter(inspect.signature(make).parameters), "name")
        if c.args and first == "name":
            raise self.error(c.line, f"{c.type} takes no size")
        return make(*c.args, name=name)

    def default(self, c: _Column, raw: str) -> ExprBase | enum.StrEnum:
        if c.type in self.enums and re.fullmatch(r"\w+", raw):
            values = [str(m) for m in self.enums[c.type]]
            if raw not in values:
                raise self.error(c.line, f"{raw!r} is not a value of enum {c.type!r}")
            return self.enums[c.type](raw)
        if raw.startswith('"') and raw.endswith('"'):
            return sql(_sql_string(_unquote(raw)))
        return sql(raw)  # now(), 0, true, gen_random_uuid(), 'a'::text, ...

    def action(self, c: _Column, raw: str | None, what: str) -> ReferentialAction | None:
        if raw is None:
            return None
        if raw not in _ACTIONS:
            choices = ", ".join(_ACTIONS)
            raise self.error(c.line, f"@{what}({raw}): use one of {choices}")
        return _ACTIONS[raw]

    def target(self, c: _Column) -> Callable[[], ColumnBase]:
        schema, table, column = cast(tuple[str | None, str, str], c.ref)
        key = _key(schema, table)
        spec = self.specs.get(key)
        if spec is None:
            raise self.error(c.line, f"-> {key}.{column}: no table {key!r}")
        if column not in [x.name for x in spec.columns]:
            raise self.error(c.line, f"-> {key}.{column}: no column {column!r} in {key!r}")
        attr = _attr(column)
        return lambda: cast(ColumnBase, getattr(self.classes[key], attr))


def _key(schema: str | None, table: str) -> str:
    return table if schema in (None, "public") else f"{schema}.{table}"


def _attr(column: str) -> str:
    """The Python attribute for a column: a name Table uses gets a trailing _."""
    return f"{column}_" if column in _RESERVED or column.startswith("_") else column


def load(text: str, path: str = "schema.mizzle") -> list[type[Table]]:
    """The tables a ``.mizzle`` file defines, as Table classes."""
    enums, tables = _Parser(text, path).parse()
    return _Builder(path, enums, tables).build()


def to_python(text: str, path: str = "schema.mizzle") -> str:
    """A Python schema module for a ``.mizzle`` file."""
    snapshot = build_snapshot(load(text, path), PostgresDialect())
    return render_schema_module(snapshot, f"`mizzle schema` from {path}")


# -- writing a .mizzle file -------------------------------------------------------------

_TYPE_NAMES = [
    (r"character varying(\(\d+\))?", r"varchar\1"),
    (r"character(\(\d+\))?", r"char\1"),
    (r"timestamp(\(\d+\))? with time zone", r"timestamptz\1"),
    (r"timestamp(\(\d+\))? without time zone", r"timestamp\1"),
    (r"time(\(\d+\))? with time zone", r"timetz\1"),
    (r"time(\(\d+\))? without time zone", r"time\1"),
    (r"double precision", "double"),
    (r"bit varying(\(\d+\))?", r"varbit\1"),
]


def _type_name(sql_type: str, enums: set[str]) -> str | None:
    base = sql_type.removesuffix("[]")
    array = "[]" if base != sql_type else ""
    if base.startswith('"') and base.endswith('"'):
        base = base[1:-1]
    if base in enums:
        return base + array
    for pattern, short in _TYPE_NAMES:
        if m := re.fullmatch(pattern, base):
            base = m.expand(short)
            break
    return base + array if re.fullmatch(r"\w+(\(\d+(,\s*\d+)?\))?", base) else None


def _fits(sql_text: str) -> bool:
    """Whether SQL from the database reads back exactly from @attr(...). The .mizzle reader
    splits text unlike PostgreSQL ("a\\" is a whole name there, a string may span lines), so
    a crafted default or index in a pulled database could end early and add attributes."""
    try:
        parser = _Parser(f"({sql_text})", "")
        parser.expect("(")
        return parser.raw() == sql_text == sql_text.strip() and parser.peek().kind == "eof"
    except SchemaError:
        return False


def _safe_text(value: str) -> bool:
    """Whether _text(value) reads back as value: one line, printable."""
    return value.isprintable()


def _text(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def to_mizzle(snapshot: Snapshot) -> str:
    """A ``.mizzle`` file for a snapshot (``mizzle pull --format mizzle``). Raises
    SchemaError naming what the language cannot write yet."""
    missing: list[str] = []
    out: list[str] = []
    extra = set(snapshot) - {"version", "dialect", "id", "prev_id", "tables", "enums", "schemas"}
    missing += [
        f"{k} ({len(cast(dict[str, dict[str, object]], cast(object, snapshot))[k])})"
        for k in sorted(extra)
    ]
    enums: set[str] = set()
    for e in snapshot.get("enums", {}).values():
        if e["schema"] != "public" or not e["name"].isidentifier():
            missing.append(f"enum {e['schema']}.{e['name']}")
            continue
        enums.add(e["name"])
        if not all(_safe_text(v) for v in e["values"]):
            missing.append(f"enum {e['name']} (a value with a line break)")
            continue
        values = ", ".join(v if v.isidentifier() else _text(v) for v in e["values"])
        out += [f"enum {e['name']} {{ {values} }}", ""]
    for t in snapshot["tables"].values():
        missing += _table(t, enums, out)
    if missing:
        listed = ", ".join(missing[:10]) + (
            f" and {len(missing) - 10} more" if len(missing) > 10 else ""
        )
        raise SchemaError(f"the .mizzle language cannot write these yet: {listed}")
    return "\n".join(out)


def _table(t: TableSnap, enums: set[str], out: list[str]) -> list[str]:
    name, where = t["name"], f"{t['schema']}.{t['name']}"
    missing = [
        f"{where}: {k}" for k in ("rls", "policies", "comment", "unlogged", "options") if t.get(k)
    ]
    missing += [f"{where}: check {c}" for c in t["checks"]]
    if not name.isidentifier():
        missing.append(f"table {where} (name)")
    pk = t["primary_key"]
    single_pk = (
        pk["columns"][0]
        if pk and len(pk["columns"]) == 1 and pk["name"] == f"{name}_pkey" and len(pk) == 2
        else None
    )
    uniques = {
        u["columns"][0]
        for u in t["uniques"].values()
        if len(u["columns"]) == 1 and u["name"] == f"{name}_{u['columns'][0]}_key" and len(u) == 2
    }
    refs: dict[str, str] = {}
    for fk in t["foreign_keys"].values():
        col = fk["columns"][0]
        if len(fk["columns"]) > 1 or fk["name"] != f"{name}_{col}_fkey" or len(fk) > 7:
            missing.append(f"{where}: foreign key {fk['name']}")
            continue
        target = _key(fk["ref_schema"], fk["ref_table"])
        ref = f"-> {target}.{fk['ref_columns'][0]}"
        for action in ("on_delete", "on_update"):
            if value := fk[action]:
                ref += f" @{action}({value.replace(' ', '_')})"
        refs[col] = ref
    rows: list[tuple[str, str, str]] = []
    for c in t["columns"].values():
        sql_type = _type_name(c["type"], enums)
        odd = [k for k in ("identity", "generated", "collation", "comment") if k in c]
        if sql_type is None or odd or not c["name"].isidentifier():
            missing.append(f"{where}.{c['name']}: {', '.join(odd) or c['type']}")
            continue
        attrs: list[str] = []
        if c["name"] == single_pk:
            attrs.append("@id")
        elif not c["not_null"]:
            sql_type += "?"
        if c["name"] in uniques:
            attrs.append("@unique")
        if c["default"] is not None:
            if not _fits(c["default"]):
                missing.append(f"{where}.{c['name']}: default {c['default']!r}")
                continue
            attrs.append(f"@default({c['default']})")
        if c["name"] in refs:
            attrs.append(refs[c["name"]])
        rows.append((c["name"], sql_type, " ".join(attrs)))
    lines = [f"table {_key(t['schema'], name)} {{"]
    width = max((len(r[0]) for r in rows), default=0)
    type_width = max((len(r[1]) for r in rows), default=0)
    lines += [f"  {n:<{width}} {ty:<{type_width}} {a}".rstrip() for n, ty, a in rows]
    if pk and single_pk is None:
        lines.append(_directive("id", pk["columns"], pk["name"], f"{name}_pkey"))
        if len(pk) > 2 or not _safe_text(pk["name"]):
            missing.append(f"{where}: primary key {pk['name']!r}")
    for u in t["uniques"].values():
        if u["columns"][0] in uniques and len(u["columns"]) == 1:
            continue
        lines.append(
            _directive("unique", u["columns"], u["name"], f"{name}_{'_'.join(u['columns'])}_key")
        )
        if len(u) > 2 or not _safe_text(u["name"]):
            missing.append(f"{where}: unique {u['name']!r}")
    for i in t["indexes"].values():
        if i.get("options") or i.get("nulls_not_distinct") or any(i.get("opclasses", [])):
            missing.append(f"{where}: index {i['name']}")
            continue
        suffix = "key" if i["unique"] else "idx"
        keys = i.get("expression") or ", ".join(i["columns"])
        if not (_fits(keys) and _fits(i["where"] or "x") and _safe_text(i["name"])):
            missing.append(f"{where}: index {i['name']!r}")
            continue
        default = None if "expression" in i else f"{name}_{'_'.join(i['columns'])}_{suffix}"
        line = f"  @@index({keys})" + (" @unique" if i["unique"] else "")
        if i["name"] != default:
            line += f" @name({_text(i['name'])})"
        if method := i.get("method"):
            line += f" @using({method})"
        if i["where"]:
            line += f" @where({i['where']})"
        lines.append(line)
    out += [*lines, "}", ""]
    return missing


def _directive(kind: str, columns: list[str], name: str, default: str) -> str:
    named = f" @name({_text(name)})" if name != default else ""
    return f"  @@{kind}({', '.join(columns)}){named}"
