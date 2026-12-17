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
from mizzle.core.schema.constraints import Constraint, index, primary_key, unique
from mizzle.core.schema.table import Table
from mizzle.core.sql.nodes import ExprBase
from mizzle.core.sql.raw import sql
from mizzle.dialects.postgres import PostgresDialect
from mizzle.kit.codegen import render_schema_module
from mizzle.kit.snapshot import build_snapshot

_TOKEN = re.compile(
    r"""(?P<nl>\n)|(?P<ws>[ \t\r]+)|(?P<comment>//[^\n]*)
    |(?P<str>"(?:[^"\\\n]|\\.)*"|'(?:[^'\n]|'')*')
    |(?P<num>\d+(?:\.\d+)?)|(?P<name>[A-Za-z_][A-Za-z0-9_]*)
    |(?P<op>->|@@|::|[@{}()\[\],?.:;=+*/<>!|%-])""",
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
    ref: tuple[str, str] | None = None  # (table, column)


@dataclass
class _Table:
    name: str
    schema: str | None
    line: int
    columns: list[_Column] = field(default_factory=list[_Column])
    # (kind, columns, line): @@id, @@unique, @@index
    directives: list[tuple[str, list[str], int]] = field(
        default_factory=list[tuple[str, list[str], int]]
    )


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

    def names(self) -> list[str]:
        self.expect("(")
        found = [self.name("a column").text]
        while self.accept(","):
            found.append(self.name("a column").text)
        self.expect(")")
        return found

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
                table.directives.append((kind.text, self.names(), kind.line))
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
                ref_table = self.name("a table").text
                self.expect(".")
                column.ref = (ref_table, self.name("a column").text)
            elif self.accept("@"):
                attr = self.name("an attribute")
                if attr.text in column.attrs:
                    raise self.error(attr.line, f"@{attr.text} is given twice")
                column.attrs[attr.text] = self.raw() if self.accept("(") else None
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
        self.specs = {t.name: t for t in tables}
        self.classes: dict[str, type[Table]] = {}

    def error(self, line: int, message: str) -> SchemaError:
        return SchemaError(f"{self.path}:{line}: {message}")

    def build(self) -> list[type[Table]]:
        for spec in self.specs.values():
            if spec.name in self.classes:
                raise self.error(spec.line, f"table {spec.name!r} is defined twice")
            self.classes[spec.name] = self.table(spec)
        return list(self.classes.values())

    def table(self, spec: _Table) -> type[Table]:
        names = [c.name for c in spec.columns]
        attrs: dict[str, object] = {}
        for column in spec.columns:
            if column.name in attrs:
                raise self.error(column.line, f"column {column.name!r} is defined twice")
            if column.name.startswith("_") or column.name in _RESERVED:
                raise self.error(column.line, f"{column.name!r} cannot be a column name here")
            attrs[column.name] = self.column(column)
        for kind, columns, line in spec.directives:
            if missing := [c for c in columns if c not in names]:
                raise self.error(line, f"@@{kind}: no column {missing[0]!r} in {spec.name!r}")
        directives = spec.directives

        def config(cls: type[Table]) -> list[Constraint]:
            found: list[Constraint] = []
            for kind, columns, _line in directives:
                cols = [cast(ColumnBase, getattr(cls, c)) for c in columns]
                if kind == "id":
                    found.append(primary_key(*cols))
                elif kind == "unique":
                    found.append(unique(*cols))
                else:
                    found.append(index(f"{spec.name}_{'_'.join(columns)}_idx").on(*cols))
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

    def column(self, c: _Column) -> ColumnBase:
        col: Column[object] = self.base_type(c)
        if c.array:
            col = cast(Column[object], pg.array(col))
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

    def base_type(self, c: _Column) -> Column[object]:
        if c.type in self.enums:
            if c.args:
                raise self.error(c.line, f"enum {c.type!r} takes no size")
            return cast(Column[object], pg.pg_enum(self.enums[c.type], type_name=c.type))
        tz = c.type in ("timestamptz", "timetz")
        name = {"timestamptz": "timestamp", "timetz": "time"}.get(c.type, c.type)
        name = _ALIASES.get(name, name)
        builder = cast(object, getattr(pg, name, None)) if name in pg.__all__ else None
        if builder is None or name in ("array", "custom", "pg_enum") or not callable(builder):
            sized = f"{c.type}({', '.join(map(str, c.args))})" if c.args else c.type
            return cast(Column[object], pg.custom(sized))  # citext, a domain, ...: written as given
        make = cast(Callable[..., Column[object]], builder)
        if name in ("timestamp", "time"):
            if len(c.args) > 1:
                raise self.error(c.line, f"{c.type} takes one size (the precision)")
            return make(tz=tz, precision=c.args[0] if c.args else None)
        first = next(iter(inspect.signature(make).parameters), "name")
        if c.args and first == "name":
            raise self.error(c.line, f"{c.type} takes no size")
        return make(*c.args)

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
        table, column = cast(tuple[str, str], c.ref)
        spec = self.specs.get(table)
        if spec is None:
            raise self.error(c.line, f"-> {table}.{column}: no table {table!r}")
        if column not in [x.name for x in spec.columns]:
            raise self.error(c.line, f"-> {table}.{column}: no column {column!r} in {table!r}")
        return lambda: cast(ColumnBase, getattr(self.classes[table], column))


def load(text: str, path: str = "schema.mizzle") -> list[type[Table]]:
    """The tables a ``.mizzle`` file defines, as Table classes."""
    enums, tables = _Parser(text, path).parse()
    return _Builder(path, enums, tables).build()


def to_python(text: str, path: str = "schema.mizzle") -> str:
    """A Python schema module for a ``.mizzle`` file."""
    snapshot = build_snapshot(load(text, path), PostgresDialect())
    return render_schema_module(snapshot, f"`mizzle schema` from {path}")
