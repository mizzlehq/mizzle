"""SQLite SQL generation."""

from __future__ import annotations

import datetime
import json
import math
import re
import sqlite3
from collections.abc import Generator, Sequence
from contextlib import closing, contextmanager
from dataclasses import replace
from decimal import Decimal
from functools import cache
from typing import TYPE_CHECKING, TypeGuard, cast, final, override

from mizzle.core.compiler import CompiledQuery, Compiler, plain_column
from mizzle.core.errors import QueryError
from mizzle.core.query.base import (
    NUMBERS,
    STAMPS,
    common_kind,
    evolve,
    output_rows,
    output_types,
    unsure_date,
    value_kind,
)
from mizzle.core.query.returning import Returning
from mizzle.core.schema.column import MISSING, NOW, Column, ColumnBase
from mizzle.core.sql.alias import TableAlias, real_table
from mizzle.core.sql.functions import CaseBase, column_of, sql_type_of, type_args
from mizzle.core.sql.nodes import (
    AnyAll,
    Between,
    BinaryOp,
    Cast,
    CteColumn,
    Cube,
    ExprBase,
    Fragment,
    Func,
    GroupingSets,
    InList,
    Node,
    Nullable,
    Operation,
    OrderBy,
    Over,
    Param,
    Placeholder,
    PostfixOp,
    Raw,
    Rollup,
    Window,
)
from mizzle.dialects.sqlite.functions import in_utc
from mizzle.dialects.sqlite.types import custom

if TYPE_CHECKING:
    from mizzle.core.query.insert import Insert, OnConflict
    from mizzle.core.query.relational import LoadPlan, RelationalStatement
    from mizzle.core.query.select import CompoundBase, Cte, SelectBase, Slot, Source
    from mizzle.core.query.update import Delete
    from mizzle.core.schema.relations import Link
    from mizzle.core.schema.table import Table


def _check_json_keys(value: object) -> None:
    # SQLite compares object labels only up to the first NUL, so even a
    # lookup of "a" can read "a\0b" instead. NULs in values are harmless.
    if isinstance(value, dict):
        for key, child in cast(dict[object, object], value).items():
            if isinstance(key, str) and "\x00" in key:
                raise QueryError("SQLite JSON keys cannot contain NUL")
            _check_json_keys(child)
    elif isinstance(value, list | tuple):
        for item in cast(Sequence[object], value):
            _check_json_keys(item)


def encode_json(value: object) -> str:
    try:
        encoded = json.dumps(value, allow_nan=False)
        if r"\u0000" in encoded:
            _check_json_keys(value)
        return encoded
    except (ValueError, TypeError, RecursionError):
        raise QueryError("value cannot be stored as SQLite JSON") from None


def _list_scalar(value: object) -> str:
    # One item of a prepared list, parsed by __mizzle_list_scalar. JSON cannot hold a
    # blob, so it travels as ["blob", hex], which no other item can look like.
    if isinstance(value, bytes):
        return encode_json(["blob", value.hex()])
    if isinstance(value, list | tuple | dict):
        raise QueryError("SQLite cannot compare a column with a list or dict value")
    if isinstance(value, float) and math.isinf(value):
        return json.dumps(value)  # Infinity, which json.loads reads back
    return encode_json(value)


def _scalar(value: object) -> object:
    """A value with no column to encode it, as SQLite stores one of its type."""
    match value:
        case bool():
            return value
        case int():
            if not -(2**63) <= value < 2**63:
                raise QueryError("SQLite integers must fit in signed 64 bits")
            return value
        case Decimal():
            if value.is_nan():
                raise QueryError("SQLite cannot hold NaN")
            if value.is_finite() and value == value.to_integral_value():
                return _scalar(int(value))
            number = float(value)
            if value.is_finite() and number.is_integer():
                raise QueryError("SQLite cannot hold this Decimal exactly: it has too many digits")
            return number
        case float() if math.isnan(value):  # sqlite3 binds it as NULL
            raise QueryError("SQLite cannot hold NaN")
        case datetime.datetime():
            if value.utcoffset() is not None:
                value = in_utc(value)
            return value.replace(tzinfo=None).isoformat(" ")
        case datetime.date():
            return value.isoformat()
        case datetime.timedelta():
            return _scalar(value // datetime.timedelta(microseconds=1))
        case _:
            return value


def _beyond(value: object) -> TypeGuard[int | Decimal]:
    """Whether ``value`` is a number too big for SQLite's integers."""
    if isinstance(value, Decimal) and not value.is_nan():
        return value >= 2**63 or value < -(2**63)
    return isinstance(value, int) and not -(2**63) <= value < 2**63


def _operand_scalar(value: object) -> object:
    """``_scalar`` of a value only compared, where a REAL can stand for a bigger integer."""
    if _beyond(value):
        try:
            number = float(value)
        except OverflowError:
            return math.inf if value > 0 else -math.inf
        # Rounded to -2**63, it would equal an integer that SQLite can store.
        below = number == -(2.0**63) and value < -(2**63)
        return math.nextafter(number, -math.inf) if below else number
    return _scalar(value)


# Encode a placeholder that no column encodes.
_SCALAR = Column[object]("", None, encoder=_scalar)
_OPERAND = Column[object]("", None, encoder=_operand_scalar)
_JSON = Column[object]("json text", None, encoder=encode_json)
_TIMESTAMP = Column[object]("timestamp", (datetime.datetime,))
_COMPARISONS = ("=", "<>", "<", "<=", ">", ">=", "IS DISTINCT FROM", "IS NOT DISTINCT FROM")


def _literal(node: Node) -> Param | None:
    """The Python value that ``node`` binds without a column."""
    param = node.expr if isinstance(node, Cast) and node.column is None else node
    return param if isinstance(param, Param) and param.column is None else None


def _operand(node: Node) -> Node:
    """``node`` with a number that SQLite's integers cannot hold as a REAL."""
    if isinstance(node, Placeholder) and node.column is None:
        return replace(node, column=_OPERAND)
    param = node if isinstance(node, Param) and value_kind(node) == "int" else _literal(node)
    if param is not None and _beyond(param.value):
        return Param(_operand_scalar(param.value))
    return node


def _json_key(node: Node) -> Node:
    """``node`` as a key that compares as PostgreSQL's jsonb does."""
    # ponytail: calls Python for each row, and no index serves it. get_field_text() with a
    # text index is the way around.
    if (param := _literal(node)) is not None:
        node = Param(param.value, _JSON)
    elif isinstance(node, Placeholder) and node.column is None:
        node = replace(node, column=_JSON)
    elif (kind := value_kind(node)) not in ("json", "int", "float", "numeric", None):
        raise QueryError(f"SQLite cannot compare JSON with a {kind} expression, cast one of them")
    return Func("__mizzle_json_key", (node,))


def _sort_key(node: Node) -> Node:
    if isinstance(node, OrderBy):
        return replace(node, expr=_sort_key(node.expr))
    return _json_key(node) if value_kind(node) == "json" else node


def _kinds(node: Node) -> set[str | None]:
    return {"date", "timestamp"} if unsure_date(node) else {value_kind(node)}


def _compared_kind(nodes: Sequence[Node]) -> str | None:
    """The common kind to compare ``nodes`` as: a value that can have a time has one."""
    kind = common_kind(nodes)
    return "timestamp" if kind == "date" and any(map(unsure_date, nodes)) else kind


def _as_kind(node: Node, kind: str | None) -> Node:
    """A date where the common type is a timestamp: the start of its day. Both are text."""
    if kind in ("timestamp", "timestamptz") and value_kind(node) == "date":
        return Cast(node, "timestamp", _TIMESTAMP)
    return node


def _aligned(nodes: Sequence[Node]) -> tuple[Node, ...]:
    """``nodes`` as values of their common type."""
    kind = common_kind(nodes)
    return tuple(_as_kind(node, kind) for node in nodes)


def _is_real(node: Node) -> bool:
    """Whether SQLite surely stores ``node`` as a REAL, so that / keeps the fraction."""
    match node:
        case Nullable():
            return _is_real(node.expr)
        case ColumnBase():
            return value_kind(node) == "float"
        case Param(value=Decimal() as value, column=None):
            return value.is_finite() and value != value.to_integral_value()
        case Param(value=value, column=column):
            stored = value if column is None else column.encode(value)
            return isinstance(stored, float) and value_kind(node) == "float"
        case Cast():  # to numeric, SQLite makes 2.0 an integer
            fraction = isinstance(node.expr, Param) and isinstance(node.expr.value, Decimal)
            return value_kind(node) == "float" or (fraction and _is_real(node.expr))
        case Operation(op="/"):
            return value_kind(node) in ("float", "numeric")
        case Operation(op="+" | "-" | "*"):
            return _is_real(node.left) or _is_real(node.right)
        case Func(name="avg" | "sqrt" | "exp" | "ln" | "log" | "power", opaque=False):
            return True
        case Func(name="abs" | "sum" | "ceil" | "floor", opaque=False) | Func(keeps_type=True):
            return all(map(_is_real, type_args(node)))
        case CaseBase():
            values = [*(value for _, value in node.whens), node.default]
            return all(value is None or _is_real(value) for value in values)
        case _:
            return False


def _comparable(*nodes: Node) -> tuple[Node, ...]:
    """The operands of one comparison, changed only where SQLite would compare them otherwise
    than PostgreSQL: a plain comparison keeps its SQL, so an index can serve it."""
    kinds = [value_kind(node) for node in nodes]
    if "json" in kinds:
        return tuple(_json_key(node) for node in nodes)
    kind = _compared_kind(nodes)
    return tuple(_operand(_as_kind(node, kind)) for node in nodes)


def like_glob(pattern: str) -> str:
    """Translate a LIKE pattern with PostgreSQL's backslash escape into a GLOB pattern,
    which SQLite matches case-sensitively, as PostgreSQL does."""
    out: list[str] = []
    chars = iter(pattern)
    for char in chars:
        if char == "\\":
            escaped = next(chars, None)
            if escaped is None:
                raise QueryError("LIKE pattern must not end with escape character")
            char = escaped
        elif char in "%_":
            out.append("*" if char == "%" else "?")
            continue
        out.append(f"[{char}]" if char in "*?[" else char)
    return "".join(out)


def _json_lookup(node: Node) -> bool:
    while isinstance(node, Nullable):
        node = node.expr
    return isinstance(node, PostfixOp) and cast("PostfixOp[object]", node).op in ("->", "#>")


def _json_text(node: Node) -> bool:
    # A literal other than a number: its minified JSON text compares as PostgreSQL's jsonb.
    if not isinstance(node, Param):
        return False
    return isinstance(node.value, bool) or not isinstance(node.value, int | float)


def _json_number(json_text: str) -> str:
    # A JSON number as its value (1.0 equals 1), any other JSON value as its text.
    return (
        f"CASE WHEN json_type({json_text}) IN ('integer', 'real') "
        f"THEN json_extract({json_text}, '$') ELSE {json_text} END"
    )


def _json_order(json_text: str) -> str:
    # PostgreSQL orders jsonb by type first: null, string, number, boolean, array, object.
    rank = (
        f"CASE json_type({json_text}) WHEN 'null' THEN 0 WHEN 'text' THEN 1 "
        "WHEN 'integer' THEN 2 WHEN 'real' THEN 2 WHEN 'true' THEN 3 WHEN 'false' THEN 3 "
        "WHEN 'array' THEN 4 WHEN 'object' THEN 5 END"
    )
    return f"({rank}, {_json_number(json_text)})"


def _schema_json(left: Node, op: str, right: Node) -> None:
    """Refuse what a schema expression, which cannot call __mizzle_json_key, gets wrong."""
    if isinstance(left, Raw) or isinstance(right, Raw):
        return
    equality = op in ("=", "<>")
    if isinstance(left, ColumnBase) and equality:
        return  # the stored text of a whole document
    if _json_lookup(left) and isinstance(right, Param):
        if _json_text(right):
            if equality:
                return
        elif op in _COMPARISONS[:6] and not _beyond(right.value):
            return
    raise QueryError(
        "a SQLite schema expression can compare JSON only by equality, or a field with a number"
    )


def _cast(sql: str, target: str, source: str) -> str:
    if target == "bool" and source == "int":
        return f"({sql} <> 0)"
    if target == "date" and source in STAMPS:
        return f"date({sql})"
    return f"__mizzle_cast({sql}, '{target}', '{source}')"


def _assigned(column: ColumnBase, sql: str, kinds: set[str | None]) -> str:
    """``sql``, an expression of ``kinds`` (several for a UNION), as ``column`` stores it.
    SQLite would store any other type unconverted, and the row could not be read."""
    target, known = value_kind(column), kinds - {None}
    others = known - {target}
    if (
        target is None
        or not others
        or (target == "float" and others <= set(NUMBERS))
        or (target == "text" and not others & {"bool", "interval"})
        or {target, *known} <= {"timestamp", "timestamptz"}
    ):
        return sql
    if target in STAMPS:
        allowed = others <= {*STAMPS, "text"}
    else:
        allowed = target != "json" and others <= {*NUMBERS, "bool", "text", "json"}
    if len(kinds) > 1 and not (known <= set(NUMBERS) or known <= set(STAMPS)):
        allowed = False  # one conversion cannot fit every query of the UNION
    if not allowed:
        raise QueryError(
            f"cannot write {' or '.join(sorted(k or '' for k in known))} values to "
            f"{column.qualified_name}, which is {column.sql_type}: cast the expression"
        )
    return _cast(sql, target, min(k or "" for k in others))


# PostgreSQL operators that SQLite cannot run, by the function that builds them.
_UNSUPPORTED = {
    "@>": "contains",
    "<@": "contained_by",
    "&&": "overlaps",
    "?": "has_key",
    "?|": "has_any_key",
    "?&": "has_all_keys",
    "~": "regex",
    "~*": "regex",
    "!~": "not_regex",
    "!~*": "not_regex",
    "SIMILAR TO": "similar_to",
    "NOT SIMILAR TO": "not_similar_to",
}


@cache
def _max_params() -> int:
    """The most parameters one statement can have in this build of the SQLite library."""
    with closing(sqlite3.connect(":memory:")) as db:
        return db.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)


@final
class SQLiteCompiler(Compiler):
    nests_unions: bool = False
    # The kinds of the output columns: of the UNION being compiled, and for the next one,
    # when it is part of another query that sets them.
    _kinds: Sequence[str | None] = ()
    _outer_kinds: Sequence[str | None] | None = None
    _windowed: Func | None = None  # the function whose OVER clause is being compiled

    @override
    def compile(self, node: Node) -> CompiledQuery:
        compiled = super().compile(node)
        if len(compiled.params) > _max_params():
            raise QueryError(
                f"query has {len(compiled.params)} parameters; SQLite allows at most "
                f"{_max_params()}. Split it into smaller batches."
            )
        return compiled

    @override
    def join_conditions(self, op: str, texts: list[str]) -> str:
        # SQLite nests a OR b OR c one level per item, and allows 1000 levels.
        while len(texts) > 100:
            groups = (texts[i : i + 100] for i in range(0, len(texts), 100))
            texts = [f"({super(SQLiteCompiler, self).join_conditions(op, g)})" for g in groups]
        return super().join_conditions(op, texts)

    @override
    def param_marker(self, index: int, /) -> str:
        # Repeated expressions can refer to the same slot more than once.
        return f"?{index}"

    @override
    def literal(self, value: object) -> str:
        if isinstance(value, int) and not -(2**63) <= value < 2**63:
            raise QueryError("SQLite integer literals must fit in signed 64 bits")
        if self.inline_literals and isinstance(value, bool):
            return str(int(value))  # TRUE/FALSE may refer to a column in a CHECK.
        if isinstance(value, bytes):
            return f"X'{value.hex()}'"
        return super().literal(value)

    @override
    def bind(self, value: object, placeholder: Placeholder | None = None) -> str:
        return super().bind(value if self.inline_literals else _scalar(value), placeholder)

    @override
    def visit_Placeholder(self, node: Placeholder) -> str:
        return super().visit_Placeholder(
            node if node.column is not None else replace(node, column=_SCALAR)
        )

    @override
    def table_name(self, table: type[Table]) -> str:
        name = super().table_name(table)
        if table.__table__.schema or issubclass(table, TableAlias):
            return name
        # An unqualified name would resolve to a temporary table first.
        return f"main.{name}"

    @override
    def select_slot(self, slot: Slot) -> str:
        # SQLite otherwise names computed columns after the whole SQL expression.
        # Match the output names used by Cte.source_column().
        text = super().select_slot(slot)
        source: Node | type[Table] = slot
        while isinstance(source, Nullable | Cast):
            source = source.expr
        if isinstance(source, Over):
            source = source.func
        if isinstance(source, Func):
            return f"{text} AS {self.quote(source.name)}"
        if source is not slot:
            if isinstance(source, ColumnBase):
                return f"{text} AS {self.column_name(source)}"
            if isinstance(source, CteColumn):
                return f"{text} AS {self.quote(source.name)}"
        return text

    def _json_key(self, key: str) -> str:
        # Bind a complete quoted path: -> treats '$...' and '[...]' as
        # path syntax. Older SQLite versions need a Unicode escape for ".
        if "\x00" in key:
            raise QueryError("SQLite JSON keys cannot contain NUL")
        quoted = encode_json(key).replace(r"\\", r"\u005c").replace(r"\"", r"\u0022")
        return self.bind("$." + quoted)

    def _json_index(self, index: int) -> str:
        # SQLite wraps large path indexes modulo 2**32. Such an index cannot
        # exist in an SQLite document, so it must return SQL NULL.
        if not -(2**31) <= index < 2**31:
            return "NULL"
        return self.bind(f"$[#{index}]" if index < 0 else f"$[{index}]")

    def _json_path(self, source: str, path: Sequence[object]) -> str:
        for key in path:
            if not isinstance(key, str):
                raise QueryError("SQLite JSON paths require string keys")
            field = self._json_key(key)
            if re.fullmatch(r"[+-]?[0-9]+", key):
                # A numeric path segment may refer to either an object key or
                # an array element. Name the previous value to avoid duplicating
                # the whole expression at every level of a nested path.
                digits = key.lstrip("+-0")
                index = (
                    int(("-" if key.startswith("-") else "") + (digits or "0"))
                    if len(digits) <= 10
                    else 2**31
                )
                offset = self._json_index(index)
                if self.inline_literals:
                    # Schema expressions cannot use subqueries. Exactly one of
                    # the two paths can match, even for a JSON null.
                    if len(source) > 1_000_000:
                        raise QueryError("SQLite JSON path is too large for a schema expression")
                    source = f"coalesce({source} -> {field}, {source} -> {offset})"
                    continue
                source = (
                    f"(SELECT v -> CASE json_type(v) WHEN 'array' THEN {offset} "
                    f"ELSE {field} END FROM (SELECT {source} AS v))"
                )
            else:
                source = f"({source} -> {field})"
        return source

    @override
    def visit_PostfixOp(self, node: PostfixOp[object]) -> str:
        if node.op not in ("->", "->>", "#>", "#>>"):
            return super().visit_PostfixOp(node)
        if not isinstance(node.right, Cast) or not isinstance(node.right.expr, Param):
            raise QueryError("SQLite JSON lookups require a literal key or path")
        key = node.right.expr.value
        source = self.operand_of(node.item)
        if node.op.startswith("#"):
            raw = self._json_path(source, cast(Sequence[object], key))
        elif isinstance(key, str):
            raw = f"{source} -> {self._json_key(key)}"
        elif isinstance(key, int) and not isinstance(key, bool):
            raw = f"{source} -> {self._json_index(key)}"
        else:
            raise QueryError("SQLite JSON keys must be strings or integer indexes")
        if not node.op.endswith(">>"):
            return raw
        # Keep JSON's spelling for non-strings, and unquote only strings.
        return (
            f"""CASE WHEN substr({raw}, 1, 1) = '"' """
            f"THEN json_extract({raw}, '$') ELSE nullif({raw}, 'null') END"
        )

    @override
    def visit_Cast(self, node: Cast) -> str:
        if node.column is None and node.type == "jsonb" and (param := _literal(node)) is not None:
            return self.visit(Param(param.value, _JSON))
        source, target = value_kind(node.expr), value_kind(node)
        if node.column is not None and target in STAMPS and unsure_date(node.expr):
            if self.inline_literals:
                raise QueryError("a SQLite schema expression cannot mix dates with raw SQL")
            return _cast(self.operand(node.expr), target, "" if target != "date" else "date")
        if node.column is not None and source != target:
            # A cast the user wrote. SQLite's CAST reads any value as some number.
            inner = self.operand(node.expr)
            if source == "date" and target in STAMPS:
                return f"({inner} || ' 00:00:00')"
            if (target == "bool" and source == "int") or (target == "date" and source in STAMPS):
                return _cast(inner, target, source)
            if (
                target in ("bool", *STAMPS)
                or (target == "int" and source != "bool")
                or (target == "float" and source not in ("int", "numeric"))
                or (target == "text" and source == "bool")
            ):
                if not self.inline_literals:
                    return _cast(inner, target or "", source or "")
                if target in ("bool", *STAMPS):
                    raise QueryError(f"a SQLite schema expression cannot cast this to {node.type}")
        # Bare DATE and TIMESTAMP have numeric affinity: SQLite takes just the year.
        if node.type in ("date", "timestamp", "timestamptz", "json text"):
            node = replace(node, type="TEXT")
        elif node.type == "bytea":
            node = replace(node, type="BLOB")
        return super().visit_Cast(node)

    @override
    def visit_Raw(self, node: Raw) -> str:
        if node is NOW:  # on_update_now(), not SQL supplied by the caller
            return "CURRENT_TIMESTAMP"
        return super().visit_Raw(node)

    @override
    def visit_Func(self, node: Func) -> str:
        if node.opaque:
            return super().visit_Func(node)
        if node.name == "now":
            return "CURRENT_TIMESTAMP"
        if node.name == "mod":
            # mod() converts to REAL: integers above 2**53 lose precision. The %
            # operator keeps integers, but truncates REAL operands.
            value, divisor = (self.operand_of(a) for a in node.args)
            if all(value_kind(a) == "int" for a in node.args):
                return f"({value} % {divisor})"
            return (
                f"CASE WHEN typeof({value}) = 'integer' AND typeof({divisor}) = 'integer' "
                f"THEN {value} % {divisor} ELSE mod({value}, {divisor}) END"
            )
        if node.name == "round" and node.args and not self.inline_literals:
            value, *places = map(self.operand, node.args)
            kind = value_kind(node.args[0]) or ""
            return f"__mizzle_round({value}, {places[0] if places else 'NULL'}, '{kind}')"
        if node.name == "round" and any(self.visit(a).startswith("-") for a in node.args[1:]):
            raise QueryError("a SQLite schema expression cannot round to negative digits")
        if node.name == "substr":
            node = self._from_first(node)
        if node.name == "random" and not node.args:
            # SQLite returns a 64-bit integer. Keep 53 bits for a float in [0, 1).
            return "((random() & 9007199254740991) / 9007199254740992.0)"
        if node.name == "starts_with":
            text, prefix = (self.operand_of(a) for a in node.args)
            return f"(substr({text}, 1, length({prefix})) = {prefix})"
        if node.name == "concat":
            # Also works before SQLite 3.44, including NULL arguments.
            # A boolean is written as PostgreSQL does.
            texts = [
                f"CASE {self.scalar(a)} WHEN 1 THEN 't' WHEN 0 THEN 'f' END"
                if value_kind(a) == "bool"
                else f"CAST({self.scalar(a)} AS TEXT)"
                for a in node.args
            ]
            parts = [f"coalesce({text}, '')" for text in texts]
            return "(" + " || ".join(parts) + ")"
        json_args = value_kind(next(iter(node.args), node)) == "json"
        if node.name == "nullif" and not (json_args and self.inline_literals):
            compared = _comparable(*node.args)
            if any(a is not b for a, b in zip(compared, node.args, strict=True)):
                key, other = map(self.scalar, compared)
                value = self.scalar(node.args[0])
                return f"CASE WHEN {key} = {other} THEN NULL ELSE {value} END"
        elif node.keeps_type and len(node.args) > 1:
            node = replace(node, args=_aligned(node.args))
        if json_args:
            if node.name in ("nullif", "greatest", "least") and self.inline_literals:
                raise QueryError(f"a SQLite schema expression cannot call {node.name}() on JSON")
            if node.name in ("greatest", "least"):
                rows = " UNION ALL ".join(
                    f"SELECT {self.visit(a)} AS v, {self.visit(_json_key(a))} AS k"
                    for a in node.args
                )
                order = "DESC" if node.name == "greatest" else "ASC"
                return f"(SELECT v FROM ({rows}) WHERE k IS NOT NULL ORDER BY k {order} LIMIT 1)"
            if node.name == "count" and node.distinct:
                node = replace(node, args=tuple(map(_json_key, node.args)))
        if node.name in ("greatest", "least"):
            # Scalar min/max propagate NULL. Their aggregate forms skip it.
            fn = "max" if node.name == "greatest" else "min"
            if len(node.args) == 1:
                return self.scalar(node.args[0])
            if self.inline_literals:
                # CHECK and generated expressions prohibit subqueries. Replace
                # missing arguments with another input, preserving all-NULL.
                args = [self.scalar(a) for a in node.args]
                fallback = f"coalesce({', '.join(args)})"
                filled = ", ".join(f"ifnull({arg}, {fallback})" for arg in args)
                return f"{fn}({filled})"
            rows = " UNION ALL ".join(f"SELECT {self.scalar(a)} AS v" for a in node.args)
            return f"(SELECT {fn}(v) FROM ({rows}))"
        names = {
            "btrim": "trim",
            "string_agg": "group_concat",
            "bool_and": "min",
            "every": "min",
            "bool_or": "max",
        }
        if node.name in names:
            node = replace(node, name=names[node.name])
        if node.name == "avg" and value_kind(node) == "interval" and node is not self._windowed:
            return f"__mizzle_cast({super().visit_Func(node)}, 'int', 'float')"
        return super().visit_Func(node)

    @override
    def visit_Over(self, node: Over) -> str:
        if node.func.name != "avg" or value_kind(node.func) != "interval":
            return super().visit_Over(node)
        saved, self._windowed = self._windowed, node.func  # rounded after OVER, not before
        try:
            return f"__mizzle_cast({super().visit_Over(node)}, 'int', 'float')"
        finally:
            self._windowed = saved

    @override
    def visit_CaseBase(self, node: CaseBase) -> str:
        values = [value for _, value in node.whens]
        if node.default is not None:
            values.append(node.default)
        aligned = _aligned(values)
        whens = tuple((c, v) for (c, _), v in zip(node.whens, aligned, strict=False))
        default = None if node.default is None else aligned[-1]
        return super().visit_CaseBase(replace(node, whens=whens, default=default))

    def _from_first(self, node: Func) -> Func:
        """``substr()`` that counts from before the first character, as PostgreSQL does."""
        start, *length = [int(self.visit(a)) for a in node.args[1:]]
        if length and length[0] < 0:
            raise QueryError("substring() length must not be negative")
        if start >= 1:
            return node
        numbers = [1, *(max(0, start + n - 1) for n in length)]
        return replace(node, args=(node.args[0], *(Fragment((str(n),)) for n in numbers)))

    @override
    def visit_Operation(self, node: Operation) -> str:
        left, right = value_kind(node.left), value_kind(node.right)
        dates = [kind in STAMPS for kind in (left, right)]
        if (
            node.op == "/"
            and value_kind(node) in ("float", "numeric")
            and not (_is_real(node.left) or _is_real(node.right))
        ):  # one of them can be stored as an integer, and 3 / 2 is 1
            node = replace(node, left=Cast(node.left, "real"))
        if node.op == "||" or not (any(dates) or "interval" in (left, right)):
            return super().visit_Operation(node)
        # Dates are text and an interval is a number of microseconds.
        if left == right == "interval" and node.op in ("+", "-"):
            return super().visit_Operation(node)
        if not self.inline_literals:
            lhs = self.operand_of(node.left, node.right)
            rhs = self.operand_of(node.right, node.left)
            if all(dates) and node.op == "-" and (value_kind(node) or left != right):
                diff = f"__mizzle_date_diff({lhs}, {rhs})"
                return f"({diff} / 86400000000)" if left == right == "date" else diff
            if dates[0] and right == "interval" and node.op in ("+", "-"):
                return f"__mizzle_date_add({lhs}, {'-' if node.op == '-' else ''}{rhs})"
            if left == "interval" and dates[1] and node.op == "+":
                return f"__mizzle_date_add({rhs}, {lhs})"
        left = None if unsure_date(node.left) else left
        right = None if unsure_date(node.right) else right
        raise QueryError(
            f"SQLite cannot compute {left or 'an unknown type'} {node.op} "
            f"{right or 'an unknown type'} here: use a date or timestamp with a timedelta, or "
            "subtract two dates or timestamps"
        )

    @override
    def value(self, column: ColumnBase, value: object) -> str:
        # SQLite affinity alone permits text in numeric and boolean columns.
        if isinstance(value, Placeholder):
            value = replace(value, column=column, validate_write=True)
            return super().value(column, value)
        text = super().value(column, value)
        return _assigned(column, text, _kinds(value)) if isinstance(value, Node) else text

    @override
    def _insert_select_text(self, node: Insert[Table], source: SelectBase | CompoundBase) -> str:
        columns = node.source_columns
        parts = output_rows(source)
        kinds = [{k for row in parts for k in _kinds(row[i])} for i in range(len(columns))]
        names = [f"c{i}" for i in range(len(columns))]
        values = [_assigned(c, n, k) for c, n, k in zip(columns, names, kinds, strict=True)]
        if values != names:
            rows = Fragment(
                (
                    f'WITH "__mizzle_rows"({", ".join(names)}) AS (',
                    source,
                    f') SELECT {", ".join(values)} FROM "__mizzle_rows"',
                )
            )
            source = cast("SelectBase", cast(object, rows))  # only visited
        return super()._insert_select_text(node, source)

    @override
    def visit_InList(self, node: InList) -> str:
        if isinstance(node.values, tuple) and not node.values:
            # SQLite resolves TRUE and FALSE as column names when present.
            return "1" if node.negate else "0"
        values = node.values
        if not self.inline_literals:
            if isinstance(values, tuple):
                item, *listed = _comparable(node.item, *values)
                return super().visit_InList(replace(node, item=item, values=tuple(listed)))
            if "json" in (value_kind(node.item), value_kind(values)):
                op = "NOT IN" if node.negate else "IN"
                source = f'WITH "__mizzle_list"(v) AS ({self.visit(values)})'
                return (
                    f"{self.visit(_json_key(node.item))} {op} "
                    f'({source} SELECT __mizzle_json_key(v) FROM "__mizzle_list")'
                )
            kind = _compared_kind((node.item, values))
            item, aligned = _as_kind(node.item, kind), _as_kind(values, kind)
            if item is not node.item or aligned is not values:
                left = self.operand_of(item)
                if output_rows(values):
                    inner = self._typed_query(cast("SelectBase | CompoundBase", values), [kind])
                else:  # one value
                    inner = self.visit(aligned)
                return f"{left} {'NOT IN' if node.negate else 'IN'} ({inner})"
        else:
            for other in values if isinstance(values, tuple) else (values,):
                if "json" in (value_kind(node.item), value_kind(other)):
                    _schema_json(node.item, "=", other)
        if _json_lookup(node.item) and isinstance(node.values, tuple):
            # -> returns minified JSON, so minify the encoded values too.
            values = tuple(Func("json", (v,)) for v in node.values)
            if not all(_json_text(v) for v in node.values):
                number = _json_number(self.operand_of(node.item))
                inner = ", ".join(_json_number(self.visit(v)) for v in values)
                return f"{number} {'NOT IN' if node.negate else 'IN'} ({inner})"
            node = replace(node, values=values)
        return super().visit_InList(node)

    def _in_placeholder(self, node: BinaryOp, value: Placeholder) -> str:
        kind = value_kind(node.left)
        column = column_of(node.left) or (_JSON if kind == "json" else _OPERAND)
        if column.accepts == (bytes,):
            raise QueryError("SQLite list placeholders need a non-blob column")
        array = column.array_column()
        # Older json_each versions round some binary64 values. Carry each
        # scalar as JSON text for Python to parse, preserving mixed types
        # in custom columns as well as the exact value of REALs.
        exact = kind == "float" or column is _OPERAND or isinstance(column, custom)
        # Before 3.45 it also ends a text at a NUL character.
        exact = exact or (kind == "text" and sqlite3.sqlite_version_info < (3, 45))

        def encode(items: object) -> str:
            if not isinstance(items, list | tuple):
                raise QueryError("expected a list or tuple for in_()")
            entries = cast(Sequence[object], items)
            for entry in entries:
                column.validate(entry)
                if column is _OPERAND and kind in STAMPS and sql_type_of(entry) != kind:
                    raise QueryError(f"in_() on a {kind} expression needs {kind} values")
            if kind == "json":
                return encode_json([encode_json(v) for v in entries])
            if exact:
                return encode_json(
                    [_list_scalar(_operand_scalar(column.encode(v))) for v in entries]
                )
            return encode_json([column.encode(v) for v in entries])

        array.encoder = encode
        op = "IN" if node.op == "=" else "NOT IN"
        arg = self.visit(replace(value, column=array))
        item, left = "value", self.operand_of(node.left)
        if kind == "json":
            item, left = "__mizzle_json_key(value)", self.visit(_json_key(node.left))
        elif exact:
            item = "__mizzle_list_scalar(value)"
        if unsure_date(node.left):
            item, left = _cast(item, "timestamp", ""), _cast(left, "timestamp", "")
        return f"{left} {op} (SELECT {item} FROM json_each({arg}))"

    @override
    def visit_Between(self, node: Between) -> str:
        if not self.inline_literals:
            item, low, high = _comparable(node.item, node.low, node.high)
            return super().visit_Between(replace(node, item=item, low=low, high=high))
        if "json" in map(value_kind, (node.item, node.low, node.high)):
            above = self.visit(BinaryOp(node.item, ">=", node.low))
            return f"({above} AND {self.visit(BinaryOp(node.item, '<=', node.high))})"
        return super().visit_Between(node)

    @override
    def visit_BinaryOp(self, node: BinaryOp) -> str:
        if isinstance(node.right, AnyAll):
            value = cast("AnyAll[object]", node.right).value
            if isinstance(value, Placeholder) and value.in_list:
                # Bind a list as a single JSON parameter. json_each also handles [].
                return self._in_placeholder(node, value)
            raise QueryError("SQLite does not support ANY or ALL comparisons")
        if isinstance(node.left, AnyAll):
            raise QueryError("SQLite does not support ANY or ALL")
        if node.op in _UNSUPPORTED:
            raise QueryError(f"SQLite does not support {_UNSUPPORTED[node.op]}()")
        if node.op in ("LIKE", "NOT LIKE"):
            # SQLite LIKE ignores ASCII case. GLOB is case-sensitive.
            right = node.right
            if isinstance(right, Param) and isinstance(right.value, str):
                pattern = self.visit(replace(right, value=like_glob(right.value)))
            else:  # translated when the value is known
                pattern = f"__mizzle_like_glob({self.operand_of(right, node.left)})"
            glob = "NOT GLOB" if node.op == "NOT LIKE" else "GLOB"
            return f"{self.operand_of(node.left, right)} {glob} {pattern}"
        if node.op in ("ILIKE", "NOT ILIKE"):
            # lower() and LIKE fold ASCII letters only.
            lhs = self.operand_of(node.left, node.right)
            if isinstance(node.right, Param) and isinstance(node.right.value, str):
                like_glob(node.right.value)  # rejects a trailing escape, as PostgreSQL does
                rhs = self.operand_of(node.right, node.left)
            else:  # checked when the value is known
                rhs = f"__mizzle_like_pattern({self.operand_of(node.right, node.left)})"
            op = node.op.replace("ILIKE", "LIKE")
            return f"lower({lhs}) {op} lower({rhs}) ESCAPE '\\'"
        if node.op in _COMPARISONS and not self.inline_literals:
            left, right = _comparable(node.left, node.right)
            # The same in SQLite, also before 3.39.
            op = {"IS DISTINCT FROM": "IS NOT", "IS NOT DISTINCT FROM": "IS"}.get(node.op, node.op)
            return super().visit_BinaryOp(replace(node, left=left, op=op, right=right))
        if "json" in (value_kind(node.left), value_kind(node.right)):
            _schema_json(node.left, node.op, node.right)
        if _json_lookup(node.left) and isinstance(node.right, Param):
            # -> returns minified JSON, so minify the encoded value too.
            right = Func("json", (node.right,))
            if node.op in ("=", "<>", "<", "<=", ">", ">=") and not _json_text(node.right):
                # Compare numbers by value: JSON text keeps 1.0 apart from 1.
                lhs, rhs = self.operand_of(node.left), self.visit(right)
                return f"({_json_order(lhs)} {node.op} {_json_order(rhs)})"
            node = replace(node, right=right)
        return super().visit_BinaryOp(node)

    @override
    def visit_Rollup(self, node: Rollup) -> str:
        raise QueryError("SQLite does not support rollup()")

    @override
    def visit_Cube(self, node: Cube) -> str:
        raise QueryError("SQLite does not support cube()")

    @override
    def visit_GroupingSets(self, node: GroupingSets) -> str:
        raise QueryError("SQLite does not support grouping_sets()")

    @override
    def _with_ctes(self, ctes: Sequence[Cte]) -> str:
        if any(isinstance(cte.query, Returning) for cte in ctes):
            raise QueryError("SQLite does not support data-modifying CTEs")
        return super()._with_ctes(ctes)

    @override
    def visit_Delete(self, node: Delete[Table]) -> str:
        if node.using_:
            raise QueryError("SQLite does not support DELETE USING")
        return super().visit_Delete(node)

    @override
    def returning_clause(self, node: Returning[object], /) -> str:
        # SQLite requires the real target name here, even for an aliased write.
        self._scopes.append({node.table: real_table(node.table).__table__.name})
        try:
            return super().returning_clause(node)
        finally:
            self._scopes.pop()

    @override
    def on_conflict_clause(self, table: type[Table], conflict: OnConflict, /) -> str:
        if conflict.constraint is not None:
            raise QueryError("SQLite upserts need target columns instead of a constraint name")
        return super().on_conflict_clause(table, conflict)

    @override
    def _insert_text(self, node: Insert[Table]) -> str:
        if node.conflict and len(node.rows) == 1 and not node.rows[0]:
            # SQLite has no ON CONFLICT after DEFAULT VALUES. Supply one
            # declared default explicitly, leaving the rest to the database.
            from mizzle.dialects.sqlite import SQLiteDialect

            for attr, col in node.table.__table__.columns.items():
                if not col.read_only:
                    default = SQLiteDialect().column_default(col, self.casing) or "NULL"
                    node = replace(node, rows=({attr: Raw((default,))},))
                    break
        return super()._insert_text(node)

    @override
    def _insert_value(self, column: ColumnBase, value: object) -> str:
        if value is MISSING:
            raise QueryError("SQLite needs matching fields in each VALUES row, use insert_many()")
        return super()._insert_value(column, value)

    @override
    def upsert_source(self, query: str) -> str:
        # Without WHERE SQLite can parse ON CONFLICT as part of a join.
        return f"SELECT * FROM ({query}) WHERE 1"

    @override
    def compound_arm(self, query: SelectBase | CompoundBase, ordered: bool = False, /) -> str:
        from mizzle.core.query.select import SelectBase  # import cycle at module level

        # A recursive CTE can only read itself in a bare select. ORDER BY finds a column of
        # a bare select by its expression, so an ordered one is a subquery.
        if isinstance(query, SelectBase) and not ordered and self._plain_arm(query):
            return self._typed_query(query, self._kinds)
        with self._subquery():
            return f"SELECT * FROM ({self._typed_query(query, self._kinds)})"

    def _typed_query(self, query: SelectBase | CompoundBase, kinds: Sequence[str | None]) -> str:
        """``query`` with output columns of ``kinds``, the common ones of several queries."""
        from mizzle.core.query.select import CompoundBase  # import cycle at module level

        if isinstance(query, CompoundBase):
            self._outer_kinds = kinds
            return self.visit(query)
        [row] = output_rows(query)
        typed = [_as_kind(node, kind) for node, kind in zip(row, kinds, strict=False)]
        if len(typed) != len(row) or all(a is b for a, b in zip(typed, row, strict=True)):
            return self.visit(query)
        slots = cast("Sequence[ExprBase]", typed)
        projection = query.projection
        return self.visit(
            evolve(
                query,
                projection=dict(zip(projection, slots, strict=True))
                if isinstance(projection, dict)
                else tuple(slots),
                ctes=() if id(query) in self._lifted else query.ctes,
            )
        )

    @contextmanager
    def _subquery(self) -> Generator[None]:
        self._wrapped.append(len(self._bodies))
        try:
            yield
        finally:
            self._wrapped.pop()

    @override
    def from_source(self, source: Source, lateral: Sequence[Source] = ()) -> str:
        if self._wrapped and not isinstance(source, type) and not source.inline:
            key = self.name_key(source.name)
            cte = next((c for c in reversed(self._ctes) if self.name_key(c.name) == key), None)
            if any(
                body is cte and body.recursive and self._wrapped[-1] > i
                for i, (body, _, _) in enumerate(self._bodies)
            ):
                raise QueryError(
                    f"SQLite cannot read the recursive CTE {self.quote(source.name)} in a "
                    "subquery: the step must be one select without its own ORDER BY, LIMIT "
                    "or WITH, and the UNION can only be ordered by selected columns"
                )
        return super().from_source(source, lateral)

    @override
    def window(self, spec: Window) -> str:
        partition = tuple(map(_sort_key, spec.partition_by))
        order = tuple(map(_sort_key, spec.order_by))
        return super().window(replace(spec, partition_by=partition, order_by=order))

    @override
    def visit_CompoundBase(self, node: CompoundBase) -> str:
        kinds, self._outer_kinds = self._outer_kinds, None
        if kinds is None:
            kinds = [value_kind(t) for t in output_types(node)]
        saved, self._kinds = self._kinds, kinds
        try:
            return self._compound(node)
        finally:
            self._kinds = saved

    def _compound(self, node: CompoundBase) -> str:
        from mizzle.core.query.select import CompoundBase  # import cycle at module level

        node = evolve(node, order_by_=tuple(map(_sort_key, node.order_by_)))
        part: SelectBase | CompoundBase = node
        while isinstance(part, CompoundBase):
            if part.op in ("EXCEPT ALL", "INTERSECT ALL"):
                raise QueryError(f"SQLite does not support {part.op}")
            part = part.left
        if node.offset_ is not None and node.limit_ is None:
            node = replace(node, limit_=-1)
        if all(map(plain_column, node.order_by_)):
            return super().visit_CompoundBase(node)
        with self._subquery():  # the UNION is one, to be ordered by an expression
            return super().visit_CompoundBase(node)

    @override
    def _select_body(self, node: SelectBase) -> str:
        if (
            node.lock
            or node.distinct_on_
            or node.tablesample_
            or any(j.lateral for j in node.joins)
        ):
            raise QueryError(
                "SQLite does not support row locks, DISTINCT ON, TABLESAMPLE or LATERAL"
            )
        if node.offset_ is not None and node.limit_ is None:
            node = replace(node, limit_=-1)
        node = evolve(
            node,
            group_by_=tuple(map(_sort_key, node.group_by_)),
            order_by_=tuple(map(_sort_key, node.order_by_)),
        )
        return super()._select_body(node)

    def _tail(self, plan: LoadPlan) -> str:
        text = ""
        if plan.order_by:
            text += " ORDER BY " + ", ".join(self.scalar(_sort_key(o)) for o in plan.order_by)
        if plan.limit is not None:
            text += f" LIMIT {self.bind(plan.limit)}"
        elif plan.offset is not None:
            text += " LIMIT -1"
        if plan.offset is not None:
            text += f" OFFSET {self.bind(plan.offset)}"
        return text

    def _child(self, link: Link, plan: LoadPlan, parent: str) -> str:
        alias = self.new_alias()
        a = self.quote(alias)
        self._scopes.append({plan.table: alias})
        try:
            values: list[str] = []
            for _, column in plan.columns:
                ref = f"{a}.{self.column_name(column)}"
                if isinstance(column, custom):
                    # A custom column can contain different storage classes in each row.
                    # JSON cannot carry a blob, and older SQLite rounds unquoted reals.
                    ref = (
                        f"json_array(typeof({ref}), CASE typeof({ref}) "
                        f"WHEN 'blob' THEN hex({ref}) WHEN 'real' THEN __mizzle_real_text({ref}) "
                        f"ELSE {ref} END)"
                    )
                elif column.accepts == (bytes,):
                    ref = f"CASE WHEN {ref} IS NOT NULL THEN hex({ref}) END"
                elif column.sql_type == "real":
                    # SQLite JSON normally rounds REAL values to 15 significant digits.
                    ref = (
                        f"CASE WHEN typeof({ref}) = 'real' THEN __mizzle_real_text({ref}) "
                        f"ELSE {ref} END"
                    )
                values.append(ref)
            values.extend(
                f"json({self._child(lk, child, alias)})" for _, lk, child in plan.children
            )
            row = f"json_array({', '.join(values)})"
            if len(values) > 100:  # older versions take at most 127 arguments
                groups = (values[i : i + 100] for i in range(0, len(values), 100))
                texts = (" || ',' || ".join(f"json_quote({v})" for v in g) for g in groups)
                row = f"'[' || ({") || ',' || (".join(texts)}) || ']'"
            conditions = [
                f"{a}.{self.column_name(t)} = {self.quote(parent)}.{self.column_name(s)}"
                for s, t in zip(link.source_columns, link.target_columns, strict=True)
            ]
            if plan.where is not None:
                conditions.append(f"({self.visit(plan.where)})")
            source = f"{self.table_name(plan.table)} AS {a}"
            inner = f"SELECT {row} AS r FROM {source} WHERE {' AND '.join(conditions)}"
            if not link.many:
                return f"({inner} LIMIT 1)"
            # Crossing the subquery boundary loses SQLite's JSON subtype.
            return f"(SELECT json_group_array(json(r)) FROM ({inner}{self._tail(plan)}))"
        finally:
            self._scopes.pop()

    def visit_RelationalStatement(self, node: RelationalStatement) -> str:
        plan = node.plan
        prefix = self._with_ctes(node.ctes)
        alias = self.new_alias()
        real = real_table(plan.table)
        self._scopes.append({plan.table: alias, real: alias})
        try:
            values = [self.visit(c) for _, c in plan.columns]
            values.extend(self._child(lk, child, alias) for _, lk, child in plan.children)
            text = f"SELECT {', '.join(values)} FROM {self.table_name(real)} AS {self.quote(alias)}"
            if plan.where is not None:
                text += f" WHERE {self.visit(plan.where)}"
            return prefix + text + self._tail(plan)
        finally:
            self._scopes.pop()
