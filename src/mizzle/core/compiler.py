"""Base SQL compiler. Walks a node tree and emits SQL text plus bind parameters.

Dialects subclass ``Compiler`` and override hooks (``param_marker``, ``returning_clause``...).
"""

from __future__ import annotations

import datetime
import enum
import json
import math
import re
import uuid
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING, cast

from mizzle.core.errors import QueryError
from mizzle.core.naming import Casing
from mizzle.core.schema.column import MISSING, ColumnBase
from mizzle.core.sql.alias import TableAlias, real_table
from mizzle.core.sql.functions import (
    CaseBase,
    array_collection,
    array_type_of,
    check_array_operand,
    column_of,
    membership_values,
    typed_case,
)
from mizzle.core.sql.nodes import (
    Aggregate,
    AnyAll,
    Between,
    BinaryOp,
    BoolOp,
    Cast,
    CteColumn,
    Cube,
    Excluded,
    Exists,
    ExprBase,
    Fragment,
    Frame,
    Func,
    GroupingSets,
    Identifier,
    InList,
    Node,
    Not,
    Nullable,
    Operation,
    OrderBy,
    Over,
    Param,
    Placeholder,
    Postfix,
    PostfixOp,
    Raw,
    Rollup,
    Star,
    Window,
)

if TYPE_CHECKING:
    from mizzle.core.query.insert import Insert, OnConflict
    from mizzle.core.query.returning import Returning
    from mizzle.core.query.select import CompoundBase, Cte, SelectBase, Slot, Source
    from mizzle.core.query.update import Delete, Update
    from mizzle.core.schema.table import Table


def page_count(name: str, value: object) -> int:
    """Both databases bind LIMIT and OFFSET as signed 64-bit integers."""
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value < 2**63:
        raise QueryError(f"{name} must be a non-negative int within signed 64-bit range")
    return value


@dataclass(frozen=True)
class CompiledQuery:
    sql: str
    params: tuple[object, ...]
    placeholders: tuple[Placeholder | None, ...]  # per param slot; set where a placeholder sits
    # True when the statement contains raw ``sql(...)``, which might change session state
    # (SET, LISTEN, advisory locks...); the pool then resets the connection after use.
    raw: bool = False
    # True when any SELECT in it (also in a CTE or subquery) takes row locks (FOR UPDATE):
    # it must run on the primary.
    locking: bool = False
    # True when a Python .on_update() hook supplied a value: a prepared query must compile
    # again on each execution so the hook runs every time, not once at prepare().
    dynamic: bool = False
    # True when it calls a function named with func(): mizzle cannot know it leaves the
    # session alone (set_config, pg_advisory_lock...), so the connection is reset after it.
    # It may also write (nextval, a user function), so it is never run again after a lost
    # connection (R6). A replica may still run it: a write fails there with an error.
    opaque: bool = False
    # True when the statement writes at any level, including a data-modifying CTE inside a
    # SELECT. Such a SELECT is a write: it must run on the primary, must never be retried,
    # and explain(analyze=True) must refuse it.
    writes: bool = False

    @property
    def session_safe(self) -> bool:
        return not (self.raw or self.opaque)

    @property
    def pure_read(self) -> bool:
        """No row locks and no writes: a replica may run it."""
        return not (self.locking or self.writes)

    @property
    def has_placeholders(self) -> bool:
        return any(p is not None for p in self.placeholders)

    def bind(self, values: Mapping[str, object]) -> CompiledQuery:
        """Fill placeholder slots with ``values`` (by placeholder name)."""
        names = {p.name for p in self.placeholders if p is not None}
        if missing := names - values.keys():
            raise QueryError(f"missing values for placeholders: {', '.join(sorted(missing))}")
        if extra := values.keys() - names:
            raise QueryError(f"unknown placeholders: {', '.join(sorted(extra))}")
        params: list[object] = []
        for value, p in zip(self.params, self.placeholders, strict=True):
            if p is not None:
                value = values[p.name]
                if p.page_count is not None:
                    value = page_count(p.page_count, value)
                if p.nonempty is not None:
                    check_array_operand(value, p.column, array=p.nonempty == "array")
                if p.in_list:  # as a literal list (G28)
                    value = _list_values(p.column, value)
                if p.validate_write and p.column is not None:
                    p.column.validate(value)
                value = _bound(p.column, value) if p.column else value
            params.append(value)
        return CompiledQuery(
            self.sql,
            tuple(params),
            (None,) * len(params),
            self.raw,
            self.locking,
            self.dynamic,
            self.opaque,
            self.writes,
        )


_JSON = ("json", "jsonb")
# A comparison with its sides swapped: a < b is b > a.
_MIRRORED = {"=": "=", "<>": "<>", "<": ">", "<=": ">=", ">": "<", ">=": "<="}
# Integer column types and the bound of their values (F28, F30).
_INT_LIMITS = {
    "smallint": 2**15,
    "smallserial": 2**15,
    "integer": 2**31,
    "serial": 2**31,
    "bigint": 2**63,
    "bigserial": 2**63,
}


def _ints(column: ColumnBase, value: object) -> tuple[int | None, list[object]]:
    """The bound of ``column``'s integer type (None: not an integer type) and the values
    to check against it: ``value``, or each element of an integer array, nested lists
    too (G27)."""
    limit = _INT_LIMITS.get(column.base_column().sql_type)
    if limit is None or column.item is None:
        return limit, [value]
    leaves: list[object] = []

    def visit(item: object, depth: int) -> None:
        if not array_collection(item):
            leaves.append(item)
            return
        if depth == 6:
            raise QueryError("too many array dimensions")
        for child in item:
            visit(child, depth + 1)

    visit(value, 0)
    return limit, leaves


def _whole(value: object) -> bool:
    """An int, or a float or Decimal with no fraction (2.0, 3e9); not a bool."""
    match value:
        case bool():
            return False
        case int():
            return True
        case float():
            return value.is_integer()
        case Decimal():
            return value.is_finite() and value == value.to_integral_value()
        case _:
            return False


def _too_big(column: ColumnBase, value: object) -> list[int]:
    """The whole numbers in ``value`` that ``column``'s integer type cannot hold; 3e9 too
    (H08)."""
    limit, values = _ints(column, value)
    if limit is None:
        return []
    ints = (int(cast("int | float | Decimal", v)) for v in values if _whole(v))
    return [v for v in ints if not -limit <= v < limit]


def _as_ints(value: object) -> object:
    """``value`` with each whole float or Decimal as an int, nested lists too: the integer
    type a too big one is sent as must get an int (H08)."""
    if array_collection(value):
        return [_as_ints(v) for v in value]
    if _whole(value) and not isinstance(value, int):
        return int(cast("float | Decimal", value))
    return value


def _name(column: ColumnBase) -> str:
    """``column``'s name, or its element's for the array type of a scalar column."""
    return (column if column.table is not None else column.base_column()).qualified_name


def _list_values(column: ColumnBase | None, value: object) -> Sequence[object]:
    """A list of candidates, not a multidimensional array PostgreSQL would flatten."""
    if not isinstance(value, Collection):
        raise QueryError("in_()/not_in() need a sequence of values")
    items = membership_values(value)
    # JSON arrays and vectors can themselves be individual candidates.
    accepts = column.base_column().accepts if column is not None else ()
    if accepts is not None and any(
        array_collection(v) and (object in accepts or not isinstance(v, accepts)) for v in items
    ):
        raise QueryError("in_()/not_in() need a flat list of values")
    return items


def _bound(column: ColumnBase, value: object) -> object:
    """A placeholder's value. Its type was fixed at compile time, so an int too big for the
    integer column cannot be cast as a literal is (F28): a clear error, not a DataError."""
    if _too_big(column, value):
        raise QueryError(
            f"{_name(column)} holds {column.base_column().sql_type} values; the placeholder "
            "value is too big for it. Pass it as a literal, or cast() the column"
        )
    return _encode(column, value)


def _encode(column: ColumnBase, value: object) -> object:
    """``value`` encoded by ``column``. A fraction or a bool next to an integer column is
    refused: the driver sent 1.9 as the integer 1, so eq(n, 1.9) matched n = 1 (F30).
    So is a value insert() refuses that the driver would coerce (H10): a float next to
    numeric (sent as its exact binary value), a datetime next to a date (truncated), a
    bool next to a number (1.0)."""
    limit, values = _ints(column, value)
    for item in values if limit is not None else ():
        if (
            isinstance(item, bool)
            or (isinstance(item, float) and not item.is_integer())
            or (isinstance(item, Decimal) and item != item.to_integral_value())
        ):
            raise QueryError(
                f"{_name(column)} is an integer column; a {type(item).__name__} "
                "next to it would be truncated. Pass an int, or cast() the column"
            )
    if limit is not None:
        return column.encode(_as_ints(value))
    accepts = column.base_column().accepts
    if accepts is not None and object not in accepts:
        _check_coercion(column, accepts, value)
    return column.encode(value)


def _check_coercion(column: ColumnBase, accepts: tuple[type, ...], value: object) -> None:
    if column.item is not None and array_collection(value):
        for item in value:
            if isinstance(item, accepts) and array_collection(item):
                continue  # vectors and other list-valued scalar types
            _check_coercion(column, accepts, item)
    elif (
        (isinstance(value, bool) and bool not in accepts)
        or (isinstance(value, float) and float not in accepts)
        or (isinstance(value, datetime.datetime) and datetime.datetime not in accepts)
    ):
        expected = " | ".join(t.__name__ for t in accepts)
        raise QueryError(f"{_name(column)} expects {expected}; got {type(value).__name__}")


def _wider_int(column: ColumnBase, value: object) -> str | None:
    """The type to send an int (or the ints of a list) as when ``column``'s own integer
    type cannot hold it: eq(Users.id, 3_000_000_000) failed to encode instead of matching
    nothing (F28)."""
    big = _too_big(column, value)
    if not big:
        return None
    wider = "bigint" if all(-(2**63) <= v < 2**63 for v in big) else "numeric"
    return wider if column.item is None else wider + "[]"


_QUOTED = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"")
_GROUP = re.compile(r"\([^()]*\)")
_QUANTIFIER = re.compile(r"^(?i:any|all|some)\s*(?=\()")
_ONE_OPERAND = re.compile(r"[\w.$:\[\]\x00]*")
# Word operators: NOT(a) is not a call, (a)OR(b) is not one operand (H04).
_OPERATOR_WORDS = frozenset(
    ("not", "and", "or", "is", "isnull", "notnull", "in", "like", "ilike", "similar", "between")
)
# A LIKE pattern's ESCAPE clause, which must stay outside the pattern's parentheses (H07).
_ESCAPE = re.compile(r"(?is)(.*\S)(\s+ESCAPE\s+'(?:[^']|'')*'\s*)")


# Where a -- cannot start an open comment: strings, quoted names, whole comments.
_CLOSED = re.compile(
    r"""(?<![\w$])[eE]'(?:\\.|''|[^'\\])*'|'(?:''|[^'])*'|"(?:""|[^"])*"|`[^`]*`"""
    r"""|(?<![\w$])(\$\w*\$).*?\1|/\*.*?\*/|--[^\n]*\n""",
    re.S,
)


def close_comment(text: str) -> str:
    """``text``, with a newline if it ends in a ``--`` comment: it would swallow the SQL
    written after it."""
    return text + "\n" if "--" in text and "--" in _CLOSED.sub(" ", text) else text


def _grouped(text: str) -> str:
    """Raw SQL used as an operand, in parentheses unless it is one operand already (a
    name, a parameter, a call, a group, ``ANY (...)``): flag <> a AND b was read as
    (flag <> a) AND b (G32). Such text keeps its form, so DDL written before is unchanged."""
    escape = _ESCAPE.fullmatch(text)
    if escape and "'" not in _QUOTED.sub("", escape[1]):  # not inside a string literal
        return _grouped(escape[1]) + escape[2]
    rest = _QUANTIFIER.sub("", _QUOTED.sub("q", text.strip()), count=1)
    while (inner := _GROUP.sub("\x00", rest)) != rest:  # NUL: no SQL text holds one
        rest = inner
    words = {w.lower() for w in cast("list[str]", re.findall(r"\w+", rest))}
    one = _ONE_OPERAND.fullmatch(rest) and not words & _OPERATOR_WORDS
    return text if one else f"({close_comment(text)})"


def no_nul(text: str) -> str:
    """``text`` unchanged; a NUL in SQL text failed as a lost connection, then retried (Q18)."""
    if "\x00" in text:
        raise QueryError(f"SQL text cannot contain a NUL character: {text!r}")
    return text


def interval_text(value: datetime.timedelta) -> str:
    """``1 day 01:00:00``, ``-1 days +23:00:00``: PostgreSQL's own interval output."""
    parts: list[str] = []
    if value.days:
        parts.append(f"{value.days} day" + ("" if value.days == 1 else "s"))
    if value.seconds or value.microseconds or not parts:
        hours, rest = divmod(value.seconds, 3600)
        clock = f"{hours:02d}:{rest // 60:02d}:{rest % 60:02d}"
        if value.microseconds:
            clock += f".{value.microseconds:06d}".rstrip("0")
        parts.append(("+" if value.days < 0 else "") + clock)
    return " ".join(parts)


def _is_query(node: object) -> bool:
    """A SELECT or UNION...: used as a value, it is a scalar subquery in parentheses."""
    if isinstance(node, ExprBase) or not isinstance(node, Node):
        return False
    from mizzle.core.query.select import CompoundBase, SelectBase  # import cycle at module level

    return isinstance(node, SelectBase | CompoundBase)


class _AliasClash(Exception):
    """A FROM item of the user's has the name of a generated alias: compile again."""

    name: str

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


def _plain_column(item: Node) -> bool:
    expr = item.expr if isinstance(item, OrderBy) else item
    return isinstance(expr, ColumnBase | CteColumn)


def _output_key(column: ColumnBase | CteColumn) -> object:
    """How a UNION's ORDER BY finds a selected column again (see ``_output_names``)."""
    return id(column) if isinstance(column, ColumnBase) else (id(column.cte), column.name)


type _Visitor = Callable[[Compiler, Node], str]
# (compiler class, node class) -> unbound visit_* method; found once, then reused.
_VISITORS: dict[tuple[type[Compiler], type[Node]], _Visitor] = {}


# ponytail: never evicted; one entry per (table, set of columns) actually inserted.
_INSERT_SQL: dict[
    tuple[type[Compiler], Casing | None, type[Table], tuple[str, ...], int, str | None], str
] = {}


class Compiler:
    """Single-use per ``compile()`` call: it accumulates params while walking the tree."""

    casing: Casing | None
    inline_literals: bool
    qualify_columns: bool
    _qualify_default: bool
    _params: list[object]
    _placeholders: list[Placeholder | None]
    _raw: bool
    _locking: bool
    _dynamic: bool
    _opaque: bool
    _writes: bool
    # (id(Param), SQL type it is compared with) -> its marker: a reused node reuses its
    # parameter, unless raw SQL holding it sits next to values of different types.
    # Marker per (node id, context). The node is kept in the value: a temporary Param (an
    # ``any_([...])`` array) freed mid-compile let the next one reuse its id() and so its
    # marker, binding the wrong values (C19).
    _bound: dict[tuple[int, str | None], tuple[Param, str]]
    _context: str | None  # the SQL type a raw operand is compared with (see operand_of)
    # table -> alias, for aliased (relational) queries; None: its own name
    _scopes: list[dict[type[Table], str | None]]
    # Per statement being compiled, innermost last: its FROM items by the name they expose.
    _froms: list[dict[str, object]]
    # Names of the WITH queries in scope, innermost last.
    _ctes: list[str]
    _alias_count: int
    # Aliases new_alias() gave out in this attempt, and names it must not give (see compile).
    _generated: set[str]
    _avoid: set[str]

    def __init__(
        self,
        casing: Casing | None = None,
        *,
        inline_literals: bool = False,
        qualify_columns: bool = True,
    ) -> None:
        """``inline_literals`` and ``qualify_columns=False`` produce DDL-safe SQL (defaults,
        CHECK constraints, index predicates), where bind parameters are not allowed."""
        self.casing = casing
        self.inline_literals = inline_literals
        self.qualify_columns = qualify_columns
        self._qualify_default = qualify_columns
        self._params = []
        self._placeholders = []
        self._raw = False
        self._locking = False
        self._dynamic = False
        self._opaque = False
        self._writes = False
        self._bound = {}
        self._context = None
        self._scopes = []
        self._froms = []
        self._ctes = []
        self._alias_count = 0
        self._generated = set()
        self._avoid = set()
        # column -> its output name, while a UNION's ORDER BY renders (C42): by id() for a
        # table column, by (id(cte), name) for a CTE or subquery column (F26).
        # None outside such an ORDER BY.
        self._output_names: dict[object, str] | None = None

    def compile(self, node: Node) -> CompiledQuery:
        start, self._avoid = self._alias_count, set()
        while True:
            self._params, self._placeholders, self._raw, self._locking = [], [], False, False
            self._dynamic = False
            self._opaque = False
            self._writes = False
            self._bound = {}
            self._context = None
            self._ctes = []
            self._generated = set()
            try:
                text = no_nul(self.visit(node))  # also raw sql() and collate() text (Q4-8)
            except _AliasClash as clash:
                # A user's FROM item has the name of a generated alias it would hide: give
                # out other names. Each retry avoids one more of the user's names (Q3).
                self._avoid.add(clash.name)
                self._alias_count = start
                continue
            break
        return CompiledQuery(
            text,
            tuple(self._params),
            tuple(self._placeholders),
            self._raw,
            self._locking,
            self._dynamic,
            self._opaque,
            self._writes,
        )

    def visit(self, node: Node) -> str:
        kind = type(node)
        try:
            visitor = _VISITORS[type(self), kind]
        except KeyError:
            visitor = _VISITORS[type(self), kind] = self._find_visitor(kind)
        return visitor(self, node)

    def _find_visitor(self, kind: type[Node]) -> _Visitor:
        # Walk the MRO so subclasses (e.g. jsonb -> Column) reuse their parent's visitor.
        for cls in kind.__mro__:
            method: object = getattr(type(self), f"visit_{cls.__name__}", None)
            if method is not None:
                return cast(_Visitor, method)
        raise QueryError(f"{type(self).__name__} cannot compile {kind.__name__}")

    # -- hooks ------------------------------------------------------------------------

    def param_marker(self, _index: int, /) -> str:
        return "?"

    def quote(self, ident: str) -> str:
        return '"' + no_nul(ident).replace('"', '""') + '"'

    def bind(self, value: object, placeholder: Placeholder | None = None) -> str:
        if self.inline_literals:
            if placeholder is not None:
                raise QueryError("placeholders cannot be used in DDL")
            return self.literal(value)
        self._params.append(value)
        self._placeholders.append(placeholder)
        return self.param_marker(len(self._params))

    def literal(self, value: object) -> str:
        """An SQL literal. Only for DDL; queries always use bind parameters."""
        match value:
            case None:
                return "NULL"
            case bool():
                return "true" if value else "false"
            case enum.Enum():
                # Quoted, so an IntEnum default on an enum column is its label '1' (B49); an
                # untyped quoted literal still coerces to a number column.
                return self.literal(str(cast(object, value.value)))
            case float() if not math.isfinite(value):  # inf is a column name (C44)
                return (
                    "'NaN'" if math.isnan(value) else ("'-Infinity'" if value < 0 else "'Infinity'")
                )
            case float() if value == 0.0 and math.copysign(1.0, value) < 0:
                return "'-0'"  # -0.0 is the numeric literal 0 (H11)
            case Decimal() if not value.is_finite():
                if value.is_snan():
                    raise QueryError("cannot write a signaling NaN as an SQL literal")
                return "'NaN'" if value.is_nan() else ("'-Infinity'" if value < 0 else "'Infinity'")
            case int() | float() | Decimal():
                return str(value)
            case datetime.timedelta():  # as PostgreSQL prints it, so defaults compare (C45)
                return self.literal(interval_text(value)) + "::interval"
            case bytes():
                return self.literal("\\x" + value.hex()) + "::bytea"
            case str():
                return "'" + no_nul(value).replace("'", "''") + "'"
            case datetime.date() | datetime.time() | uuid.UUID():
                return self.literal(str(value))
            case dict():
                return self.literal(json.dumps(value))
            case list() | tuple():  # an array, not JSON text (Q11); '{}' is typed by context
                items = cast(Sequence[object], value)
                return f"ARRAY[{', '.join(self.literal(v) for v in items)}]" if items else "'{}'"
            case _:
                raise QueryError(f"cannot write {type(value).__name__} as an SQL literal")

    def column_literal(self, column: ColumnBase, value: object) -> str:
        """``value`` (encoded) as a literal of ``column``'s type: a default, or a value
        compared with the column in DDL."""
        if column.sql_type in _JSON and value is not None:
            return self.literal(json.dumps(value))  # as the driver sends it, not an array (Q11)
        return self.literal(value)

    def new_alias(self) -> str:
        self._alias_count += 1
        while f"t{self._alias_count}" in self._avoid:
            self._alias_count += 1
        name = f"t{self._alias_count}"
        self._generated.add(name)
        return name

    def table_name(self, table: type[Table]) -> str:
        info = table.__table__
        name = self.quote(info.name)
        return f"{self.quote(info.schema)}.{name}" if info.schema else name

    def column_name(self, column: ColumnBase) -> str:
        return self.quote(column.db_name(self.casing))

    def operand(self, node: Node) -> str:
        """An expression used inside a larger one; boolean groups get parentheses, and so
        does raw SQL that is not one operand already (see ``_grouped``)."""
        while isinstance(node, Nullable):  # and_(nullable(or_(a, b)), c) lost them (F23)
            node = node.expr
        text = self.visit(node)
        if isinstance(node, Raw):
            return _grouped(text)
        if _is_query(node):  # a scalar subquery: = SELECT ... was a syntax error (R4)
            return f"({text})"
        # NOT binds more loosely than IS: NOT EXISTS (...) IS NULL negated the IS (F22).
        negated = isinstance(node, Exists) and node.negate
        return f"({text})" if negated or isinstance(node, BoolOp | Not) else text

    def operand_of(self, node: Node, other: Node | None = None, *, exact: bool = False) -> str:
        """``node`` next to ``other`` in an operator. PostgreSQL types the parameters of
        raw SQL from ``other``, so one ``sql("{}", x)`` used next to an integer and next
        to text gets a parameter for each. ``exact``: raw SQL keeps its text (an IN list
        item, which may be a list of values itself)."""
        while isinstance(node, Nullable):
            node = node.expr
        if isinstance(node, BinaryOp | Between | InList | Postfix) or issubclass(
            type(node), PostfixOp
        ):
            # Comparisons do not associate, and IN binds more tightly than = (B32).
            # PostgreSQL reads other operators left to right: 'a' || meta ->> 'k' was
            # ('a' || meta) ->> 'k' (F20).
            return f"({self.visit(node)})"
        if not isinstance(node, Raw) or other is None:
            return self.operand(node)
        if isinstance(other, Cast):
            text = self._typed_raw(node, other.type)
        else:
            column = column_of(other)
            text = self._typed_raw(node, None if column is None else column.sql_type)
        return text if exact else _grouped(text)

    def _typed_raw(self, node: Raw, sql_type: str | None) -> str:
        self._context = sql_type
        try:
            return self.visit(node)
        finally:
            self._context = None

    def value(self, column: ColumnBase, value: object) -> str:
        """A value written into a column (INSERT / UPDATE SET)."""
        if isinstance(value, Placeholder) and value.column is None:
            # Encoded by the column it fills, as in where(): an IntEnum or vector value
            # was sent raw (C33).
            value = replace(value, column=column)
        if isinstance(value, Node):
            text = self.visit(typed_case(value, column))  # a CASE of enum members (H06)
            return f"({text})" if _is_query(value) else text  # SET c = (SELECT ...) (R4)
        return self.bind(column.encode(value))

    # -- expressions ------------------------------------------------------------------

    def visit_Column(self, node: ColumnBase) -> str:
        if node.table is None:
            raise QueryError(f"column {node.attr!r} is not attached to a table")
        if not self.qualify_columns:
            if self._output_names is None:  # DDL
                return self.column_name(node)
            name = self._output_names.get(_output_key(node))
            if name is None:  # its bare name may be another output column (G31)
                raise QueryError(
                    f"{node.qualified_name} is not selected by the first query of the "
                    "UNION/INTERSECT/EXCEPT, so its ORDER BY cannot refer to it"
                )
            return self.quote(name)
        qualifier: str | None = None
        for scope in reversed(self._scopes):
            if node.table in scope:
                qualifier = scope[node.table]
                break
        info = node.table.__table__
        if qualifier is None and info.schema is not None:
            # With its schema: "items"."id" was ambiguous next to another schema's items.
            return f"{self.table_name(node.table)}.{self.column_name(node)}"
        name = info.name if qualifier is None else qualifier
        self._check_capture(name, node)
        return f"{self.quote(name)}.{self.column_name(node)}"

    def _check_capture(self, name: str, column: ColumnBase | CteColumn) -> None:
        """Refuse ``"name"."col"`` where the nearest FROM item exposing ``name`` is not the
        column's table: a subquery over ``"shop"."authors"`` exposes ``authors`` too, so an
        outer ``"authors"."name"`` bound to the inner table and matched every row (Q1).
        A CTE or subquery column needs a CTE or subquery of its name there."""
        for level in reversed(self._froms):
            owner = level.get(name)
            if owner is None:
                continue
            if isinstance(column, CteColumn):
                if not isinstance(owner, type):
                    return
                label, written = f"{name}.{column.name}", self.quote(column.name)
            else:
                table = column.table
                if owner is table or (isinstance(owner, type) and real_table(owner) is table):
                    return
                label, written = column.qualified_name, self.column_name(column)
            what = (
                self.table_name(real_table(owner))
                if isinstance(owner, type)
                else f"the CTE or subquery {self.quote(name)}"
            )
            raise QueryError(
                f"{label} is written {self.quote(name)}.{written}"
                f", but where it is used {self.quote(name)} means {what}. Give one of the two "
                "tables another name with alias()"
            )

    def _check_cte_name(self, table: type[Table]) -> None:
        """Refuse a default-schema table read under the name of a WITH query in scope:
        PostgreSQL reads ``FROM "authors"`` as the CTE, so a select returned the CTE's
        rows and a delete's ``NOT IN (SELECT ... FROM authors)`` removed rows (Q1)."""
        name = table.__table__.name
        if name in self._ctes and self.table_name(table) == self.quote(name):
            raise QueryError(
                f"the WITH query {self.quote(name)} has the name of the table "
                f"{table.__name__}, so where the table is read the database would read the "
                "CTE instead: rename the CTE (the name given to cte())"
            )

    def from_source(self, source: Source) -> str:
        """``source`` read in FROM, JOIN, USING (not a written table): see _check_cte_name."""
        if isinstance(source, type):
            self._check_cte_name(real_table(source))
        return self.source(source)

    @contextmanager
    def _from_items(self, sources: Iterable[Source]) -> Generator[None]:
        """Record the names a statement's FROM items expose while its clauses compile."""
        names: dict[str, object] = {
            s.__table__.name if isinstance(s, type) else (s.alias or s.name): s for s in sources
        }
        if self._generated and not self._generated.isdisjoint(names):
            raise _AliasClash(next(n for n in names if n in self._generated))
        self._froms.append(names)
        try:
            yield
        finally:
            self._froms.pop()

    def visit_Param(self, node: Param) -> str:
        # The same node twice (an expression both selected and grouped by) binds once, so
        # PostgreSQL sees identical expressions.
        key = (id(node), self._context)
        bound = self._bound.get(key)
        if bound is None:
            column = node.column
            if column is None:
                bound = self._bound[key] = (node, self.bind(node.value))
            elif self.inline_literals:
                # In the column's type: ARRAY['a'] was text[] next to varchar[] (Q4-1).
                value = column.encode(node.value)
                bound = self._bound[key] = (node, self.column_literal(column, value))
            else:
                value = _encode(column, node.value)
                wider = _wider_int(column, value)
                if wider is not None and column.item is not None:
                    # integer[] has no operators with bigint[]: a clear error (G27).
                    raise QueryError(
                        f"{_name(column)} holds {column.base_column().sql_type} values; a "
                        "value in the list is too big for it. cast() the column"
                    )
                marker = self.bind(value)
                if wider is not None:
                    marker = f"CAST({marker} AS {wider})"
                bound = self._bound[key] = (node, marker)
        return bound[1]

    def visit_Placeholder(self, node: Placeholder) -> str:
        return self.bind(None, node)

    def visit_BinaryOp(self, node: BinaryOp) -> str:
        left, op, right = node.left, node.op, node.right
        if issubclass(type(left), AnyAll) and not issubclass(type(right), AnyAll):
            # ANY/ALL only goes on the right: ANY ($1) = n was a syntax error (G34).
            if op not in _MIRRORED:
                raise QueryError(f"ANY/ALL must be on the right of {op}")
            left, op, right = right, _MIRRORED[op], left
        lhs = self._operand_for(left, right)
        rhs = self._operand_for(right, left)
        return f"{lhs} {op} {rhs}"

    def _operand_for(self, node: Node, other: Node) -> str:
        # `col = ANY([...])`: the array's element type comes from the value it is
        # compared against, so an enum list is a `role[]` parameter, not `text[]`.
        if issubclass(type(node), AnyAll):
            quantified = cast("AnyAll[object]", node)
            value, column = quantified.value, column_of(other)
            listed = quantified.values is not None or isinstance(value, Placeholder)
            if listed and column is not None and column.item is not None:
                # PostgreSQL has no array-of-arrays type for the parameter (Q4-3).
                raise QueryError(
                    f"{column.qualified_name} is an array: ANY/ALL (and in_() with a "
                    "placeholder) cannot compare it with a list of arrays; use in_() with "
                    "a list of values"
                )
            if quantified.values is not None:
                inner = self._quantified_array(quantified.values, other)
                return f"{quantified.quantifier} ({inner})"
            if isinstance(value, Placeholder) and value.column is None and column is not None:
                # A placeholder list is encoded like a literal one (Q5).
                array = replace(value, column=self._array_column(column))
                return f"{quantified.quantifier} ({self.visit(array)})"
        return self.operand_of(node, other)

    def visit_BoolOp(self, node: BoolOp) -> str:
        # Raw SQL is always parenthesized here, as before G32: sql("a OR b") ANDed with
        # another condition was read by PostgreSQL as "(x AND a) OR b" (B01).
        return f" {node.op} ".join(
            f"({close_comment(self.visit(item))})" if isinstance(item, Raw) else self.operand(item)
            for item in node.items
        )

    def visit_Not(self, node: Not) -> str:
        return f"NOT ({close_comment(self.visit(node.item))})"

    def visit_Postfix(self, node: Postfix) -> str:
        return f"{self.operand_of(node.item)} {node.op}"  # a IS DISTINCT FROM b IS NULL (F24)

    def visit_PostfixOp(self, node: PostfixOp[object]) -> str:
        item, right = self.operand_of(node.item), self.operand_of(node.right)
        return f"{item} {node.op} {right}"

    def visit_AnyAll(self, node: AnyAll[object]) -> str:
        if node.values is not None:
            return f"{node.quantifier} ({self._quantified_array(node.values, None)})"
        if node.value is None:
            raise QueryError("ANY/ALL without a value")
        return f"{node.quantifier} ({self.visit(node.value)})"

    def _quantified_array(self, values: tuple[object, ...], other: Node | None) -> str:
        """The array operand of ``ANY``/``ALL``. Next to a column it is a parameter
        typed (and encoded) like that column's array; otherwise the Python values
        decide the cast."""
        items = list(values)
        column = column_of(other) if other is not None else None
        check_array_operand(items, column)
        if column is None:
            return self.visit(Cast(Param(items), array_type_of(items)))
        array = self._array_column(column)
        if (wider := _wider_int(array, items)) is not None:  # as a scalar is (F28, G27)
            return self.visit(Cast(Param(_encode(array, items)), wider))
        return self.visit(Param(items, array))

    @staticmethod
    def _array_column(column: ColumnBase) -> ColumnBase:
        return column if column.item is not None else column.array_column()

    def visit_InList(self, node: InList) -> str:
        if isinstance(node.values, tuple):
            if not node.values:  # IN () is a syntax error; the meaning is "matches nothing"
                return "true" if node.negate else "false"
            inner = ", ".join(self.operand_of(v, node.item, exact=True) for v in node.values)
        else:
            inner = self.visit(node.values)
        op = "NOT IN" if node.negate else "IN"
        return f"{self.operand_of(node.item)} {op} ({inner})"

    def visit_Between(self, node: Between) -> str:
        item = self.operand_of(node.item, node.low)
        low, high = self.operand_of(node.low, node.item), self.operand_of(node.high, node.item)
        return f"{item} BETWEEN {low} AND {high}"

    def visit_Exists(self, node: Exists) -> str:
        return f"{'NOT ' if node.negate else ''}EXISTS ({self.visit(node.query)})"

    def visit_Func(self, node: Func) -> str:
        self._opaque |= node.opaque
        args = ", ".join(f"({self.visit(a)})" if _is_query(a) else self.visit(a) for a in node.args)
        text = f"{node.name}({'DISTINCT ' if node.distinct else ''}{args})"
        if isinstance(node, Aggregate):
            if node.within_group_:
                ordered = ", ".join(self.visit(item) for item in node.within_group_)
                text += f" WITHIN GROUP (ORDER BY {ordered})"
            if node.filter_ is not None:
                text += f" FILTER (WHERE {self.visit(node.filter_)})"
        return text

    def visit_Star(self, _node: Star) -> str:
        return "*"

    def visit_Rollup(self, node: Rollup) -> str:
        return f"ROLLUP ({', '.join(self.visit(item) for item in node.items)})"

    def visit_Cube(self, node: Cube) -> str:
        return f"CUBE ({', '.join(self.visit(item) for item in node.items)})"

    def visit_GroupingSets(self, node: GroupingSets) -> str:
        rendered = [f"({', '.join(self.visit(item) for item in group)})" for group in node.sets]
        return f"GROUPING SETS ({', '.join(rendered)})"

    def visit_OrderBy(self, node: OrderBy) -> str:
        text = f"{close_comment(self.visit(node.expr))} {'DESC' if node.descending else 'ASC'}"
        return f"{text} NULLS {node.nulls.upper()}" if node.nulls else text

    def visit_Raw(self, node: Raw) -> str:
        self._raw = True
        # The context types only the Raw's own parameters, not nodes nested in it.
        context = self._context
        parts: list[str] = []
        for part in node.parts:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, Param):
                self._context = context
                parts.append(self.visit(part))
            else:
                self._context = None
                # An expression keeps its meaning next to the raw text: NOT {} of a OR b
                # was NOT a OR b (H02). Raw text in a slot stays as written.
                parts.append(self.visit(part) if isinstance(part, Raw) else self.operand_of(part))
        self._context = None
        return "".join(parts)

    def visit_Nullable(self, node: Nullable) -> str:
        return self.visit(node.expr)

    def visit_Identifier(self, node: Identifier) -> str:
        return self.quote(node.name)

    def visit_Excluded(self, node: Excluded[object]) -> str:
        return f"excluded.{self.column_name(node.column)}"

    def visit_Operation(self, node: Operation) -> str:
        left, right = node.left, node.right
        return f"({self.operand_of(left, right)} {node.op} {self.operand_of(right, left)})"

    def visit_Cast(self, node: Cast) -> str:
        expr = node.expr
        if (
            self.inline_literals
            and node.type in _JSON
            and isinstance(expr, Param)
            and isinstance(expr.value, list | tuple | dict)
        ):  # JSON text, not CAST(ARRAY[1, 2] AS jsonb) (Q4-2)
            return f"CAST({self.literal(json.dumps(cast(object, expr.value)))} AS {node.type})"
        inner = self._typed_raw(expr, node.type) if isinstance(expr, Raw) else self.visit(expr)
        return f"CAST({inner} AS {node.type})"

    def visit_Fragment(self, node: Fragment) -> str:
        return "".join(p if isinstance(p, str) else self.visit(p) for p in node.parts)

    def visit_CaseBase(self, node: CaseBase) -> str:
        parts = ["CASE"]
        for condition, value in node.whens:
            parts.append(f"WHEN {self.visit(condition)} THEN {self.visit(value)}")
        if node.default is not None:
            parts.append(f"ELSE {self.visit(node.default)}")
        parts.append("END")
        return " ".join(parts)

    def visit_Over(self, node: Over) -> str:
        func, spec = self.visit(node.func), node.window
        if spec.base is not None and not (spec.partition_by or spec.order_by or spec.frame):
            return f"{func} OVER {self.quote(spec.base)}"
        return f"{func} OVER ({self.window(spec)})"

    def window(self, spec: Window) -> str:
        parts: list[str] = []
        if spec.base is not None:
            parts.append(self.quote(spec.base))
        if spec.partition_by:
            parts.append("PARTITION BY " + ", ".join(self.visit(e) for e in spec.partition_by))
        if spec.order_by:
            parts.append("ORDER BY " + ", ".join(self.visit(e) for e in spec.order_by))
        if spec.frame is not None:
            parts.append(self.frame(spec.frame))
        return " ".join(parts)

    def frame(self, frame: Frame) -> str:
        def bound(offset: int | None, unbounded: str) -> str:
            if offset is None:
                return f"UNBOUNDED {unbounded}"
            if offset == 0:
                return "CURRENT ROW"
            return f"{abs(offset)} {'PRECEDING' if offset < 0 else 'FOLLOWING'}"

        start, end = bound(frame.start, "PRECEDING"), bound(frame.end, "FOLLOWING")
        return f"{frame.kind} BETWEEN {start} AND {end}"

    # -- SELECT -----------------------------------------------------------------------

    def source(self, source: Source) -> str:
        if isinstance(source, type):
            if issubclass(source, TableAlias):
                return f"{self.table_name(source.__alias_of__)} AS {self.table_name(source)}"
            return self.table_name(source)
        if source.inline:
            return f"({self.visit(source.query)}) AS {self.quote(source.alias or source.name)}"
        if source.alias is not None:
            return f"{self.quote(source.name)} AS {self.quote(source.alias)}"
        return self.quote(source.name)

    def select_slot(self, slot: Slot) -> str:
        if isinstance(slot, type):
            return ", ".join(self.visit(c) for c in slot.__table__.columns.values())
        return self.visit(slot)

    def count_value(self, value: int | Placeholder) -> str:
        return self.visit(value) if isinstance(value, Placeholder) else self.bind(value)

    def visit_CteColumn(self, node: CteColumn) -> str:
        if not self.qualify_columns:
            if self._output_names is None:
                return self.quote(node.name)
            name = self._output_names.get(_output_key(node))
            if name is None:  # as for a table column (G31, H03)
                raise QueryError(
                    f"{node.cte.alias or node.cte.name}.{node.name} is not selected by the "
                    "first query of the UNION/INTERSECT/EXCEPT, so its ORDER BY cannot "
                    "refer to it"
                )
            return self.quote(name)
        name = node.cte.alias or node.cte.name
        self._check_capture(name, node)
        return f"{self.quote(name)}.{self.quote(node.name)}"

    def compound_arm(self, query: SelectBase | CompoundBase) -> str:
        return f"({self.visit(query)})"

    def visit_CompoundBase(self, node: CompoundBase) -> str:
        parts = [f"{self.compound_arm(node.left)} {node.op} {self.compound_arm(node.right)}"]
        if not all(_plain_column(e) for e in node.order_by_):
            # ORDER BY of a UNION... only takes output column names; ordering by an
            # expression of them needs the combined rows as a subquery.
            parts = ["SELECT * FROM (" + parts[0] + ') AS "_combined"']
        if node.order_by_:
            # The combined result has only its output columns: refer to them by name. A
            # column selected under a dict key is named by that key (C42).
            from mizzle.core.query.select import CompoundBase  # import cycle at module level

            first: SelectBase | CompoundBase = node
            while isinstance(first, CompoundBase):
                first = first.left
            named: list[tuple[str | None, ExprBase]]
            if isinstance(first.projection, dict):
                named = list(first.projection.items())
            else:  # a column is named by itself; columns of a whole table too (G31)
                named = [
                    (None, e)
                    for slot in first.slots()
                    for e in (
                        slot.__table__.columns.values() if isinstance(slot, type) else (slot,)
                    )
                ]
            outputs: dict[object, str] = {}
            for key, e in named:
                while isinstance(e, Nullable):  # nullable(column) is named by its key too (F26)
                    e = e.expr
                if isinstance(e, ColumnBase):
                    outputs.setdefault(
                        _output_key(e), e.db_name(self.casing) if key is None else key
                    )
                elif isinstance(e, CteColumn):
                    outputs.setdefault(_output_key(e), e.name if key is None else key)
            qualify, self.qualify_columns = self.qualify_columns, False
            saved, self._output_names = self._output_names, outputs
            try:
                parts.append("ORDER BY " + ", ".join(self.visit(e) for e in node.order_by_))
            finally:
                self.qualify_columns = qualify
                self._output_names = saved
        if node.limit_ is not None:
            parts.append(f"LIMIT {self.count_value(node.limit_)}")
        if node.offset_ is not None:
            parts.append(f"OFFSET {self.count_value(node.offset_)}")
        return " ".join(parts)

    def visit_SelectBase(self, node: SelectBase) -> str:
        if not self._scopes:
            return self._select_text(node)
        # A subquery inside a relational query: its own tables shadow the outer aliases.
        sources = (node.source, *(j.source for j in node.joins))
        self._scopes.append({s: None for s in sources if isinstance(s, type)})
        try:
            return self._select_text(node)
        finally:
            self._scopes.pop()

    def _select_text(self, node: SelectBase) -> str:
        # A nested SELECT (e.g. EXISTS in a UNION's ORDER BY) names its own tables again.
        qualify, self.qualify_columns = self.qualify_columns, self._qualify_default
        saved, self._output_names = self._output_names, None
        depth = len(self._ctes)
        try:
            with self._from_items((node.source, *(j.source for j in node.joins))):
                return self._select_body(node)
        finally:
            self.qualify_columns = qualify
            self._output_names = saved
            del self._ctes[depth:]  # its WITH queries are not in scope after it

    def _note_write(self) -> None:
        """Mark the statement as a write; a subclass visitor (MERGE) calls this."""
        self._writes = True

    def _with_ctes(self, ctes: Sequence[Cte]) -> str:
        """The ``WITH`` prefix for a select or a write that carries CTEs (a data-modifying
        CTE inside a write). Empty when there are none."""
        if not ctes:
            return ""
        recursive = any(c.recursive for c in ctes)
        if recursive:  # each one may read any of them
            self._ctes.extend(c.name for c in ctes)
        rendered: list[str] = []
        for c in ctes:
            depth = len(self._ctes)
            rendered.append(f"{self.quote(c.name)} AS ({self.visit(c.query)})")
            del self._ctes[depth:]  # the WITH of a data-modifying CTE
            if not recursive:  # in scope for the later ones and the statement
                self._ctes.append(c.name)
        keyword = "WITH RECURSIVE" if recursive else "WITH"
        return f"{keyword} {', '.join(rendered)} "

    def _select_body(self, node: SelectBase) -> str:
        if node.lock is not None:
            self._locking = True
        # Clauses are emitted strictly left to right so $n numbering follows the text.
        parts: list[str] = []
        if node.ctes:
            parts.append(self._with_ctes(node.ctes).rstrip())
        if node.distinct_ and node.distinct_on_:
            raise QueryError("distinct() and distinct_on() cannot be combined")
        if node.distinct_on_:
            columns = ", ".join(self.visit(e) for e in node.distinct_on_)
            parts.append(f"SELECT DISTINCT ON ({columns})")
        elif node.distinct_:
            parts.append("SELECT DISTINCT")
        else:
            parts.append("SELECT")
        if isinstance(node.projection, dict):
            items = [f"{self.visit(e)} AS {self.quote(k)}" for k, e in node.projection.items()]
        else:
            items = [self.select_slot(slot) for slot in node.slots()]
        parts.append(", ".join(items))
        from_ = f"FROM {self.from_source(node.source)}"
        if node.tablesample_ is not None:
            sample = node.tablesample_
            clause = f"TABLESAMPLE {sample.method} ({self.bind(sample.percent)})"
            if sample.seed is not None:
                clause += f" REPEATABLE ({self.bind(sample.seed)})"
            from_ += " " + clause
        parts.append(from_)
        for join in node.joins:
            on = "" if join.on is None else f" ON {self.visit(join.on)}"
            lateral = " LATERAL" if join.lateral else ""
            if join.on is None and join.kind != "CROSS":  # LATERAL without a condition
                on = " ON true"
            parts.append(f"{join.kind} JOIN{lateral} {self.from_source(join.source)}{on}")
        if node.where_ is not None:
            parts.append(f"WHERE {self.visit(node.where_)}")
        if node.group_by_:
            parts.append("GROUP BY " + ", ".join(self.visit(e) for e in node.group_by_))
        if node.having_ is not None:
            parts.append(f"HAVING {self.visit(node.having_)}")
        if node.windows_:
            windows = (f"{self.quote(n)} AS ({self.window(w)})" for n, w in node.windows_)
            parts.append("WINDOW " + ", ".join(windows))
        if node.order_by_:
            parts.append("ORDER BY " + ", ".join(self.visit(e) for e in node.order_by_))
        if node.limit_ is not None:
            parts.append(f"LIMIT {self.count_value(node.limit_)}")
        if node.offset_ is not None:
            parts.append(f"OFFSET {self.count_value(node.offset_)}")
        if node.lock is not None:
            lock = f"FOR {node.lock.strength}"
            if node.lock.of:
                lock += " OF " + ", ".join(self.quote(t.__table__.name) for t in node.lock.of)
            if node.lock.skip_locked:
                lock += " SKIP LOCKED"
            if node.lock.nowait:
                lock += " NOWAIT"
            parts.append(lock)
        return " ".join(parts)

    # -- INSERT / UPDATE / DELETE -----------------------------------------------------

    def returning_clause(self, node: Returning[object], /) -> str:
        projection = node.projection
        if projection is None:
            exprs = node.table.__table__.columns.values()
            return "RETURNING " + ", ".join(self.visit(expr) for expr in exprs)
        if isinstance(projection, dict):
            # A named projection: alias each expression, or a CTE over it cannot name
            # the output (``m.c("c", ...)`` -> column m.c does not exist).
            items = [f"{self.visit(e)} AS {self.quote(k)}" for k, e in projection.items()]
            return "RETURNING " + ", ".join(items)
        return "RETURNING " + ", ".join(self.visit(expr) for expr in projection)

    def on_conflict_clause(self, table: type[Table], conflict: OnConflict, /) -> str:
        if conflict.constraint is not None:
            target = f"ON CONSTRAINT {self.quote(conflict.constraint)} "
        elif conflict.target:
            target = "(" + ", ".join(self.column_name(c) for c in conflict.target) + ") "
        else:
            target = ""
        if conflict.action == "nothing":
            return f"ON CONFLICT {target}DO NOTHING"
        text = f"ON CONFLICT {target}DO UPDATE SET {self.set_list(table, conflict.set_)}"
        if conflict.where is not None:
            text += f" WHERE {self.visit(conflict.where)}"
        return text

    def set_list(self, table: type[Table], values: Mapping[str, object]) -> str:
        columns = table.__table__.columns
        items = [
            f"{self.column_name(columns[k])} = {self.value(columns[k], v)}"
            for k, v in values.items()
        ]
        for attr, column in columns.items():  # .on_update() / .on_update_now() hooks
            hook = column.on_update_value
            if hook is None or attr in values:
                continue
            if isinstance(hook, Node):
                value: object = hook
            else:
                value = hook()
                self._dynamic = True
            column.validate(value)
            items.append(f"{self.column_name(column)} = {self.value(column, value)}")
        return ", ".join(items)

    def visit_Insert(self, node: Insert[Table]) -> str:
        self._writes = True
        prefix = self._with_ctes(node.ctes)
        if node.source is not None:
            return prefix + self._insert_select_text(node, node.source)
        if not node.rows:
            raise QueryError(f"insert into {node.table.__name__} has no values()")
        if node.defaulted:
            # A default_fn runs per execution, so a prepared statement compiles again (B43).
            node = node.with_defaults()
            self._dynamic = True
        if node.identity is not None and node.overriding is None:
            raise QueryError(
                f"{node.identity.qualified_name} is GENERATED ALWAYS AS IDENTITY; the "
                "database assigns it. Use .overriding_system_value() to insert explicit values"
            )
        # Fast path for the most common write: one row of plain values, no ON CONFLICT.
        # Its SQL depends only on which columns are set, so the text is cached and only
        # the values are bound (in column order, as the full path below binds them).
        if (
            node.conflict is None
            and len(node.rows) == 1
            and not self.inline_literals
            and not node.ctes
        ):
            row = node.rows[0]
            if row and not any(isinstance(v, Node) for v in row.values()):
                columns = node.table.__table__.columns
                # Table order, as _insert_text lists the columns. Binding in the dict's own
                # order swapped values once with_defaults() appended a default_fn column (C1).
                attrs = tuple(a for a in columns if a in row)
                key = (
                    type(self),
                    self.casing,
                    node.table,
                    attrs,
                    len(self._params),
                    node.overriding,
                )
                text = _INSERT_SQL.get(key)
                if text is None:
                    text = _INSERT_SQL[key] = self._insert_text(node)
                    return text
                for attr in attrs:
                    value = row[attr]
                    encoder = columns[attr].encoder
                    self._params.append(
                        value if value is None or encoder is None else encoder(value)
                    )
                    self._placeholders.append(None)
                return text
        return prefix + self._insert_text(node)

    def upsert_source(self, query: str) -> str:
        """Adapt the SELECT preceding ON CONFLICT to the dialect's grammar."""
        return query

    def _insert_select_text(self, node: Insert[Table], source: SelectBase | CompoundBase) -> str:
        if node.identity is not None and node.overriding is None:
            raise QueryError(
                f"{node.identity.qualified_name} is GENERATED ALWAYS AS IDENTITY; the "
                "database assigns it. Use .overriding_system_value() to insert explicit values"
            )
        names = ", ".join(self.column_name(c) for c in node.source_columns)
        overriding = f" OVERRIDING {node.overriding} VALUE" if node.overriding else ""
        query = self.visit(source)
        if node.conflict is not None:
            query = self.upsert_source(query)
        text = f"INSERT INTO {self.source(node.table)} ({names}){overriding} {query}"
        if node.conflict is not None:
            with self._from_items((node.table,)):
                text += " " + self.on_conflict_clause(node.table, node.conflict)
        return text

    def _insert_text(self, node: Insert[Table]) -> str:
        columns = node.table.__table__.columns
        used = [attr for attr in columns if any(attr in row for row in node.rows)]
        head = f"INSERT INTO {self.source(node.table)}"
        if not used and len(node.rows) == 1:
            text = f"{head} DEFAULT VALUES"
        else:
            used = used or [next(iter(columns))]  # several all-default rows: VALUES (DEFAULT)
            names = ", ".join(self.column_name(columns[a]) for a in used)
            targets = [(a, columns[a]) for a in used]
            rows = ", ".join(
                "("
                + ", ".join([self._insert_value(c, row.get(a, MISSING)) for a, c in targets])
                + ")"
                for row in node.rows
            )
            overriding = f" OVERRIDING {node.overriding} VALUE" if node.overriding else ""
            text = f"{head} ({names}){overriding} VALUES {rows}"
        if node.conflict is not None:
            with self._from_items((node.table,)):
                text += " " + self.on_conflict_clause(node.table, node.conflict)
        return text

    def _insert_value(self, column: ColumnBase, value: object) -> str:
        # Inlined value()/bind(): bulk inserts run this for every value.
        if value is MISSING:
            return "DEFAULT"
        if isinstance(value, Node) or self.inline_literals:
            return self.value(column, value)
        if value is not None and column.encoder is not None:
            value = column.encoder(value)
        self._params.append(value)
        self._placeholders.append(None)
        return self.param_marker(len(self._params))

    def _require_filter(self, node: Update[Table] | Delete[Table], verb: str) -> None:
        if node.where_ is None and not node.all_rows_:
            raise QueryError(
                f"{verb} on {node.table.__name__} has no .where(); "
                "call .all_rows() to affect every row"
            )

    def visit_Update(self, node: Update[Table]) -> str:
        self._writes = True
        if not node.values_:
            raise QueryError(f"update({node.table.__name__}) needs .set(...)")
        self._require_filter(node, "update")
        prefix = self._with_ctes(node.ctes)
        with self._from_items((node.table, *node.from_sources)):
            text = f"UPDATE {self.source(node.table)} SET {self.set_list(node.table, node.values_)}"
            if node.from_sources:
                text += " FROM " + ", ".join(self.from_source(t) for t in node.from_sources)
            if node.where_ is not None:
                text += f" WHERE {self.visit(node.where_)}"
        return prefix + text

    def visit_Delete(self, node: Delete[Table]) -> str:
        self._writes = True
        self._require_filter(node, "delete")
        prefix = self._with_ctes(node.ctes)
        with self._from_items((node.table, *node.using_)):
            text = f"DELETE FROM {self.source(node.table)}"
            if node.using_:
                text += " USING " + ", ".join(self.from_source(t) for t in node.using_)
            if node.where_ is not None:
                text += f" WHERE {self.visit(node.where_)}"
        return prefix + text

    def visit_Returning(self, node: Returning[object]) -> str:
        return f"{self.visit(node.query)} {self.returning_clause(node)}"
