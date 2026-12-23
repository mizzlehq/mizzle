"""The ``.mizzle`` schema language: a short way to write a schema.

``mizzle schema app.mizzle`` turns it into a normal Python schema module, so queries stay
typed, and ``mizzle pull --out app.mizzle`` writes one from a database. The file is read
into mizzle's own builders, which check it and name its constraints as for a schema
written in Python::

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

Everything a Python schema can say has a spelling: see docs/guide/schema-language.md.
"""

from __future__ import annotations

import bisect
import enum
import inspect
import itertools
import re
import types
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from types import ModuleType
from typing import Literal, cast, final
from uuid import UUID

from mizzle import pg
from mizzle.core.errors import SchemaError
from mizzle.core.naming import Casing
from mizzle.core.query.builder import QueryBuilder
from mizzle.core.schema.column import Column, ColumnBase, ReferentialAction
from mizzle.core.schema.constraints import (
    Constraint,
    Index,
    PolicyCommand,
    Role,
    check,
    foreign_key,
    index,
    policy,
    primary_key,
    rls,
    role,
    unique,
    unique_index,
)
from mizzle.core.schema.table import Table
from mizzle.core.schema.view import View
from mizzle.core.snapshot import (
    ColumnSnap,
    EnumSnap,
    ForeignKeySnap,
    IndexSnap,
    PolicySnap,
    RoleSnap,
    Snapshot,
    TableSnap,
    ViewSnap,
    sequence_defaults,
)
from mizzle.core.sql.nodes import ExprBase, Node, OrderBy
from mizzle.core.sql.operators import desc
from mizzle.core.sql.raw import sql
from mizzle.dialects.mysql.text import group_end
from mizzle.dialects.postgres import PostgresDialect
from mizzle.dialects.postgres.ddl import BUILTIN_TYPES, enum_type, normalize_type
from mizzle.kit.codegen import (
    _identifier,  # pyright: ignore[reportPrivateUsage]
    _singular,  # pyright: ignore[reportPrivateUsage]
    render_schema_module,
)
from mizzle.kit.snapshot import (
    SharedNameError,
    _truncate,  # pyright: ignore[reportPrivateUsage]
    build_snapshot,
)

type SchemaObject = Role | ColumnBase
_DIALECT = PostgresDialect()

_TEXT = r'"(?:[^"\\\n]|\\.)*"'  # "text"
_TOKENS = rf"""(?P<nl>\n)|(?P<ws>[ \t\r]+)|COMMENT
    |(?P<str>{_TEXT}|'(?:[^'\n]|'')*')|(?P<quoted>`(?:[^`\n]|``)*`)
    |(?P<num>\d+(?:\.\d+)?)|(?P<name>NAME)
    |(?P<op>->|@@|::|[@{{}}()\[\],?.:;=+*/<>!|%#~&^$-])"""
_TOKEN = re.compile(
    _TOKENS.replace("COMMENT", "(?P<comment>//[^\n]*)").replace("NAME", "[A-Za-z_][A-Za-z0-9_]*"),
    re.VERBOSE,
)
# PostgreSQL block comments nest. ponytail: three levels deep; a regex cannot count more.
_LEVEL = r"/\*(?:[^*/]|\*(?!/)|/(?!\*)INNER)*(?:\*/|\Z)"
_BLOCK = _LEVEL.replace("INNER", "|" + _LEVEL.replace("INNER", "|" + _LEVEL)).replace("INNER", "")
# Inside ( ) the text is SQL: -- starts a comment there (left out of the SQL), // does not
# (F34, F35); not inside a $$ string, a /* */ comment (kept) or an E'' string (G05). A
# name may have any letters (G11). A $$ string or /* */ comment left open runs to the end
# of the text, so a line on its own reads as it does in the file.
_SQL_TOKEN = re.compile(
    _TOKENS.replace(
        "COMMENT",
        rf"""(?P<sql>\$(?P<tag>(?:[^\W\d]\w*)?)\$(?s:.*?)(?:\$(?P=tag)\$|\Z)|{_BLOCK}
            |[Ee]'(?:[^'\\\n]|\\.|'')*')|(?P<comment>--[^\n]*)""",
    ).replace("NAME", r"[^\W\d](?:[\w$]|[^\x00-\x7f\s])*"),  # Hindi and Thai have marks, not in \w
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
_COMMANDS: tuple[PolicyCommand, ...] = ("all", "select", "insert", "update", "delete")
_RESERVED = frozenset(dir(Table)) | frozenset(dir(View))
_DEFER = ("deferrable", "initially_deferred")
# What each column, table, view, role and @@ line may carry.
_COLUMN_ATTRS = {
    *("id", "unique", "default", "identity", "generated", "virtual", "collate", "comment"),
    *("on_delete", "on_update", *_DEFER, "not_valid"),
    *("unsigned", "on_update_now"),
}
_TABLE_ATTRS = {"comment", "unlogged", "storage"}
_VIEW_ATTRS = {"materialized", "security_invoker", "security_barrier", "check_option"}
_ROLE_ATTRS = {"login", "create_db", "create_role", "no_inherit"}
# Attributes whose value is the point: empty ( ) is a mistake, not "nothing".
_NEEDS_VALUE = {
    *("default", "generated", "collate", "comment", "on_delete", "on_update", "storage"),
    *("name", "using", "ops", "where", "with", "for", "to", "with_check", "check_option"),
}
_DIRECTIVES: dict[str, set[str]] = {
    "id": {"name", *_DEFER},
    "unique": {"name", "nulls_not_distinct", *_DEFER},
    "index": {"name", "unique", "using", "ops", "where", "with", "nulls_not_distinct"},
    "foreign_key": {"name", "on_delete", "on_update", *_DEFER, "not_valid"},
    "check": {"name", "not_valid"},
    "rls": set(),
    "policy": {"for", "to", "using", "with_check", "restrictive"},
}
_VIEW_DIRECTIVES = {"index"}
# PostgreSQL-only attributes, refused at their line for SQLite (L6).
_NOT_SQLITE: dict[str, set[str]] = {
    "table": {"comment", "unlogged"},
    "column": {"identity", "comment", "not_valid"},
    "id": set(_DEFER),
    "unique": {"nulls_not_distinct", *_DEFER},
    "index": {"using", "ops", "with", "nulls_not_distinct"},
    "foreign_key": {"not_valid"},
    "check": {"not_valid"},
}
_NOT_MYSQL: dict[str, set[str]] = {
    "table": {"unlogged"},
    "column": {"identity", "not_valid", *_DEFER},
    "id": set(_DEFER),
    "unique": {"nulls_not_distinct", *_DEFER},
    "index": {"using", "ops", "where", "with", "nulls_not_distinct"},
    "foreign_key": {"not_valid", *_DEFER},
    "check": {"not_valid"},
}
_MYSQL_ONLY = {"unsigned", "on_update_now"}
# What an attribute list may not carry, for each dialect.
_REFUSED: dict[str, dict[str, set[str]]] = {
    "postgresql": {"column": _MYSQL_ONLY},
    "sqlite": {**_NOT_SQLITE, "column": _NOT_SQLITE["column"] | _MYSQL_ONLY},
    "mysql": _NOT_MYSQL,
}
_DEFAULT_SCHEMAS = {"sqlite": "main", "mysql": "default"}
_STORAGE = {"sqlite": {"strict", "without_rowid"}, "mysql": {"collate"}}
# MySQL types that have no builder: as a plain word in a file.
_MYSQL_TYPES = frozenset(
    {
        *("tinyint", "mediumint", "float", "year", "bit", "tinytext", "tinyblob", "mediumblob"),
        *("geometry", "point", "linestring", "polygon", "geometrycollection"),
        *("multipoint", "multilinestring", "multipolygon"),
    }
)


@dataclass
class _Tok:
    kind: str
    text: str
    line: int
    start: int
    end: int


_ONE = r"(?:[A-Za-z_][A-Za-z0-9_]*|`(?:[^`\n]|``)*`)"  # a column name
type _Attrs = dict[str, str | None]  # @name(...) -> the text inside ( ), or None


@dataclass
class _Column:
    name: str
    line: int
    type: str  # a builder name, an enum, or (quoted) a type as SQL prints it
    args: list[int]
    enum_key: str  # preserve the identifier boundaries even for a literal dot
    quoted_type: bool = False
    array: bool = False
    nullable: bool = False
    attrs: _Attrs = field(default_factory=dict[str, str | None])
    at: dict[str, int] = field(default_factory=dict[str, int])  # line each ( ) text starts (G07)
    ref: tuple[str | None, str, str] | None = None  # (schema, table, column)


@dataclass
class _Directive:
    kind: str
    keys: str  # the text inside ( )
    line: int
    attrs: _Attrs = field(default_factory=dict[str, str | None])
    at: dict[str, int] = field(default_factory=dict[str, int])  # "" is where keys start (G07)
    target: tuple[str | None, str, list[str]] | None = None  # @@foreign_key -> t(a, b)


@dataclass
class _Table:
    kind: Literal["table", "view"]
    name: str
    schema: str | None
    line: int
    attrs: _Attrs = field(default_factory=dict[str, str | None])
    at: dict[str, int] = field(default_factory=dict[str, int])  # line each ( ) text starts (G07)
    columns: list[_Column] = field(default_factory=list[_Column])
    directives: list[_Directive] = field(default_factory=list[_Directive])
    query: str = ""  # views: the SELECT


@dataclass
class _Parsed:
    enums: dict[str, tuple[str | None, str, list[str], int]] = field(
        default_factory=dict[str, tuple[str | None, str, list[str], int]]
    )  # key -> (schema, name, values, line)
    tables: list[_Table] = field(default_factory=list[_Table])
    roles: list[tuple[str, _Attrs, int]] = field(default_factory=list[tuple[str, _Attrs, int]])


def _scan(text: str, depth: int = 0) -> Iterator[re.Match[str]]:
    """The tokens of text that starts inside ``depth`` ( ); unreadable characters are
    skipped."""
    at = 0
    while at < len(text):
        m = (_SQL_TOKEN if depth > 0 else _TOKEN).match(text, at)
        if m is None:
            at += 1
            continue
        if m.lastgroup == "op" and m.group() in "()":
            depth += 1 if m.group() == "(" else -1
        yield m
        at = m.end()


def _carried(text: str) -> list[int]:
    """Per line of text: how much of its start is the rest of a $$ string or /* */ comment
    from an earlier line, for readers that go line by line (G05)."""
    lines = text.split("\n")
    starts = list(itertools.accumulate((len(line) + 1 for line in lines), initial=0))
    carried = [0] * len(lines)
    for m in _scan(text):
        if m.lastgroup == "sql" and "\n" in m.group():
            n = bisect.bisect_right(starts, m.start())
            while n < len(lines) and starts[n] < m.end():
                carried[n] = min(m.end() - starts[n], len(lines[n]))
                n += 1
    return carried


_ESCAPES = {"\\": "\\", '"': '"', "n": "\n", "r": "\r", "t": "\t"}


def _unquote(text: str, path: str = "", line: int = 0) -> str:
    """The value of `name` or "text"; in "text" a backslash escapes \\, ", n, r or t."""
    if text.startswith("`"):
        return text[1:-1].replace("``", "`")

    def escape(m: re.Match[str]) -> str:
        if m.group(1) not in _ESCAPES:  # "a\db" read as adb (H30)
            raise SchemaError(f"{path}:{line}: unknown escape '\\{m.group(1)}' in {text}")
        return _ESCAPES[m.group(1)]

    return re.sub(r"\\(.)", escape, text[1:-1])


def _found(tok: _Tok) -> str:
    return {"nl": "end of line", "eof": "end of file"}.get(tok.kind, repr(tok.text))


@final
class _Parser:
    def __init__(self, text: str, path: str, line: int = 1, depth: int = 0) -> None:
        text = text.removeprefix("\ufeff")  # (F40)
        if "\0" in text:  # PostgreSQL and MySQL cannot store it
            raise SchemaError(
                f"{path}:{line + text[: text.index(chr(0))].count(chr(10))}: a NUL character"
            )
        self.text: str = text
        self.path: str = path
        self.pos: int = 0
        self.raw_line: int = line  # where the text raw() returned last starts (G07)
        self.toks: list[_Tok] = []
        at = 0
        while at < len(text):
            m = (_SQL_TOKEN if depth > 0 else _TOKEN).match(text, at)
            if m is None:
                raise self.error(line, f"unexpected character {text[at]!r}")
            kind = cast(str, m.lastgroup)
            if kind == "op" and m.group() in "()":
                depth += 1 if m.group() == "(" else -1
            if kind not in ("ws", "comment"):
                self.toks.append(_Tok(kind, m.group(), line, m.start(), m.end()))
            line += m.group().count("\n")  # a $$ string or /* */ may span lines (H26)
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
        if self.peek().text == text and self.peek().kind in ("op", "name"):
            self.pos += 1
            return True
        return False

    def expect(self, text: str) -> _Tok:
        tok = self.next()
        if tok.text != text or tok.kind not in ("op", "name"):
            raise self.error(tok.line, f"expected {text!r}, found {_found(tok)}")
        return tok

    def ident(self, what: str) -> str:
        """A name: a plain word, or `any text` in backticks."""
        tok = self.next()
        if tok.kind == "name":
            return tok.text
        if tok.kind == "quoted" and len(tok.text) > 2:
            return _unquote(tok.text)
        raise self.error(tok.line, f"expected {what}, found {_found(tok)}")

    def qname(self, what: str) -> tuple[str | None, str]:
        first = self.ident(what)
        if self.accept("."):
            return first, self.ident(what)
        return None, first

    def skip_lines(self) -> None:
        while self.peek().kind == "nl":
            self.pos += 1

    def raw(self) -> str:
        """The source text between balanced ( ), after the opening one, without its --
        comments: on the last line one would comment out the ")" the DDL adds (F34)."""
        depth, first = 1, self.peek()
        while True:
            tok = self.next()
            if tok.kind == "eof":
                raise self.error(first.line, "missing ')'")
            if tok.kind == "op":
                depth += (tok.text == "(") - (tok.text == ")")
            if depth == 0:
                text = ""
                for m in _scan(self.text[first.start : tok.start], 1):
                    text = text.rstrip(" \t") if m.lastgroup == "comment" else text + m.group()
                self.raw_line = first.line + text[: len(text) - len(text.lstrip())].count("\n")
                return text.strip()

    def attrs(self, into: _Attrs, at: dict[str, int] | None = None) -> None:
        while self.accept("@"):
            line = self.peek().line
            attr = self.ident("an attribute")
            if attr in into:
                raise self.error(line, f"@{attr} is given twice")
            into[attr] = self.raw() if self.accept("(") else None
            if at is not None:
                at[attr] = line if into[attr] is None else self.raw_line

    def parse(self) -> _Parsed:
        found = _Parsed()
        while True:
            self.skip_lines()
            tok = self.next()
            if tok.kind == "eof":
                return found
            if tok.text == "enum":
                schema, name = self.qname("an enum name")
                key = _key_text(schema, name)
                if key in found.enums:
                    raise self.error(tok.line, f"enum {key!r} is defined twice")
                found.enums[key] = (schema, name, self.enum_values(name, tok.line), tok.line)
            elif tok.text == "table":
                found.tables.append(self.table("table", tok.line))
            elif tok.text == "view":
                found.tables.append(self.table("view", tok.line))
            elif tok.text == "role":
                name = self.ident("a role name")
                attrs: _Attrs = {}
                self.attrs(attrs)
                found.roles.append((name, attrs, tok.line))
            else:
                raise self.error(
                    tok.line, f"expected 'table', 'view', 'enum' or 'role', found {tok.text!r}"
                )
            self.end_of_line()

    def enum_values(self, name: str, line: int) -> list[str]:
        self.expect("{")
        values: list[str] = []
        seen: set[str] = set()
        while True:
            tok = self.next()
            if tok.kind == "eof":
                raise self.error(line, f"enum {name!r} has no closing '}}'")
            if tok.text == "}":
                return values  # PostgreSQL permits an enum with no labels (S31).
            if tok.kind == "name":
                value = tok.text
            elif tok.kind in ("str", "quoted") and tok.text[0] in '"`':
                value = _unquote(tok.text, self.path, tok.line)
            elif tok.kind == "nl" or (tok.text == "," and values):
                continue
            else:
                raise self.error(tok.line, f"unexpected {tok.text!r} in an enum")
            if value in seen:
                raise self.error(tok.line, f"enum {name!r} repeats label {value!r}")
            seen.add(value)
            values.append(value)

    def table(self, kind: Literal["table", "view"], line: int) -> _Table:
        schema, name = self.qname(f"a {kind} name")
        table = _Table(kind, name, schema, line)
        self.attrs(table.attrs, table.at)
        self.expect("{")
        while True:
            self.skip_lines()
            if self.peek().kind == "eof":
                raise self.error(line, f"{kind} {name!r} has no closing '}}'")
            if self.accept("}"):
                break
            if self.accept("@@"):
                table.directives.append(self.directive())
            else:
                table.columns.append(self.column())
            if self.peek().text != "}":
                self.end_of_line()
        if kind == "view":
            self.expect("as")
            self.skip_lines()
            self.expect("(")
            self.skip_lines()
            table.query = self.raw()
            if not table.query:
                raise self.error(line, f"view {name!r} needs a query in as (...)")
        return table

    def directive(self) -> _Directive:
        line = self.peek().line
        kind = self.ident("a table rule")
        if kind not in _DIRECTIVES:
            raise self.error(line, f"unknown @@{kind}: use @@{', @@'.join(_DIRECTIVES)}")
        keys = self.raw() if self.accept("(") else ""
        directive = _Directive(kind, keys, line, at={"": self.raw_line if keys else line})
        if self.accept("->"):
            schema, table = self.qname("a table")
            self.expect("(")
            columns = [self.ident("a column")]
            while self.accept(","):
                columns.append(self.ident("a column"))
            self.expect(")")
            directive.target = (schema, table, columns)
        self.attrs(directive.attrs, directive.at)
        return directive

    def end_of_line(self) -> None:
        tok = self.peek()
        if tok.kind not in ("nl", "eof"):
            raise self.error(tok.line, f"unexpected {tok.text!r}")

    def column(self) -> _Column:
        line = self.peek().line
        name = self.ident("a column name")
        quoted = self.peek().kind == "quoted"
        schema, type_name = self.qname("a type")
        column = _Column(
            name,
            line,
            _key(schema, type_name),
            [],
            _key_text(schema, type_name),
            quoted_type=quoted and not schema,
        )
        if not column.quoted_type and self.accept("("):
            column.args.append(self.number())
            while self.accept(","):
                # PostgreSQL 15+ permits a negative scale on numeric(p, s).
                signed = type_name in ("numeric", "decimal") and len(column.args) == 1
                column.args.append(self.number(signed=signed))
            self.expect(")")
        while self.accept("["):
            self.expect("]")
            column.array = True
        column.nullable = self.accept("?")
        while True:
            if self.accept("->"):
                if column.ref is not None:  # the second one replaced the first (S09)
                    raise self.error(line, "a column takes one -> reference; use @@foreign_key")
                parts = [self.ident("a table")]
                while self.accept("."):
                    parts.append(self.ident("a column"))
                if len(parts) not in (2, 3):
                    raise self.error(line, "write a reference as -> table.column")
                column.ref = (parts[0] if len(parts) == 3 else None, parts[-2], parts[-1])
            elif self.peek().text == "@" and self.peek().kind == "op":
                self.attrs(column.attrs, column.at)
            else:
                return column

    def number(self, *, signed: bool = False) -> int:
        sign = "-" if signed and self.accept("-") else ""
        tok = self.next()
        if tok.kind != "num" or "." in tok.text:
            raise self.error(tok.line, f"expected a whole number, found {_found(tok)}")
        return _integer(sign + tok.text, self.path, tok.line)


def _integer(text: str, path: str, line: int) -> int:
    """Read a signed PostgreSQL integer without converting unbounded input (S35)."""
    digits = text.removeprefix("-").lstrip("0") or "0"
    if len(digits) <= 19:
        value = int(digits)
        if text.startswith("-"):
            value = -value
        if -(2**63) <= value < 2**63:
            return value
    raise SchemaError(f"{path}:{line}: integer outside the signed 64-bit range")


def _items(
    raw: str | None, path: str, line: int, *, dotted: bool = False
) -> list[tuple[str, str | None]]:
    """``a, b: 5, c: "x"`` -> [("a", None), ("b", "5"), ("c", '"x"')]."""
    if not raw:
        return []
    # Lines count from where the text in ( ) starts (F37, G07), and a list may span lines
    # (F38).
    parser = _Parser(raw, path, line, depth=1)
    items: list[tuple[str, str | None]] = []
    while True:
        parser.skip_lines()
        if parser.peek().kind == "eof":
            return items
        tok = parser.next()
        if tok.kind in ("str", "quoted") and tok.text[0] in '"`':
            key = _unquote(tok.text, path, tok.line)
        elif tok.kind in ("name", "num"):
            key = tok.text
            if dotted and tok.kind == "name" and parser.accept("."):  # schema.name
                key += f".{parser.next().text}"
        else:
            raise parser.error(tok.line, f"unexpected {tok.text!r} in ({raw.strip()})")
        value: str | None = None
        if parser.accept(":"):
            parser.skip_lines()  # (G06)
            start = end = parser.peek().start
            while parser.peek().kind not in ("eof", "nl") and parser.peek().text != ",":
                tok = parser.next()
                if tok.start > start and parser.peek().text == ":":  # (H28)
                    raise parser.error(tok.line, f"missing ',' before {tok.text!r}")
                end = tok.end
            value = raw[start:end]
        items.append((key, value))
        parser.skip_lines()
        if parser.peek().kind != "eof":
            parser.expect(",")


def _string(raw: str | None, path: str, line: int, what: str) -> str:
    """A name or text: "quoted", `quoted`, or one plain word."""
    raw = (raw or "").strip()
    if re.fullmatch(rf"{_TEXT}|`(?:[^`\n]|``)*`", raw):
        return _unquote(raw, path, line)
    if re.fullmatch(r"\w+", raw):
        return raw
    raise SchemaError(f'{path}:{line}: {what} takes a name or "text", found ({raw})')


def _sql_string(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _key(schema: str | None, name: str) -> str:
    return name if schema in (None, "public") else f"{schema}.{name}"


@final
class _Builder:
    def __init__(self, path: str, parsed: _Parsed, dialect: str = "postgresql") -> None:
        if dialect not in _REFUSED:
            raise SchemaError(f"unsupported schema dialect {dialect!r}")
        self.dialect: str = dialect
        self.sqlite: bool = dialect == "sqlite"
        self.mysql: bool = dialect == "mysql"
        self.default_schema: str = _DEFAULT_SCHEMAS.get(dialect, "public")
        self.path: str = path
        self.parsed: _Parsed = parsed
        self.building: str = ""  # the table whose config() ran last
        self.enums: dict[str, tuple[type[enum.StrEnum], str | None, str]] = {}
        self.objects: list[SchemaObject] = []
        for key, (schema, name, values, _line) in parsed.enums.items():
            cls = cast(
                type[enum.StrEnum],
                enum.StrEnum(_identifier(name), {f"V{i}": v for i, v in enumerate(values)}),
            )
            self.enums[key] = (cls, schema, name)
            if not self.mysql:  # an ENUM belongs to its column there
                self.objects.append(pg.pg_enum(cls, type_name=name, schema=schema))
        for name, attrs, line in parsed.roles:
            self.check_attrs(attrs, _ROLE_ATTRS, line, f"role {name!r}")
            self.objects.append(
                role(
                    name,  # @login(false) made a login role: flags take nothing (S05)
                    login=self.flag(attrs, "login", line),
                    create_db=self.flag(attrs, "create_db", line),
                    create_role=self.flag(attrs, "create_role", line),
                    inherit=not self.flag(attrs, "no_inherit", line),
                )
            )
        self.specs: dict[str, _Table] = {}
        for t in parsed.tables:
            key = _key_text(t.schema, t.name, self.default_schema)
            if key in self.specs:
                raise self.error(t.line, f"{t.kind} {key!r} is defined twice")
            self.specs[key] = t
        self.classes: dict[str, type[Table]] = {}
        self.attr_of: dict[str, dict[str, str]] = {}  # table -> column -> Python attribute
        self.index_lines: dict[tuple[str, str], int] = {}  # (table, index) -> its @@index line

    def error(self, line: int, message: str) -> SchemaError:
        return SchemaError(f"{self.path}:{line}: {message}")

    def located(self, exc: SchemaError, line: int | None = None) -> SchemaError:
        """An error from mizzle's builders at the line it is about, naming the table and
        column as the file does, not as the Python class (F39)."""
        message = str(exc)
        if message.startswith(f"{self.path}:"):
            return exc
        if line is not None:
            return self.error(line, message)
        if m := re.match(r"schema '(.*)': names containing", message):
            tables = [(s.schema, s.line) for s in self.specs.values()]
            enums = [(schema, at) for schema, _, _, at in self.parsed.enums.values()]
            return self.error(min(at for s, at in tables + enums if s == m[1]), message)
        if isinstance(exc, SharedNameError):
            return self.error(max(self.item_line(*item) for item in exc.items), message)
        # A name or a role by its whole quoted name, a table by its schema too (G08).
        if message.startswith("name "):
            named = [at for n, at in self.names() if message.startswith(f"name {n!r} is too")]
        else:
            named = [at for n, _, at in self.parsed.roles if message.startswith(f"role {n!r} ")]
        if named:
            return self.error(named[-1], message)  # a role: the second one
        # OrderItems.b ..., OrderItems: ... or order_items: ...; a whole name, which may
        # hold a space or a dot (H27).
        found: list[tuple[str, SchemaError]] = []
        twice = re.search(r": two [a-z ]+ are both named '(.*)';", message)
        for key, spec in self.specs.items():
            at = spec.line
            if twice:
                lines = [d.line for d in spec.directives if self.names_it(d, twice[1])]
                at = self.index_lines.get((key, twice[1]), max(lines, default=at))
            cls = self.classes[key].__name__
            for table in (cls, spec.name):
                if message.startswith(f"{table}:"):
                    found.append((key, self.error(at, key + message[len(table) :])))
            for c in spec.columns:
                column = f"{cls}.{self.attr_of[key][c.name]}"
                if message.startswith(column) and message[len(column) :][:1] in (" ", ":"):
                    rest = message[len(column) :]
                    found.append((key, self.error(c.line, f"{key}.{_name(c.name)}{rest}")))
        if found:  # two tables in two schemas: the one being built
            return next((e for key, e in found if key == self.building), found[0][1])
        if m := re.match(r"index '(.*?)'", message):
            found_at = self.index_lines.get((self.building, m.group(1)))
            return exc if found_at is None else self.error(found_at, message)
        return exc

    def names_it(self, d: _Directive, name: str) -> bool:
        given = d.attrs.get("name")
        return given is not None and _string(given, self.path, d.line, "@name") == name

    def item_line(self, kind: str, schema: str, table: str, name: str) -> int:
        """The line that gives an item of a SharedNameError its name, else its table's."""
        if kind == "enum":
            return next(
                line
                for given, enum_name, _, line in self.parsed.enums.values()
                if (given or self.default_schema, enum_name) == (schema, name)
            )
        key = _key_text(schema, table, self.default_schema)
        spec = self.specs[key]
        if kind == "index":
            return self.index_lines.get((key, name), spec.line)
        for d in spec.directives if kind == "key" else ():
            named = d.kind in ("id", "unique") and "name" in d.attrs
            if named and _string(d.attrs["name"], self.path, d.line, "@name") == name:
                return d.line
        return spec.line

    def names(self) -> Iterator[tuple[str, int]]:
        """Each name the file gives, with its line."""
        yield from ((name, line) for name, _, line in self.parsed.roles)
        for schema, name, _, line in self.parsed.enums.values():
            yield from ((n, line) for n in (schema, name) if n)
        for spec in self.specs.values():
            yield from ((n, spec.line) for n in (spec.schema, spec.name) if n)
            yield from ((c.name, c.line) for c in spec.columns)
            for d in spec.directives:
                if "name" in d.attrs:
                    yield _string(d.attrs["name"], self.path, d.line, "@name"), d.line
                if d.kind == "policy":
                    yield _string(d.keys, self.path, d.line, "@@policy"), d.line
                    to = _items(d.attrs.get("to"), self.path, d.at.get("to", d.line))
                    yield from ((r, d.line) for r, _ in to)  # (H27)

    def check_attrs(self, attrs: _Attrs, allowed: set[str], line: int, where: str) -> None:
        if unknown := [a for a in attrs if a not in allowed]:
            raise self.error(line, f"unknown attribute @{unknown[0]} on {where}")
        # @using() made a policy without a condition and @to() one for PUBLIC (S06), and
        # so did a bare @using (S16).
        if empty := [a for a in attrs if attrs[a] == "" and a in _NEEDS_VALUE]:
            raise self.error(line, f"@{empty[0]}() is empty: give a value or leave it out")
        if bare := [a for a in attrs if attrs[a] is None and a in _NEEDS_VALUE]:
            raise self.error(line, f"@{bare[0]} needs a value: @{bare[0]}(...)")

    def flag(self, attrs: _Attrs, name: str, line: int) -> bool:
        if name not in attrs:
            return False
        if attrs[name] is not None:
            raise self.error(line, f"@{name} takes nothing in ( )")
        return True

    def check_sqlite(self) -> None:
        """PostgreSQL-only parts, refused at their line (L6)."""
        for _schema, name, _values, line in self.parsed.enums.values():
            raise self.error(line, f"enum {name!r}: SQLite has no enums")
        for name, _attrs, line in self.parsed.roles:
            raise self.error(line, f"role {name!r}: SQLite has no roles")

        def refuse(attrs: _Attrs, kind: str, line: int) -> None:
            bad = [a for a in attrs if a in _NOT_SQLITE.get(kind, ())]
            if bad := [
                a for a in bad if (a, (attrs[a] or "").strip().lower()) != ("using", "btree")
            ]:
                raise self.error(line, f"@{bad[0]} is PostgreSQL only, not SQLite")

        def refuse_sql(text: str | None, line: int, where: str) -> None:
            if problem := _not_sqlite_sql(text or "", self.path, line):
                raise self.error(line, f"{where}: {problem}")

        for spec in self.specs.values():
            if spec.kind == "view":
                raise self.error(spec.line, "SQLite schema creation does not support views yet")
            if spec.schema not in (None, "main"):
                raise self.error(spec.line, f"SQLite has no schema {spec.schema!r}, only main")
            refuse(spec.attrs, "table", spec.line)
            for c in spec.columns:
                if c.array:
                    raise self.error(c.line, f"column {c.name!r}: SQLite has no array types")
                refuse(c.attrs, "column", c.line)
                for kind in ("id", "unique"):  # @unique(nulls_not_distinct)
                    refuse(dict(_items(c.attrs.get(kind), self.path, c.line)), kind, c.line)
                if not _is_now(default := c.attrs.get("default") or "", self.path, c.line):
                    refuse_sql(default, c.line, f"column {c.name!r}: @default")
                refuse_sql(c.attrs.get("generated"), c.line, f"column {c.name!r}: @generated")
            for d in spec.directives:
                if d.kind in ("rls", "policy"):
                    raise self.error(d.line, f"@@{d.kind}: SQLite has no row-level security")
                refuse(d.attrs, d.kind, d.line)
                if d.kind in ("check", "index"):
                    refuse_sql(d.keys, d.line, f"@@{d.kind}")
                refuse_sql(d.attrs.get("where"), d.line, "@where")

    def check_mysql(self) -> None:
        """What MySQL does not have, refused at its line."""
        for schema, name, _values, line in self.parsed.enums.values():
            if schema is not None:
                raise self.error(line, f"enum {name!r}: a MySQL enum has no schema")
        for name, _attrs, line in self.parsed.roles:
            raise self.error(line, f"role {name!r}: mizzle does not manage MySQL roles")

        def refuse(attrs: _Attrs, kind: str, line: int) -> None:
            if bad := [a for a in attrs if a in _NOT_MYSQL.get(kind, ())]:
                raise self.error(line, f"@{bad[0]} is not for MySQL")
            if "set_default" in (attrs.get("on_delete"), attrs.get("on_update")):
                raise self.error(line, "MySQL has no set_default action")

        def refuse_sql(text: str | None, line: int) -> None:
            if any(t.text == "::" for t in _code(text or "", self.path, line)):
                raise self.error(line, "MySQL has no :: casts, use CAST(value AS type)")

        for key, spec in self.specs.items():
            if spec.kind == "view":
                raise self.error(spec.line, "MySQL schema creation does not support views yet")
            if spec.name == "__mizzle_migrations":
                raise self.error(spec.line, "mizzle keeps its migrations under this name")
            refuse(spec.attrs, "table", spec.line)
            seen: dict[str, str] = {}
            for c in spec.columns:
                if (same := seen.setdefault(c.name.lower(), c.name)) != c.name:
                    message = f"the same name as {same!r} (MySQL ignores case)"
                    raise self.error(c.line, f"{key}: column {c.name!r}: {message}")
                if c.array:
                    raise self.error(c.line, f"column {c.name!r}: MySQL has no array types")
                refuse(c.attrs, "column", c.line)
                for kind in ("id", "unique"):
                    refuse(dict(_items(c.attrs.get(kind), self.path, c.line)), kind, c.line)
                refuse_sql(c.attrs.get("default"), c.line)
                refuse_sql(c.attrs.get("generated"), c.line)
            for d in spec.directives:
                if d.kind in ("rls", "policy"):
                    raise self.error(d.line, f"@@{d.kind}: MySQL has no row-level security")
                refuse(d.attrs, d.kind, d.line)
                if d.kind in ("check", "index"):
                    refuse_sql(d.keys, d.line)

    def check_mysql_tables(self, snapshot: Snapshot) -> None:
        """What MySQL's CREATE TABLE refuses, at the line of its table or column."""
        from mizzle.dialects.mysql.ddl import column_sql, create_table

        for key, spec in self.specs.items():
            table = snapshot["tables"][f"{spec.schema or self.default_schema}.{spec.name}"]
            for c in spec.columns:
                try:
                    column_sql(table["columns"][c.name])
                except SchemaError as exc:
                    raise self.error(c.line, f"{key}.{c.name}: {exc}") from exc
            try:
                create_table(table)
            except SchemaError as exc:
                raise self.error(spec.line, f"table {key!r}: {exc}") from exc

    def check_sqlite_tables(self, snapshot: Snapshot) -> None:
        """What SQLite's CREATE TABLE refuses, at its table or column line: the same
        checks in dialects/sqlite/ddl.py name neither."""
        from mizzle.dialects.sqlite.ddl import column_sql
        from mizzle.dialects.sqlite.types import identifier_key

        native = ("INTEGER", "INTEGER AUTOINCREMENT", "INT", "TEXT", "BLOB", "REAL", "ANY")
        taken: dict[str, str] = {}  # tables and indexes share their names, in any case

        def reserve(what: str, name: str, line: int) -> None:
            folded = identifier_key(name)
            if folded == "__mizzle_migrations":
                raise self.error(line, f"{what}: mizzle keeps its migrations under this name")
            if folded.startswith("sqlite_"):
                raise self.error(line, f"{what}: SQLite reserves names that start with sqlite_")
            if folded in taken:
                raise self.error(
                    line, f"{what}: {taken[folded]} has this name already (SQLite ignores case)"
                )
            taken[folded] = what

        for key, spec in self.specs.items():
            table = snapshot["tables"][f"main.{spec.name}"]
            flags, pk = table.get("options", {}), table["primary_key"]
            at, where = spec.at.get("storage", spec.line), f"table {key!r}"
            reserve(where, spec.name, spec.line)
            for name in table["indexes"]:
                reserve(f"index {name!r}", name, self.index_lines[key, name])
            columns: dict[str, str] = {}
            if any(v != "true" for v in flags.values()):
                raise self.error(
                    at, f"{where}: SQLite storage takes strict: true, without_rowid: true"
                )
            if "without_rowid" in flags and not pk:
                raise self.error(at, f"{where}: SQLite WITHOUT ROWID requires a primary key")
            for c in spec.columns:
                declared = table["columns"][c.name]["type"]
                column = f"{where} column {c.name!r}"
                if (same := columns.setdefault(identifier_key(c.name), c.name)) != c.name:
                    raise self.error(
                        c.line, f"{column}: the same name as {same!r} (SQLite ignores case)"
                    )
                if declared == "INTEGER AUTOINCREMENT" and (not pk or pk["columns"] != [c.name]):
                    raise self.error(
                        c.line, f"{column}: SQLite serial() requires a single-column primary key"
                    )
                if declared == "INTEGER AUTOINCREMENT" and "without_rowid" in flags:
                    raise self.error(
                        c.line, f"{column}: SQLite WITHOUT ROWID cannot use AUTOINCREMENT"
                    )
                if "strict" in flags and declared not in native:
                    raise self.error(
                        c.line,
                        f"{column}: SQLite STRICT tables require native storage types,"
                        f" not {declared}",
                    )
                try:
                    column_sql(table["columns"][c.name], "")
                except SchemaError as exc:
                    message = str(exc).removeprefix(f"{c.name}: ")
                    raise self.error(c.line, f"{column}: {message}") from exc

    def build(self) -> tuple[list[type[Table]], list[SchemaObject]]:
        if self.sqlite:
            self.check_sqlite()
        if self.mysql:
            self.check_mysql()
        for key, spec in self.specs.items():
            taken: set[str] = set()
            attrs: dict[str, str] = {}
            for c in spec.columns:
                if c.name in attrs:
                    raise self.error(c.line, f"column {c.name!r} is defined twice")
                attr = _identifier(c.name)
                if attr in _RESERVED or attr.startswith("_"):
                    attr += "_"
                base, n = attr, 2
                while attr in taken:
                    attr, n = f"{base}{n}", n + 1
                taken.add(attr)
                attrs[c.name] = attr
            self.attr_of[key] = attrs
        classes: set[str] = set()  # one class per name, so an error names one table (H25)
        for key, spec in self.specs.items():
            base = "".join(w.capitalize() for w in re.split(r"\W+|_", spec.name)) or "T"
            cls_name, n = base, 2
            while cls_name in classes:
                cls_name, n = f"{base}{n}", n + 1
            classes.add(cls_name)
            self.classes[key] = self.table(key, spec, cls_name)
        return list(self.classes.values()), self.objects

    def table(self, key: str, spec: _Table, cls_name: str) -> type[Table]:
        where = f"{spec.kind} {key!r}"
        allowed = _TABLE_ATTRS if spec.kind == "table" else _VIEW_ATTRS
        self.check_attrs(spec.attrs, allowed, spec.line, where)
        if not spec.columns:
            raise self.error(spec.line, f"{where} has no columns")
        attr_of = self.attr_of[key]
        body: dict[str, object] = {}
        for c in spec.columns:
            name = None if attr_of[c.name] == c.name else c.name
            if spec.kind == "view":  # @typo on a view column was ignored (S13)
                self.check_attrs(c.attrs, set(), c.line, f"view column {c.name!r}")
                if c.ref is not None:
                    raise self.error(c.line, f"view column {c.name!r} takes no -> reference")
            try:
                if spec.kind == "table":
                    body[attr_of[c.name]] = self.column(c, name)
                else:  # NOT NULL unless `?`, as on a table
                    col = self.typed(c, name)
                    body[attr_of[c.name]] = col if c.nullable else col.not_null()
            except SchemaError as exc:
                raise self.located(exc, c.line) from exc
        if len(rls := [d for d in spec.directives if d.kind == "rls"]) > 1:  # (H31)
            raise self.error(rls[1].line, "@@rls is given twice")
        makers = [self.directive(key, spec, d) for d in spec.directives]
        unnamed_checks = 0
        for d, maker in zip(spec.directives, makers, strict=True):
            if d.kind == "check" and "name" not in d.attrs:
                maker.check_name = _made_name(
                    f"{spec.name}_check" + (str(unnamed_checks) if unnamed_checks else "")
                )
                unnamed_checks += 1

        def config(cls: type[Table]) -> list[Constraint]:
            def cols(names: Sequence[str]) -> list[ColumnBase]:
                return [cast(ColumnBase, getattr(cls, attr_of[n])) for n in names]

            self.building = key
            made: list[Constraint] = []
            for m in makers:
                try:
                    made.append(m.make(cols))
                except SchemaError as exc:
                    raise self.located(exc, m.d.line) from exc
            return made

        if makers:
            body["config"] = classmethod(config)
        kwargs: dict[str, object] = {"name": spec.name}
        if spec.schema is not None:
            kwargs["schema"] = spec.schema
        line = spec.line
        if spec.kind == "table":
            if "comment" in spec.attrs:
                kwargs["comment"] = _string(spec.attrs["comment"], self.path, line, "@comment")
            kwargs["unlogged"] = self.flag(spec.attrs, "unlogged", line)
            if "storage" in spec.attrs:
                at = spec.at["storage"]
                kwargs["storage"] = storage = self.storage(spec.attrs["storage"], at)
                # Each dialect's own options only: WITH (strict=true) fails on PostgreSQL (L5).
                own = _STORAGE.get(self.dialect)
                others = set[str]().union(*_STORAGE.values())
                if bad := [k for k in storage if (k not in own if own else k in others)]:
                    db = {"sqlite": "SQLite", "mysql": "MySQL"}.get(self.dialect, "PostgreSQL")
                    raise self.error(at, f"@storage({bad[0]}): not a {db} storage option")
            base: type[Table] = Table
        else:
            for option in ("materialized", "security_invoker", "security_barrier"):
                kwargs[option] = self.flag(spec.attrs, option, line)
            if "check_option" in spec.attrs:
                value = spec.attrs["check_option"]
                if value not in ("local", "cascaded"):
                    raise self.error(line, "@check_option takes local or cascaded")
                kwargs["check_option"] = value
            query = spec.query

            def view_query(cls: type[View], db: QueryBuilder) -> Node:
                del cls, db
                return sql(query)

            body["query"] = classmethod(view_query)
            base = View
        return types.new_class(cls_name, (base,), kwargs, lambda ns: ns.update(body))

    def storage(self, raw: str | None, line: int) -> dict[str, str | int | bool]:
        options: dict[str, str | int | bool] = {}
        for k, v in _items(raw, self.path, line):
            if v is None:
                raise self.error(line, f"@storage({k}) needs a value: {k}: ...")
            if k.lower() in options:
                raise self.error(line, f"storage option {k!r} is given twice")
            options[k.lower()] = _value(v, self.path, line)
        return options

    def directive(self, key: str, spec: _Table, d: _Directive) -> _Maker:
        allowed = _DIRECTIVES[d.kind] if spec.kind == "table" else _VIEW_DIRECTIVES
        if d.kind not in allowed and spec.kind == "view":
            raise self.error(d.line, f"a view takes @@index only, not @@{d.kind}")
        if spec.kind == "view" and "materialized" not in spec.attrs:  # (H27)
            raise self.error(d.line, "only a materialized view takes @@index")
        self.check_attrs(d.attrs, _DIRECTIVES[d.kind], d.line, f"@@{d.kind}")
        if d.target is not None and d.kind != "foreign_key":
            raise self.error(d.line, f"@@{d.kind} takes no -> reference")
        maker = _Maker(self, spec, d)
        attr_of = self.attr_of[key]
        if d.kind in ("id", "unique", "index", "foreign_key"):
            plain = re.fullmatch(rf"\s*{_ONE}(?:\s*,\s*{_ONE})*\s*", d.keys)
            if plain:
                names = [n for n, _v in _items(d.keys, self.path, d.at[""])]
                if missing := [n for n in names if n not in attr_of]:
                    raise self.error(d.line, f"@@{d.kind}: no column {missing[0]!r} in {key!r}")
                maker.columns = names
            elif d.kind != "index":
                raise self.error(d.line, f"@@{d.kind} takes column names only")
            elif not d.keys:
                raise self.error(d.line, "@@index needs keys: @@index(a, b)")
        if d.kind == "foreign_key":
            if d.target is None:
                raise self.error(d.line, "@@foreign_key needs a target: -> table(column, ...)")
            schema, table, columns = d.target
            target = _key_text(schema, table, self.default_schema)
            if target not in self.specs or self.specs[target].kind != "table":
                raise self.error(d.line, f"@@foreign_key: no table {target!r}")
            if missing := [c for c in columns if c not in self.attr_of[target]]:
                raise self.error(d.line, f"@@foreign_key: no column {missing[0]!r} in {target!r}")
            if len(columns) != len(maker.columns):
                raise self.error(d.line, "@@foreign_key: as many columns on each side")
            maker.target = (target, columns)
        if d.kind == "check" and not d.keys:
            raise self.error(d.line, "@@check needs a condition: @@check(price > 0)")
        if d.kind == "index" and not maker.columns and "name" not in d.attrs:
            raise self.error(d.line, '@@index on expressions needs @name("...")')
        if d.kind == "policy" and not d.keys:
            raise self.error(d.line, "@@policy needs a name: @@policy(own_rows)")
        return maker

    def column(self, c: _Column, name: str | None) -> ColumnBase:
        col = self.typed(c, name)
        attrs = dict(c.attrs)
        self.check_attrs(attrs, _COLUMN_ATTRS, c.line, f"column {c.name!r}")
        if not self.mysql and (bad := [a for a in attrs if a in _MYSQL_ONLY]):
            raise self.error(c.line, f"@{bad[0]} is for MySQL only")
        attrs.pop("unsigned", None)  # in typed()
        if self.flag(attrs, "on_update_now", c.line):
            if c.type not in ("timestamp", "timestamptz"):
                raise self.error(c.line, "@on_update_now goes with timestamp or timestamptz")
            col = col.on_update_now()
        if "collate" in attrs:
            col = col.collate(_string(attrs.pop("collate"), self.path, c.line, "@collate"))
        if "comment" in attrs:
            col = col.comment(_string(attrs.pop("comment"), self.path, c.line, "@comment"))
        identity = "identity" in attrs
        if "id" in attrs:
            col = col.primary_key(**self.flags(attrs.pop("id"), _DEFER, c.at["id"], "@id"))
        elif identity and c.nullable:
            raise self.error(c.line, "an @identity column cannot be NULL: remove the ?")
        elif not c.nullable and not identity:
            col = col.not_null()
        if identity:
            col = self.identity(col, attrs.pop("identity"), c.at["identity"])
        if "generated" in attrs:
            expr = attrs.pop("generated")
            if not expr:
                raise self.error(c.line, "@generated needs an expression: @generated(a * 2)")
            stored = not self.flag(attrs, "virtual", c.line)
            attrs.pop("virtual", None)
            col = col.generated_always_as(sql(expr), stored=stored)
        elif "virtual" in attrs:
            raise self.error(c.line, "@virtual goes with @generated(...)")
        if "unique" in attrs:
            opts = ("nulls_not_distinct", *_DEFER)
            u = self.flags(attrs.pop("unique"), opts, c.at["unique"], "@unique")
            col = col.unique(
                nulls_not_distinct=u.get("nulls_not_distinct", False),
                deferrable=u.get("deferrable", False),
                initially_deferred=u.get("initially_deferred", False),
            )
        if "default" in attrs:
            raw = attrs.pop("default")
            if not raw:
                raise self.error(c.line, "@default needs a value, like @default(0)")
            col = col.default(self.default(c, raw))
        on_delete = self.action(c.line, attrs.pop("on_delete", None), "on_delete")
        on_update = self.action(c.line, attrs.pop("on_update", None), "on_update")
        flags = {f: self.flag(attrs, f, c.line) for f in (*_DEFER, "not_valid")}
        if c.ref is not None:
            col = col.references(
                self.target(c),
                on_delete=on_delete,
                on_update=on_update,
                deferrable=flags["deferrable"],
                initially_deferred=flags["initially_deferred"],
                not_valid=flags["not_valid"],
            )
        elif on_delete or on_update or any(flags.values()):
            raise self.error(c.line, "reference options need a reference: -> table.column")
        return col

    def flags(
        self, raw: str | None, allowed: Sequence[str], line: int, what: str
    ) -> dict[str, bool]:
        found: dict[str, bool] = {}
        for k, v in _items(raw, self.path, line):
            if k not in allowed or v is not None:
                raise self.error(line, f"{what}({raw}): use {', '.join(allowed)}")
            found[k] = True
        return found

    def identity(self, col: Column[object], raw: str | None, line: int) -> Column[object]:
        kind: str | None = None
        options: dict[str, int | bool] = {}
        for k, v in _items(raw, self.path, line):
            if k in options:
                raise self.error(line, f"@identity option {k!r} is given twice")
            if k in ("always", "by_default") and v is None:
                if kind is not None:
                    raise self.error(line, "@identity takes one mode: always or by_default")
                kind = k
            elif k == "cycle" and v is None:
                options["cycle"] = True
            elif k in ("start", "increment", "min_value", "max_value", "cache") and v:
                if not re.fullmatch(r"-?\d+", v):
                    raise self.error(line, f"@identity({k}: {v}): a whole number")
                options[k] = _integer(v, self.path, line)
                if k == "increment" and options[k] == 0:
                    raise self.error(line, "@identity increment cannot be zero")
            else:
                raise self.error(
                    line,
                    f"@identity({raw}): use always or by_default, start: n, increment: n, "
                    "min_value: n, max_value: n, cache: n, cycle",
                )
        make = cast(
            Callable[..., Column[object]],
            col.generated_by_default_as_identity
            if kind == "by_default"
            else col.generated_always_as_identity,
        )
        return make(**options)

    def mysql_type(self, c: _Column, name: str | None) -> Column[object]:
        from mizzle import mysql

        unsigned = self.flag(c.attrs, "unsigned", c.line)
        if c.enum_key in self.enums:
            if c.args or unsigned:
                raise self.error(c.line, f"enum {c.type!r} takes no size or @unsigned")
            return cast(Column[object], mysql.mysql_enum(self.enums[c.enum_key][0], name))
        if c.quoted_type:
            return mysql.custom(c.type + (" unsigned" if unsigned else ""), name)
        kind = _ALIASES.get(c.type, c.type)
        if unsigned and kind in ("smallint", "integer", "bigint", "serial", "bigserial"):
            if c.args:
                raise self.error(c.line, f"{c.type} takes no size")
            make = cast(Callable[..., Column[object]], getattr(mysql, kind))
            return make(name, unsigned=True)
        col = _builtin(c.type, c.args, name, mysql)
        if isinstance(col, str):
            raise self.error(c.line, col)
        if col is not None and not unsigned:
            return col
        if col is None and c.type not in _MYSQL_TYPES:
            raise self.error(c.line, f"unsupported MySQL type {c.type!r}")
        if unsigned and c.type not in ("tinyint", "mediumint", "float", "double", "numeric"):
            raise self.error(c.line, f"{c.type} takes no @unsigned")
        size = f"({','.join(map(str, c.args))})" if c.args else ""
        word = "decimal" if c.type == "numeric" else c.type
        return mysql.custom(word + size + (" unsigned" if unsigned else ""), name)

    def typed(self, c: _Column, name: str | None) -> Column[object]:
        if self.mysql:
            return self.mysql_type(c, name)
        if self.sqlite:
            from mizzle import sqlite

            if c.quoted_type and not c.array:
                return sqlite.custom(c.type, name)
            kind = _ALIASES.get(c.type, c.type)
            if (
                kind
                not in (
                    "integer",
                    "serial",
                    "boolean",
                    "real",
                    "blob",
                    "untyped",
                    "text",
                    "date",
                    "timestamp",
                    "timestamptz",
                    "json",
                )
                or c.array
                or c.args
            ):
                raise self.error(c.line, f"unsupported SQLite type {c.type!r}")
            if kind == "timestamptz":
                return cast(Column[object], sqlite.timestamp(name, tz=True))
            if kind == "json":
                return cast(Column[object], sqlite.json[object](name))
            factory = cast(Callable[[str | None], Column[object]], getattr(sqlite, kind))
            return factory(name)
        col = self.base_type(c, None if c.array else name)
        if c.array:
            col = cast(Column[object], pg.array(col, name))
        return col

    def is_enum(self, c: _Column) -> bool:
        # Pull quotes the SQL type when an enum has the same name as a built-in (S30).
        # Names like `My Role` still need their backticks to denote the enum itself.
        return c.enum_key in self.enums and not (
            c.quoted_type and (c.type in BUILTIN_TYPES or _builtin(c.type, [], None) is not None)
        )

    def base_type(self, c: _Column, name: str | None) -> Column[object]:
        if self.is_enum(c):
            if c.args:
                raise self.error(c.line, f"enum {c.type!r} takes no size")
            cls, schema, type_name = self.enums[c.enum_key]
            return cast(Column[object], pg.pg_enum(cls, name, type_name=type_name, schema=schema))
        if c.quoted_type:
            return cast(Column[object], pg.custom(c.type, name))  # as SQL prints it
        col = _builtin(c.type, c.args, name)
        if isinstance(col, str):
            raise self.error(c.line, col)
        if col is None:
            sized = f"{c.type}({', '.join(map(str, c.args))})" if c.args else c.type
            return cast(Column[object], pg.custom(sized, name))  # citext, a domain: as given
        return col

    def default(self, c: _Column, raw: str) -> ExprBase | enum.StrEnum:
        if (
            self.is_enum(c)
            and not c.array
            and re.fullmatch(rf"\w+|{_TEXT}|'(?:[^']|'')*'", raw)
            # NULL is SQL, unless the enum has that very label
            and (raw.upper() != "NULL" or raw in list(self.enums[c.enum_key][0]))
        ):
            cls = self.enums[c.enum_key][0]
            if raw[0] == "'":  # 'text' as SQL writes it
                value = raw[1:-1].replace("''", "'")
            else:
                value = _unquote(raw, self.path, c.line) if raw[0] == '"' else raw
            if value not in [str(m) for m in cls]:
                raise self.error(c.line, f"{value!r} is not a value of enum {c.type!r}")
            return cls(value)
        if re.fullmatch(_TEXT, raw):  # not "a" || "b" (G10)
            value = _unquote(raw, self.path, c.line)
            if self.mysql:
                from mizzle.dialects.mysql.types import quoted

                return sql(quoted(value))
            return sql(_sql_string(value))
        if self.mysql and _is_now(raw, self.path, c.line):
            # With the digits of the column, as MySQL wants it.
            digits = str(c.args[0]) if c.args else "6"
            words = {"date": "(curdate())", "time": f"(curtime({digits}))"}
            return sql(words.get(c.type, "now()" if digits == "0" else f"now({digits})"))
        if self.sqlite and _is_now(raw, self.path, c.line):
            # SQLite has no now(). date() stores YYYY-MM-DD, without the time.
            return sql("CURRENT_DATE" if c.type == "date" else "CURRENT_TIMESTAMP")
        return sql(raw)  # now(), 0, true, gen_random_uuid(), 'a'::text, ...

    def action(self, line: int, raw: str | None, what: str) -> ReferentialAction | None:
        if raw is None:
            return None
        if raw not in _ACTIONS:
            raise self.error(line, f"@{what}({raw}): use one of {', '.join(_ACTIONS)}")
        return _ACTIONS[raw]

    def target(self, c: _Column) -> Callable[[], ColumnBase]:
        schema, table, column = cast(tuple[str | None, str, str], c.ref)
        key = _key_text(schema, table, self.default_schema)
        spec = self.specs.get(key)
        if spec is None or spec.kind != "table":
            raise self.error(c.line, f"-> {key}.{column}: no table {key!r}")
        if column not in self.attr_of[key]:
            raise self.error(c.line, f"-> {key}.{column}: no column {column!r} in {key!r}")
        attr = self.attr_of[key][column]
        return lambda: cast(ColumnBase, getattr(self.classes[key], attr))


def _made_name(name: str) -> str:
    """A name the reader makes up, shortened as mizzle shortens its own (63 bytes)."""
    return _truncate(name, _DIALECT)


def _builtin(
    type_name: str, args: list[int], name: str | None, module: ModuleType = pg
) -> Column[object] | str | None:
    """The column of mizzle.pg, or mizzle.mysql, for a type name and its sizes; None when it
    names none, or what is wrong with the sizes."""
    tz = type_name in ("timestamptz", "timetz")
    kind = {"timestamptz": "timestamp", "timetz": "time"}.get(type_name, type_name)
    kind = _ALIASES.get(kind, kind)
    names = cast(list[str], module.__all__)
    builder = cast(object, getattr(module, kind, None)) if kind in names else None
    if builder is None or not callable(builder):
        return None
    if kind in ("array", "custom", "pg_enum", "mysql_enum"):
        return None
    make = cast(Callable[..., Column[object]], builder)
    if "name" not in inspect.signature(make).parameters:
        return None  # not a column builder: cosine_distance() and other vector operators
    if kind in ("timestamp", "time"):
        if len(args) > 1:
            return f"{type_name} takes one size (the precision)"
        if type_name == "timetz" and module is not pg:
            return None
        zone = {"tz": tz} if kind == "timestamp" or module is pg else {}
        try:
            return make(name, precision=args[0] if args else None, **zone)
        except SchemaError as exc:
            return str(exc)
    sizes = [
        p
        for p in inspect.signature(make).parameters.values()
        if p.name != "name" and p.kind is p.POSITIONAL_OR_KEYWORD
    ]
    needed = [p for p in sizes if cast(object, p.default) is p.empty]
    if not sizes and args:
        return f"{type_name} takes no size"
    if len(args) < len(needed):
        return f"{type_name} needs a size: {type_name}({', '.join(p.name for p in needed)})"
    if len(args) > len(sizes):
        return f"{type_name} takes at most {len(sizes)} sizes"
    try:
        return make(*args, name=name)
    except SchemaError as exc:
        return str(exc)


def _code(text: str, path: str, line: int) -> list[_Tok]:
    """The tokens of SQL from inside ( ), without line ends and comments."""
    toks = _Parser(text, path, line, depth=1).toks
    return [t for t in toks if t.kind not in ("nl", "eof") and not t.text.startswith("/*")]


def _is_now(text: str, path: str, line: int) -> bool:
    """Whether SQL is only now(), whatever ( ) or comments are around it."""
    code = [t.text.lower() for t in _code(text, path, line)]
    while code[:1] == ["("] and code[-1] == ")":
        code = code[1:-1]
    return code == ["now", "(", ")"]


def _not_sqlite_sql(text: str, path: str, line: int) -> str | None:
    """What in this SQL works on PostgreSQL only, if anything."""
    code = _code(text, path, line)
    bracket = False  # inside a SQLite [quoted name]
    for i, tok in enumerate(code):
        if tok.kind == "op" and tok.text in "[]":
            bracket = tok.text == "["
        elif not bracket and tok.text == "::":
            return "SQLite has no :: casts, use CAST(value AS type)"
        elif (
            not bracket
            and tok.kind == "name"
            and tok.text.lower() == "now"
            and [t.text for t in code[i + 1 : i + 2]] == ["("]
        ):
            return "SQLite has no now() inside an expression, use CURRENT_TIMESTAMP"
    return None


def _with_opclass(key: str, opclass: str, path: str, line: int) -> str:
    """``lower(a) DESC /* why */`` -> ``lower(a) text_pattern_ops DESC /* why */``: the
    operator class before ASC/DESC/NULLS, which come before any trailing comment."""
    code = _code(key, path, line)
    words = [t.text.upper() if t.kind == "name" else "" for t in code]
    n = len(code)  # where ASC/DESC/NULLS starts
    if words[-2:] in (["NULLS", "FIRST"], ["NULLS", "LAST"]):
        n -= 2
    if n and words[n - 1] in ("ASC", "DESC"):
        n -= 1
    at = code[n].start if n < len(code) else code[-1].end if code else len(key)
    return f"{key[:at].rstrip()} {opclass} {key[at:].lstrip()}".rstrip()


def _index_keys(text: str, path: str, line: int) -> list[str]:
    """Index keys split at top-level commas: ``lower(a), b DESC`` -> ["lower(a)", "b DESC"]."""
    keys: list[str] = []
    depth = start = 0
    for tok in _Parser(text, path, line, depth=1).toks:
        if tok.kind == "op" and tok.text in ("(", "["):
            depth += 1
        elif tok.kind == "op" and tok.text in (")", "]"):
            depth -= 1
        elif tok.kind == "op" and tok.text == "," and depth == 0:
            keys.append(text[start : tok.start].strip())
            start = tok.end
    return [*keys, text[start:].strip()]


def _value(text: str, path: str, line: int) -> str | int | bool:
    if re.fullmatch(r"-?\d+", text):
        return _integer(text, path, line)
    if text in ("true", "false"):
        return text == "true"
    return _unquote(text, path, line) if text[:1] in '"`' and len(text) > 1 else text


@final
class _Maker:
    """One @@ line of a table, turned into a constraint when the class is complete."""

    def __init__(self, builder: _Builder, spec: _Table, d: _Directive) -> None:
        self.builder: _Builder = builder
        self.spec: _Table = spec
        self.d: _Directive = d
        self.columns: list[str] = []
        self.target: tuple[str, list[str]] | None = None
        self.check_name: str = ""

    def name(self) -> str | None:
        d = self.d
        if "name" in d.attrs:
            return _string(d.attrs["name"], self.builder.path, d.line, "@name")
        return None

    def flags(self, names: Sequence[str]) -> dict[str, bool]:
        return {n: self.builder.flag(self.d.attrs, n, self.d.line) for n in names}

    def make(self, cols: Callable[[Sequence[str]], list[ColumnBase]]) -> Constraint:
        d, b, path = self.d, self.builder, self.builder.path
        match d.kind:
            case "id":
                return primary_key(*cols(self.columns), name=self.name(), **self.flags(_DEFER))
            case "unique":
                flags = self.flags(("nulls_not_distinct", *_DEFER))
                return unique(*cols(self.columns), name=self.name(), **flags)
            case "foreign_key":
                target, columns = cast(tuple[str, list[str]], self.target)
                attrs = [b.attr_of[target][c] for c in columns]
                return foreign_key(
                    cols(self.columns),
                    lambda: [cast(ColumnBase, getattr(b.classes[target], a)) for a in attrs],
                    name=self.name(),
                    on_delete=b.action(d.line, d.attrs.get("on_delete"), "on_delete"),
                    on_update=b.action(d.line, d.attrs.get("on_update"), "on_update"),
                    **self.flags((*_DEFER, "not_valid")),
                )
            case "check":
                name = self.name() or self.check_name
                return check(name, sql(d.keys), **self.flags(("not_valid",)))
            case "rls":
                options = dict(_items(d.keys, path, d.at[""]))
                if [k for k in options if k not in ("force", "disabled")] or any(options.values()):
                    raise b.error(d.line, "@@rls takes force and/or disabled")
                return rls(enabled="disabled" not in options, force="force" in options)
            case "policy":
                return self.policy()
            case _:
                return self.index(cols)

    def index(self, cols: Callable[[Sequence[str]], list[ColumnBase]]) -> Index:
        d, b = self.d, self.builder
        name = self.name()
        if name is None:
            suffix = "key" if "unique" in d.attrs else "idx"
            name = _made_name(f"{self.spec.name}_{'_'.join(self.columns)}_{suffix}")
        key = _key_text(self.spec.schema, self.spec.name, b.default_schema)
        b.index_lines[key, name] = d.line
        nulls = self.flags(("nulls_not_distinct",))
        item = (unique_index if self.flags(("unique",))["unique"] else index)(name, **nulls)
        ops = _items(d.attrs.get("ops"), b.path, d.at.get("ops", d.line), dotted=True)
        if [v for _k, v in ops if v is not None]:
            raise b.error(d.line, "@ops takes operator class names (default for none)")
        opclass: str | list[str | None] | None = None
        if len(ops) == 1:
            opclass = None if ops[0][0] == "default" else ops[0][0]
        elif ops:
            opclass = [None if k == "default" else k for k, _v in ops]
        if "using" in d.attrs or opclass is not None:
            method = d.attrs.get("using") or "btree"
            item = item.using(method, opclass)
        if self.columns:
            item = item.on(*cols(self.columns))
        elif b.mysql:
            item = item.on(*self.mysql_keys(cols))
        elif opclass is None:
            item = item.on(sql(d.keys))
        else:  # expressions: each key its operator class, before ASC/DESC/NULLS (L2)
            keys = _index_keys(d.keys, b.path, d.at[""])
            per_key = item.opclasses(len(keys))
            keyed = [
                _with_opclass(k, o, b.path, d.at[""]) if o else k
                for k, o in zip(keys, per_key, strict=True)
            ]
            item = item.using(item.method or "btree").on(*map(sql, keyed))
        if "with" in d.attrs:
            item = item.with_(**b.storage(d.attrs["with"], d.at["with"]))
        if where := d.attrs.get("where"):
            item = item.where(sql(where))
        return item

    def mysql_keys(
        self, cols: Callable[[Sequence[str]], list[ColumnBase]]
    ) -> Iterator[ExprBase | OrderBy]:
        """MySQL tells a column from an expression: ``a DESC, lower(b)``."""
        known = {c.name for c in self.spec.columns}
        for key in _index_keys(self.d.keys, self.builder.path, self.d.at[""]):
            m = re.fullmatch(r"(.*?)(?:\s+(ASC|DESC))?", key, re.IGNORECASE | re.DOTALL)
            assert m is not None
            text = m[1]
            word = _unquote(text) if re.fullmatch(_ONE, text) and text[0] == "`" else text
            if word in known:
                item: ExprBase = cols([word])[0]
            else:
                while text.startswith("(") and group_end(text, 0) == len(text):
                    text = text[1:-1].strip()
                item = sql(text)
            yield desc(item) if (m[2] or "").upper() == "DESC" else item

    def policy(self) -> Constraint:
        d, b = self.d, self.builder
        name = _string(d.keys, b.path, d.line, "@@policy")
        command = d.attrs.get("for") or "all"
        if command not in _COMMANDS:
            raise b.error(d.line, f"@for({command}): use {', '.join(_COMMANDS)}")
        roles = [k for k, _v in _items(d.attrs.get("to"), b.path, d.at.get("to", d.line))]
        roles = roles or ["public"]
        using, with_check = d.attrs.get("using"), d.attrs.get("with_check")
        restrictive = b.flag(d.attrs, "restrictive", d.line)
        return policy(
            name,
            for_=command,
            to=roles,
            using=sql(using) if using else None,
            with_check=sql(with_check) if with_check else None,
            as_="restrictive" if restrictive else "permissive",
        )


def load_schema(
    text: str, path: str = "schema.mizzle", *, dialect: str = "postgresql"
) -> tuple[list[type[Table]], list[SchemaObject]]:
    """The tables and views of a ``.mizzle`` file, and its roles and enum types."""
    return _Builder(path, _Parser(text, path).parse(), dialect).build()


def load(
    text: str, path: str = "schema.mizzle", *, dialect: str = "postgresql"
) -> list[type[Table]]:
    """The tables and views a ``.mizzle`` file defines, as classes."""
    return load_schema(text, path, dialect=dialect)[0]


def to_snapshot(text: str, path: str = "schema.mizzle", *, dialect: str = "postgresql") -> Snapshot:
    builder = _Builder(path, _Parser(text, path).parse(), dialect)
    tables, objects = builder.build()
    try:
        if builder.sqlite:
            from mizzle.dialects.sqlite import SQLiteDialect
            from mizzle.dialects.sqlite.ddl import create_statements

            snapshot = build_snapshot(tables, SQLiteDialect(), objects=objects)
            builder.check_sqlite_tables(snapshot)
            create_statements(snapshot)
            return snapshot
        if builder.mysql:
            from mizzle.dialects.mysql import MySQLDialect

            snapshot = build_snapshot(tables, MySQLDialect(), objects=objects)
            builder.check_mysql_tables(snapshot)
            return snapshot
        return build_snapshot(tables, PostgresDialect(), objects=objects)
    except SchemaError as exc:
        raise builder.located(exc) from exc


def to_python(
    text: str,
    path: str = "schema.mizzle",
    *,
    dialect: str = "postgresql",
    casing: Casing | None = None,
) -> str:
    """A Python schema module for a ``.mizzle`` file, for a config with this ``casing``: the
    columns keep the names the file gives them."""
    source = path.replace("\\", "/").rsplit("/", 1)[-1]
    snapshot = to_snapshot(text, path, dialect=dialect)
    names: dict[str, str] = {}
    uuids: set[tuple[str, str, str]] = set()
    if dialect == "mysql":
        from mizzle.dialects.mysql.types import quoted

        for table in load(text, path, dialect=dialect):
            info = table.__table__
            schema = info.schema or _DEFAULT_SCHEMAS["mysql"]
            uuids |= {
                (schema, info.name, c.db_name())
                for c in info.columns.values()
                if c.accepts == (UUID,)
            }
        for _schema, name, values, _line in _Parser(text, path).parse().enums.values():
            names[f"enum({','.join(map(quoted, values))})"] = name
    return render_schema_module(snapshot, f"`mizzle schema` from {source}", casing, names, uuids)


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
_PLAIN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TEXT_TYPE = re.compile(r"(?:text|(?:var)?char|character(?: varying)?)(?:\(\d+\))?", re.IGNORECASE)
_STRING = re.compile(r"'((?:[^']|'')*)'(?:::(?:text|character varying|(bpchar)))?")


def _fits(sql_text: str) -> bool:
    """Whether SQL from the database reads back exactly from @attr(...). The .mizzle reader
    splits text unlike PostgreSQL ("a\\" is a whole name there, a string may span lines), so
    a crafted default or index in a pulled database could end early and add attributes.
    The file is read with plain line ends, so a carriage return is lost."""
    if "\r" in sql_text:
        return False
    try:
        parser = _Parser(f"({sql_text})", "")
        parser.expect("(")
        return parser.raw() == sql_text == sql_text.strip() and parser.peek().kind == "eof"
    except SchemaError:
        return False


def _safe_text(value: str) -> bool:
    """Whether a "quoted" or `quoted` value reads back as value: one line, without control
    characters. Any space or joined emoji is fine."""
    return not any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in value)


_WRITTEN = str.maketrans({v: f"\\{k}" for k, v in _ESCAPES.items()})


def _text(value: str) -> str:
    return '"' + value.translate(_WRITTEN) + '"'


def _name(value: str) -> str:
    """A name as the reader reads it: plain, or in backticks."""
    if _PLAIN.fullmatch(value) and value not in ("as",):
        return value
    return "`" + value.replace("`", "``") + "`"


@final
class _Writer:
    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot: Snapshot = snapshot
        self.missing: list[str] = []
        self.out: list[str] = []
        self.labels: dict[str, list[str]] = {}  # the same type -> its values
        self.enum_types: dict[str, str] = {}  # type as SQL prints it -> .mizzle name
        self.default_schema: str = _DEFAULT_SCHEMAS.get(snapshot["dialect"], "public")
        self.mysql: bool = snapshot["dialect"] == "mysql"

    def key(self, schema: str | None, name: str) -> str:
        return _key_text(schema, name, self.default_schema)

    def render(self) -> str:
        extra = set(self.snapshot) - {
            *("version", "dialect", "id", "prev_id", "tables", "enums", "schemas"),
            *("views", "roles", "existing_roles"),  # an existing role is not declared
        }
        self.missing += [f"{k}" for k in sorted(extra)]
        for r in self.snapshot.get("roles", {}).values():
            self.role(r)
        for e in self.snapshot.get("enums", {}).values():
            self.enum(e)
        if self.mysql:
            self.mysql_enums()
        for t in self.snapshot["tables"].values():
            self.table(t)
        for v in self.snapshot.get("views", {}).values():
            self.view(v)
        if self.missing:
            more = f" and {len(self.missing) - 10} more" if len(self.missing) > 10 else ""
            listed = ", ".join(self.missing[:10]) + more
            raise SchemaError(f"the .mizzle language cannot write these yet: {listed}")
        return "\n".join(self.out)

    def ok(self, *names: str, text: bool = False) -> bool:
        """Whether each reads back; "text" also holds a newline or tab, escaped (H30)."""
        bad = [n for n in names if not _safe_text(n.translate(_WRITTEN) if text else n)]
        self.missing += [f"{'text' if text else 'name'} {n!r}" for n in bad]
        return not bad

    def role(self, r: RoleSnap) -> None:
        if not self.ok(r["name"]):
            return
        flags = [f"@{f}" for f in ("login", "create_db", "create_role") if r[f]]
        flags += [] if r["inherit"] else ["@no_inherit"]
        self.out += [" ".join([f"role {_name(r['name'])}", *flags]), ""]

    def enum(self, e: EnumSnap) -> None:
        if not self.ok(e["schema"], e["name"], *e["values"]):
            return
        printed = enum_type(e["schema"], e["name"])
        name = self.key(e["schema"], e["name"])
        self.enum_types[printed] = name
        self.labels[printed] = e["values"]
        values = ", ".join(v if _PLAIN.fullmatch(v) else _text(v) for v in e["values"])
        self.out += [f"enum {name} {{ {values} }}" if values else f"enum {name} {{ }}", ""]

    def mysql_enums(self) -> None:
        """An enum for each list of ENUM labels. MySQL has no name for it: the first column
        that uses it gives one."""
        from mizzle.dialects.mysql.migrations import enum_labels

        for t in self.snapshot["tables"].values():
            for c in t["columns"].values():
                labels = enum_labels(c["type"])
                if c["type"] in self.enum_types or not labels:
                    continue
                if not all(map(_safe_text, labels)):
                    continue  # written as the type itself
                base = re.sub(r"\W", "_", f"{_singular(t['name'])}_{c['name']}")
                name, n = base, 2
                while name in self.enum_names():
                    name, n = f"{base}{n}", n + 1
                self.enum_types[c["type"]] = name
                values = ", ".join(v if _PLAIN.fullmatch(v) else _text(v) for v in labels)
                self.out += [f"enum {_name(name)} {{ {values} }}", ""]

    def mysql_type(self, sql_type: str) -> tuple[str, bool]:
        """The type in a file, and whether it is @unsigned."""
        from mizzle.dialects.mysql.types import builder

        if sql_type in self.enum_types:
            return _name(self.enum_types[sql_type]), False
        kind, args = builder(sql_type)
        if kind == "custom":
            if not _safe_text(sql_type):
                self.missing.append(f"type {sql_type!r}")
            return "`" + sql_type.replace("`", "``") + "`", False
        zoned = "tz=True" in args
        sizes = [a.removeprefix("precision=") for a in args if "=True" not in a]
        kind = "timestamptz" if zoned else {"double_precision": "double"}.get(kind, kind)
        return kind + (f"({', '.join(sizes)})" if sizes else ""), "unsigned=True" in args

    def mysql_default(self, c: ColumnSnap, where: str) -> str:
        """@default(...) with the plainest text that reads back as the same."""
        from mizzle.dialects.mysql import text as mysql
        from mizzle.dialects.mysql.ddl import NOW, precision

        default, kind = c["default"] or "", c["type"]
        if default == NOW + precision(kind):
            return "@default(now())"
        text = mysql.one_form(default)
        if text.startswith("'") and mysql.skip(text, 0) == len(text):
            value = mysql.unquote(text)
            if kind == "tinyint(1)" and value in ("0", "1"):
                return f"@default({'true' if value == '1' else 'false'})"
            number = re.match(r"(small|big)?int|decimal|double", kind)
            if number and re.fullmatch(r"-?\d+(\.\d+)?", value):
                return f"@default({value})"
            if kind in self.enum_types and _PLAIN.fullmatch(value) and value.upper() != "NULL":
                return f"@default({value})"
            if _safe_text(value.translate(_WRITTEN)):
                return f"@default({_text(value)})"
        return f"@default({self.sql(text, f'{where}.{c["name"]}: default')})"

    def type_name(self, sql_type: str) -> str:
        if self.snapshot["dialect"] == "sqlite":
            from mizzle.dialects.sqlite.types import builder_name

            if name := builder_name(sql_type):
                return name
            if not _safe_text(sql_type):
                self.missing.append(f"type {sql_type!r}")
            return "`" + sql_type.replace("`", "``") + "`"
        base = sql_type
        while base.endswith("[]"):
            base = base[:-2]
        array = "[]" if base != sql_type else ""
        if base in self.enum_types:
            return self.enum_types[base] + array
        printed = base
        for pattern, short in _TYPE_NAMES:
            if m := re.fullmatch(pattern, base):
                base = m.expand(short)
                break
        pattern = r"(\w+)(?:\((\d+(?:,\s*\d+)*)\))?"
        if base.startswith("numeric("):
            pattern = r"(numeric)\((\d+(?:,\s*-?\d+)?)\)"
        if (m := re.fullmatch(pattern, base)) and m.group(1) not in self.enum_names():
            args = [int(a) for a in m.group(2).split(",")] if m.group(2) else []
            built = _builtin(m.group(1), args, None)
            if built is None:
                return base + array
            # Only if the word reads back as this very type (S03): a domain named "double"
            # is printed double, which would read back as double precision.
            if not isinstance(built, str) and normalize_type(built.sql_type) == normalize_type(
                printed
            ):
                return base + array
        # Anything else (a domain in a schema, interval day to second): as SQL prints it.
        if not _safe_text(sql_type):
            self.missing.append(f"type {sql_type!r}")
        return "`" + sql_type.replace("`", "``") + "`"

    def enum_names(self) -> set[str]:
        return set(self.enum_types.values())

    def sql(self, text: str, what: str) -> str:
        if not _fits(text):
            self.missing.append(f"{what} {text!r}")
        return text

    def table(self, t: TableSnap) -> None:
        if not self.ok(t["schema"], t["name"], *t["columns"]):
            return
        name, where = t["name"], f"{t['schema']}.{t['name']}"
        head = [f"table {self.key(t['schema'], name)}"]
        if comment := t.get("comment"):
            head.append(f"@comment({_text(comment)})") if self.ok(comment, text=True) else None
        if t.get("unlogged"):
            head.append("@unlogged")
        if options := t.get("options"):
            head.append(f"@storage({self.options(options)})")
        pk = t["primary_key"]
        single_pk = (
            pk["columns"][0]
            if pk
            and len(pk["columns"]) == 1
            and pk["name"] == f"{name}_pkey"
            and t["columns"][pk["columns"][0]]["not_null"]
            else None
        )
        uniques = {
            u["columns"][0]: u
            for u in t["uniques"].values()
            if len(u["columns"]) == 1 and u["name"] == f"{name}_{u['columns'][0]}_key"
        }
        refs: dict[str, str] = {}
        long_fks: list[ForeignKeySnap] = []
        for fk in t["foreign_keys"].values():
            col = fk["columns"][0]
            target = f"{fk['ref_schema']}.{fk['ref_table']}"
            if target not in self.snapshot["tables"]:
                self.missing.append(f"{where}: foreign key {fk['name']!r} to {target} (not pulled)")
                continue
            if len(fk["columns"]) == 1 and fk["name"] == f"{name}_{col}_fkey":
                ref_name = self.key(fk["ref_schema"], fk["ref_table"])
                refs[col] = f"-> {ref_name}.{_name(fk['ref_columns'][0])}" + self.fk_options(fk)
            else:
                long_fks.append(fk)
        rows: list[tuple[str, str, str]] = []
        for c in t["columns"].values():
            rows.append(self.column(where, t, c, single_pk, uniques, refs))
        lines = [" ".join(head) + " {"]
        lines += _aligned(rows)
        if pk and single_pk is None:
            line = f"  @@id({_names(pk['columns'])})" + self.named(pk["name"], f"{name}_pkey")
            lines.append(line + _defer(pk))
        for u in t["uniques"].values():
            if len(u["columns"]) == 1 and uniques.get(u["columns"][0]) is u:
                continue  # written as @unique on the column
            default = f"{name}_{'_'.join(u['columns'])}_key"
            line = f"  @@unique({_names(u['columns'])})" + self.named(u["name"], default)
            lines.append(
                line + (" @nulls_not_distinct" if u.get("nulls_not_distinct") else "") + _defer(u)
            )
        for fk in long_fks:
            target = self.key(fk["ref_schema"], fk["ref_table"])
            line = (
                f"  @@foreign_key({_names(fk['columns'])}) -> {target}({_names(fk['ref_columns'])})"
            )
            lines.append(line + self.named(fk["name"], None) + self.fk_options(fk))
        unnamed = 0
        for ck in t["checks"].values():
            default = _made_name(f"{name}_check" + (str(unnamed) if unnamed else ""))
            named = self.named(ck["name"], default)
            unnamed += not named
            expr = self.sql(ck["expression"], f"{where}: check")
            lines.append(
                f"  @@check({expr})" + named + (" @not_valid" if ck.get("not_valid") else "")
            )
        for i in t["indexes"].values():
            lines.append(self.index(name, where, i))
        if r := t.get("rls"):
            rls_options = [
                o for o, on in (("force", r["force"]), ("disabled", not r["enabled"])) if on
            ]
            lines.append(f"  @@rls({', '.join(rls_options)})" if rls_options else "  @@rls")
        for p in t.get("policies", {}).values():
            lines.append(self.policy(where, p))
        self.out += [*lines, "}", ""]

    def column(
        self,
        where: str,
        t: TableSnap,
        c: ColumnSnap,
        single_pk: str | None,
        uniques: Mapping[str, object],
        refs: dict[str, str],
    ) -> tuple[str, str, str]:
        attrs: list[str] = []
        if self.mysql:
            sql_type, unsigned = self.mysql_type(c["type"])
            attrs += ["@unsigned"] if unsigned else []
        else:
            sql_type = self.type_name(c["type"])
        identity = c.get("identity")
        if c["name"] == single_pk:
            pk = t["primary_key"]
            assert pk is not None
            attrs.append("@id" + _flags(pk, _DEFER))
        elif not c["not_null"]:
            sql_type += "?"
        if identity is not None:
            attrs.append(_identity(c["type"], identity))
        if generated := c.get("generated"):
            expr = self.sql(generated["expression"], f"{where}.{c['name']}: generated")
            attrs.append(f"@generated({expr})")
            if not generated["stored"]:
                attrs.append("@virtual")
        if c["name"] in uniques:
            u = cast(dict[str, object], uniques[c["name"]])
            attrs.append("@unique" + _flags(u, ("nulls_not_distinct", *_DEFER)))
        if c.get("on_update"):
            attrs.append("@on_update_now")
        if self.mysql and c["default"] is not None:
            attrs.append(self.mysql_default(c, where))
        elif c["default"] is not None:
            default = c["default"]
            # A string with a line end does not read back as SQL, but does as "text".
            plain = _STRING.fullmatch(default) if _TEXT_TYPE.fullmatch(c["type"]) else None
            if plain and plain[2] and not re.match(r"char(acter)?(\(|$)", c["type"]):
                plain = None  # the cast from bpchar drops the spaces at the end
            if default.lower() == "null" and default in self.labels.get(c["type"], ()):
                attrs.append(f"@default(({default}))")  # the bare word is the enum's label
            elif plain and not _fits(default):
                value = plain[1].replace("''", "'")
                attrs.append(f"@default({_text(value)})") if self.ok(value, text=True) else None
            else:
                attrs.append(f"@default({self.sql(default, f'{where}.{c["name"]}: default')})")
        if collation := c.get("collation"):
            attrs.append(f"@collate({_text(collation)})") if self.ok(collation) else None
        if comment := c.get("comment"):
            attrs.append(f"@comment({_text(comment)})") if self.ok(comment, text=True) else None
        if c["name"] in refs:
            attrs.append(refs[c["name"]])
        return _name(c["name"]), sql_type, " ".join(attrs)

    def fk_options(self, fk: dict[str, object] | object) -> str:
        fk = cast(dict[str, object], fk)
        text = ""
        for action in ("on_delete", "on_update"):
            if value := fk.get(action):
                text += f" @{action}({cast(str, value).replace(' ', '_')})"
        for flag in (*_DEFER, "not_valid"):
            if fk.get(flag):
                text += f" @{flag}"
        return text

    def named(self, name: str, default: str | None) -> str:
        if name == default:
            return ""
        return f" @name({_text(name)})" if self.ok(name) else ""

    def options(self, options: dict[str, str]) -> str:
        items: list[str] = []
        for k, v in options.items():
            if not (_PLAIN.fullmatch(k) and self.ok(v)):
                self.missing.append(f"option {k}")
                continue
            items.append(f"{k}: {v if re.fullmatch(r'-?\d+|true|false', v) else _text(v)}")
        return ", ".join(items)

    def index(self, table: str, where: str, i: IndexSnap) -> str:
        if "expression" in i:
            keys = i["expression"]
            if self.mysql:
                from mizzle.dialects.mysql.introspect import index_parts

                keys = ", ".join(
                    (_name(text) if plain else text) + (" DESC" if down else "")
                    for text, plain, down in index_parts(keys)
                )
            keys = self.sql(keys, f"{where}: index")
            default = None
        else:
            keys = _names(i["columns"])
            suffix = "key" if i["unique"] else "idx"
            default = _made_name(f"{table}_{'_'.join(i['columns'])}_{suffix}")
        line = f"  @@index({keys})" + (" @unique" if i["unique"] else "")
        line += self.named(i["name"], default)
        opclasses = i.get("opclasses", [])
        if "method" in i:
            line += f" @using({i['method']})"
        if any(opclasses):
            if len(set(opclasses)) == 1:
                line += f" @ops({opclasses[0]})"
            else:
                line += f" @ops({', '.join(o or 'default' for o in opclasses)})"
        if options := i.get("options"):
            line += f" @with({self.options(options)})"
        if i.get("nulls_not_distinct"):
            line += " @nulls_not_distinct"
        if i["where"]:
            line += f" @where({self.sql(i['where'], f'{where}: index where')})"
        return line

    def policy(self, where: str, p: PolicySnap) -> str:
        if not self.ok(p["name"], *p["roles"]):
            return ""
        line = f"  @@policy({_name(p['name'])})"
        if p["command"] != "all":
            line += f" @for({p['command']})"
        if p["roles"] != ["public"]:
            line += f" @to({_names(p['roles'])})"
        if p["using"] is not None:
            line += f" @using({self.sql(p['using'], f'{where}: policy')})"
        if p["with_check"] is not None:
            line += f" @with_check({self.sql(p['with_check'], f'{where}: policy')})"
        if not p["permissive"]:
            line += " @restrictive"
        return line

    def view(self, v: ViewSnap) -> None:
        if not self.ok(v["schema"], v["name"], *v["columns"]):
            return
        where = f"{v['schema']}.{v['name']}"
        head = [f"view {self.key(v['schema'], v['name'])}"]
        head += [
            f"@{o}" for o in ("materialized", "security_invoker", "security_barrier") if v.get(o)
        ]
        if check_option := v.get("check_option"):
            head.append(f"@check_option({check_option})")
        rows = [
            (_name(n), self.type_name(c["type"]) + ("" if c["not_null"] else "?"), "")
            for n, c in v["columns"].items()
        ]
        lines = [" ".join(head) + " {", *_aligned(rows)]
        lines += [self.index(v["name"], where, i) for i in v.get("indexes", {}).values()]
        query = self.sql(v["definition"].strip(), f"{where}: view query")
        # Only indent the first line. Continuation whitespace belongs to the SQL (S29).
        self.out += [*lines, "} as (", f"  {query}", ")", ""]


def _key_text(schema: str | None, name: str, default_schema: str = "public") -> str:
    """Quote each part so a literal dot never turns into a schema separator (S43)."""
    return _name(name) if schema in (None, default_schema) else f"{_name(schema)}.{_name(name)}"


def _names(names: Sequence[str]) -> str:
    return ", ".join(_name(n) for n in names)


def _flags(snap: object, names: Sequence[str]) -> str:
    found = [n for n in names if cast(dict[str, object], snap).get(n)]
    return f"({', '.join(found)})" if found else ""


def _defer(snap: object) -> str:
    return "".join(f" @{n}" for n in _DEFER if cast(dict[str, object], snap).get(n))


def _identity(sql_type: str, identity: object) -> str:
    i = cast(dict[str, int | bool], identity)
    options = [] if i["always"] else ["by_default"]
    increment = int(i["increment"])
    low, high = sequence_defaults(sql_type, increment)
    low, high = int(i.get("min_value", low)), int(i.get("max_value", high))
    if increment != 1:
        options.append(f"increment: {increment}")
    if i["start"] != (low if increment > 0 else high):
        options.append(f"start: {i['start']}")
    for option in ("min_value", "max_value", "cache"):
        if option in i:
            options.append(f"{option}: {i[option]}")
    if i.get("cycle"):
        options.append("cycle")
    return f"@identity({', '.join(options)})" if options else "@identity"


def _aligned(rows: list[tuple[str, str, str]]) -> list[str]:
    width = max((len(r[0]) for r in rows), default=0)
    type_width = max((len(r[1]) for r in rows), default=0)
    return [f"  {n:<{width}} {ty:<{type_width}} {a}".rstrip() for n, ty, a in rows]


def to_mizzle(snapshot: Snapshot) -> str:
    """A ``.mizzle`` file for a snapshot (``mizzle pull --out app.mizzle``). Raises
    SchemaError naming what it cannot write."""
    return _Writer(snapshot).render()


# -- formatter ------------------------------------------------------------------------


def format_mizzle(text: str, path: str = "schema.mizzle", *, dialect: str = "postgresql") -> str:
    """The file with one layout: two-space indents, one space between the parts of a line,
    the columns of a table lined up, at most one blank line in a row. Text inside ( ) is
    SQL and stays as written. A file that does not load is an error; the result is checked
    to describe the same schema."""
    # One line ending: lines inside ( ) kept their \r (H29). A lone \r is a space.
    text = text.removeprefix("\ufeff").replace("\r\n", "\n")  # (F40)
    before = to_snapshot(text, path, dialect=dialect)
    out: list[tuple[str, bool]] = []  # (line, kept as written)
    opens: set[int] = set()  # lines of out that end in {, before any comment
    group: list[tuple[int, str, list[str]]] = []  # a run of column lines: (index, indent, parts)
    braces, parens, block = 0, 0, ""

    def flush() -> None:
        widths = [max(len(parts[k]) for _, _, parts in group) for k in (0, 1)] if group else []
        for i, indent, parts in group:
            padded = [
                w.ljust(widths[k]) if k < 2 and k + 1 < len(parts) else w
                for k, w in enumerate(parts)
            ]
            out[i] = (indent + " ".join(padded), False)
        group.clear()

    def track(kind: str, tok: str) -> None:
        nonlocal parens, braces
        if kind not in ("ws", "comment"):  # a comment may end in { too
            opens.discard(len(out))
            if kind == "op" and tok == "{":
                opens.add(len(out))
        if kind == "op" and tok in "()":
            parens += 1 if tok == "(" else -1
        elif kind == "op" and tok in "{}" and parens == 0:
            braces += 1 if tok == "{" else -1

    for raw, carried in zip(text.split("\n"), _carried(text), strict=True):
        if parens > 0:  # inside ( ): SQL, as written
            flush()
            for m in _scan(raw[carried:], parens):  # a { or } after the ")" counts too (F36)
                track(cast(str, m.lastgroup), m.group())
            out.append((raw, True))
            continue
        parts: list[str] = []  # the line's words; text inside ( ) stays in one word
        depth, first, gap = braces, "", True
        for m in _scan(raw):
            kind, tok = cast(str, m.lastgroup), m.group()
            if kind == "comment":
                tok = tok.rstrip()
            if kind == "ws" and parens == 0:
                gap = True
                continue
            if not first:
                first = tok if kind in ("op", "name") else f"<{kind}>"
                depth -= first == "}"
            if gap:
                parts.append(tok)
            else:
                parts[-1] += tok
            gap = False
            track(kind, tok)
        if not parts:
            flush()
            out.append(("", False))
            continue
        if depth == 0 and first in ("table", "view", "enum", "role"):
            block = first
        indent = "  " * max(depth, 0)
        out.append((indent + " ".join(parts), False))
        if (
            depth == 1
            and block in ("table", "view")
            and first not in ("@", "@@", "}", "<comment>")
            and len(parts) >= 2
            and parens == 0
        ):
            group.append((len(out) - 1, indent, parts))
        else:
            flush()
    flush()
    lines: list[str] = []
    last = -1  # where lines[-1] is in out
    for i, (line, kept) in enumerate(out):
        nxt = next((n.lstrip() for n, _ in out[i + 1 :] if n), "")
        if (
            not kept
            and line == ""
            and (not lines or lines[-1] == "" or last in opens or nxt.startswith("}"))
        ):
            continue
        lines.append(line)
        last = i
    while lines and lines[-1] == "":
        lines.pop()
    formatted = "\n".join(lines) + "\n"
    after = to_snapshot(formatted, path, dialect=dialect)
    if {**after, "id": ""} != {**before, "id": ""}:  # pragma: no cover - a formatter bug
        raise SchemaError(f"{path}: formatting would change the schema; please report this")
    return formatted
