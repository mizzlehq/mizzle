"""MySQL SQL generation."""

from __future__ import annotations

import datetime
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from decimal import Decimal
from typing import TYPE_CHECKING, cast, final, override

from mizzle.core.compiler import CompiledQuery, Compiler, no_nul
from mizzle.core.errors import QueryError
from mizzle.core.query.base import STAMPS, evolve, output_types, value_kind
from mizzle.core.query.returning import Returning
from mizzle.core.schema.column import MISSING, NOW, Column, ColumnBase
from mizzle.core.schema.constraints import PrimaryKey
from mizzle.core.sql.alias import TableAlias, real_table
from mizzle.core.sql.functions import column_of, operand_column
from mizzle.core.sql.nodes import (
    Aggregate,
    AnyAll,
    Between,
    BinaryOp,
    Cast,
    Cube,
    ExprBase,
    Fragment,
    Func,
    GroupingSets,
    InList,
    Node,
    Operation,
    OrderBy,
    Over,
    Param,
    Placeholder,
    PostfixOp,
    Raw,
    Star,
)
from mizzle.dialects.mysql.text import mentions, unquote
from mizzle.dialects.mysql.types import as_stored, cast_type, encode_json, json_text, quoted

if TYPE_CHECKING:
    from mizzle.core.query.insert import Insert, OnConflict
    from mizzle.core.query.relational import LoadPlan, RelationalStatement
    from mizzle.core.query.select import CompoundBase, Cte, SelectBase, Slot
    from mizzle.core.query.update import Delete, Update
    from mizzle.core.schema.relations import Link
    from mizzle.core.schema.table import Table

MAX_PARAMS = 65_535
MAX_IDENTIFIER = 64  # characters
DEFAULT_SCHEMA = "default"  # the database of the connection
_ALL_ROWS = Fragment(("18446744073709551615",))  # MySQL has no OFFSET without LIMIT
_AUTO = ("smallserial", "serial", "bigserial")
_JSON = Column[object]("json", None, encoder=encode_json)
_NEW_VALUE = re.compile("`?excluded`?\\.`(?:[^`]|``)+`")
_MARKER = re.compile("\x00(\\d+)\x00")

_RENAMED = {
    "btrim": "TRIM",
    "length": "CHAR_LENGTH",  # LENGTH() counts bytes
    "random": "RAND",
    "log": "LOG10",
    "bool_and": "MIN",
    "every": "MIN",
    "bool_or": "MAX",
    "json_agg": "JSON_ARRAYAGG",
    "jsonb_agg": "JSON_ARRAYAGG",
    "json_object_agg": "JSON_OBJECTAGG",
    "jsonb_build_object": "JSON_OBJECT",
    "jsonb_build_array": "JSON_ARRAY",
}
_NO_FUNCTION = frozenset(
    [
        *("array_agg", "array_cat", "array_append", "array_remove", "array_position", "unnest"),
        *("to_tsvector", "to_tsquery", "plainto_tsquery", "phraseto_tsquery"),
        *("websearch_to_tsquery", "ts_rank", "ts_rank_cd", "ts_headline"),
        *("split_part", "regexp_match", "age", "to_char", "to_date", "to_timestamp"),
        *("make_interval", "jsonb_set"),
    ]
)
_NO_OPERATOR = {
    "&&": "overlaps()",
    "@@": "full-text search with matches()",
    "SIMILAR TO": "similar_to()",
    "NOT SIMILAR TO": "not_similar_to()",
}
_REGEX = {"~": ("", "c"), "~*": ("", "i"), "!~": ("NOT ", "c"), "!~*": ("NOT ", "i")}
_SPREADS = ("stddev_samp", "stddev_pop", "var_samp", "var_pop")
# MySQL's NULLIF() of a date or a time is a string.
_NULLIF = {
    "date": "DATE",
    "time": "TIME(6)",
    "timestamp": "DATETIME(6)",
    "timestamptz": "DATETIME(6)",
}
# extract(field FROM x) as MySQL computes it, and its type.
_EXTRACT = {
    "year": "YEAR({})",
    "quarter": "QUARTER({})",
    "month": "MONTH({})",
    "week": "WEEK({}, 3)",
    "day": "DAYOFMONTH({})",
    "dow": "(DAYOFWEEK({}) - 1)",
    "isodow": "(WEEKDAY({}) + 1)",
    "doy": "DAYOFYEAR({})",
    "isoyear": "(YEARWEEK({}, 3) DIV 100)",
    "hour": "HOUR({})",
    "minute": "MINUTE({})",
    "second": "((SECOND({0}) * 1000000 + MICROSECOND({0})) / 1000000)",
    "epoch": "(TIMESTAMPDIFF(MICROSECOND, '1970-01-01', {}) / 1000000)",
}
_TRUNCATE = {
    "year": "DATE_FORMAT({}, '%Y-01-01')",
    "quarter": "(MAKEDATE(YEAR({0}), 1) + INTERVAL QUARTER({0}) - 1 QUARTER)",
    "month": "DATE_FORMAT({}, '%Y-%m-01')",
    "week": "(DATE({0}) - INTERVAL WEEKDAY({0}) DAY)",
    "day": "DATE({})",
    "hour": "DATE_FORMAT({}, '%Y-%m-%d %H:00:00')",
    "minute": "DATE_FORMAT({}, '%Y-%m-%d %H:%i:00')",
    "second": "DATE_FORMAT({}, '%Y-%m-%d %H:%i:%s')",
}


def json_path(*steps: object) -> str:
    """A JSON path for object keys (str) and array positions (int, from the end if < 0)."""
    path = "$"
    for step in steps:
        if isinstance(step, bool) or not isinstance(step, str | int):
            raise QueryError("MySQL JSON keys must be strings or integer indexes")
        if isinstance(step, str):
            path += "." + encode_json(step)
        else:
            path += f"[{step}]" if step >= 0 else f"[last-{-step - 1}]"
    return path


def check_type(column: ColumnBase, value: object) -> None:
    """Refuse a value of another type next to ``column``. MySQL would convert one of them:
    every text that does not start with a digit equals 0."""
    if value is None or column.takes(value) or isinstance(value, Node):
        return
    accepts = column.accepts or ()
    number = isinstance(value, int | float | Decimal) and not isinstance(value, bool)
    if number and any(issubclass(t, int | float | Decimal) for t in accepts if t is not bool):
        return
    expected = " | ".join(t.__name__ for t in accepts)
    raise QueryError(f"{column.qualified_name} expects {expected}; got {type(value).__name__}")


def _strict(column: ColumnBase) -> ColumnBase:
    """``column`` with an encoder that checks the type, for a placeholder."""

    def encode(value: object) -> object:
        check_type(column, value)
        return column.encode(value)

    strict = Column[object](column.sql_type, column.accepts, column.name, encoder=encode)
    strict.attr = column.attr
    return strict


_FAMILIES = {
    **dict.fromkeys(("int", "float", "numeric", "bool"), "a number"),
    **dict.fromkeys(("date", "timestamp", "timestamptz"), "a date"),
    "text": "text",
    "interval": "an interval",
}
_COMPARISONS = ("=", "<>", "<", "<=", ">", ">=", "IS DISTINCT FROM", "IS NOT DISTINCT FROM")


def check_families(*nodes: Node) -> None:
    """Refuse to compare text with a number and the like, as other databases do."""
    families = {f: None for n in nodes if (f := _FAMILIES.get(value_kind(n) or ""))}
    if len(families) > 1:
        raise QueryError(f"cannot compare {' with '.join(families)}: cast() one of them")


def _replacement(text: str) -> str:
    """The new text of regexp_replace(): the group ``\\1`` is ``$1`` in MySQL."""

    def piece(match: re.Match[str]) -> str:
        char = match[1]
        if char is None:
            return r"\$"
        if char in "123456789&":
            return "$" + char.replace("&", "0")
        return r"\\" if char == "\\" else r"\\" + char

    return re.sub(r"\\(.)|\$", piece, text)


def _literal(node: Node) -> Param | None:
    """The Python value that ``node`` binds without a column."""
    param = node.expr if isinstance(node, Cast) and node.column is None else node
    return param if isinstance(param, Param) and param.column is None else None


def _key(node: Node) -> object:
    if (param := _literal(node)) is None:
        raise QueryError("MySQL JSON lookups need a literal key or path")
    return param.value


def key_columns(table: type[Table]) -> tuple[ColumnBase, ...]:
    """The columns of the primary key."""
    info = table.__table__
    if single := tuple(c for c in info.columns.values() if c.is_primary_key):
        return single
    for item in table.config():
        if isinstance(item, PrimaryKey):
            return tuple(item.columns)
    return ()


def _stored_kind(node: Node) -> str | None:
    """value_kind(), which does not know a time."""
    column = operand_column(node) if isinstance(node, ExprBase) else None
    timed = column is not None and re.match(r"time(\(|$)", column.sql_type)
    return "time" if timed else value_kind(node)


@final
class MySQLCompiler(Compiler):
    batch_params: int = MAX_PARAMS
    returning_rows: int | None = 1000  # read back in order, which costs rows * rows
    reads_ahead: bool = False

    # Set while a GROUP BY expression compiles: MySQL does not see that two of them are equal
    # when they hold parameters, so their values are written into the SQL.
    _inline: bool = False
    # The table an UPDATE or DELETE changes: a subquery that reads it must be materialized.
    _target: str | None = None
    _joined: bool = False  # an UPDATE of several tables: SET needs the table's name
    _insert_ctes: Sequence[Cte] = ()
    _windowed: Func | None = None  # the function whose OVER clause is being compiled
    _lists: tuple[tuple[int, int], ...] = ()

    # -- parameters -------------------------------------------------------------------

    @override
    def compile(self, node: Node) -> CompiledQuery:
        if isinstance(node, Returning):
            return self._insert_returning(cast("Returning[object]", node))
        compiled = super().compile(node)
        if len(compiled.params) > MAX_PARAMS:
            raise QueryError(
                f"query has {len(compiled.params)} parameters; MySQL allows at most "
                f"{MAX_PARAMS}. Split it into smaller batches."
            )
        return replace(compiled, lists=self._lists) if self._lists else compiled

    @override
    def param_marker(self, index: int, /) -> str:
        # MySQL's ``?`` has no number, so the order of the values is that of the text: see
        # finish(). NUL cannot stand in SQL text.
        return f"\x00{index}\x00"

    @override
    def finish(self, text: str) -> str:
        """Write each marker as ``?``, and put the values in that order."""
        pieces = _MARKER.split(text)
        order = [int(index) - 1 for index in pieces[1::2]]
        if order != list(range(len(self._params))):
            self._params = [self._params[i] for i in order]
            self._placeholders = [self._placeholders[i] for i in order]
        self._lists = ()
        if any(p is not None and p.in_list for p in self._placeholders):
            position, found = 0, list[tuple[int, int]]()
            for i, (piece, p) in enumerate(zip(pieces[::2], self._placeholders, strict=False)):
                position += len(piece)
                if p is not None and p.in_list:
                    found.append((i, position))
                position += 1  # the ?
            self._lists = tuple(found)
        return no_nul("?".join(pieces[::2]))

    @override
    def bind(self, value: object, placeholder: Placeholder | None = None) -> str:
        if isinstance(value, datetime.timedelta):  # an interval is a number of microseconds
            value = value // datetime.timedelta(microseconds=1)
        if isinstance(value, dict | list):
            value = encode_json(cast(object, value))
        if self._inline:
            if placeholder is not None:
                raise QueryError(
                    "MySQL cannot group by (or sort distinct rows by) an expression with a "
                    "placeholder(): pass the value itself"
                )
            return self.literal(value)
        if isinstance(value, int) and not -(2**63) <= value < 2**63:
            value = Decimal(value)
        return super().bind(value, placeholder)

    @override
    def _visit_grouped(self, node: Node) -> str:
        if self._grouped[id(node)] is not None:
            return super()._visit_grouped(node)
        saved, self._inline = (self._inline, self._bound), True
        self._bound = {}
        try:
            return super()._visit_grouped(node)
        finally:
            self._inline, self._bound = saved

    @override
    def literal(self, value: object) -> str:
        match value:
            case bool():
                return "TRUE" if value else "FALSE"
            case float() if not math.isfinite(value):
                raise QueryError("MySQL has no NaN or infinity")
            case float():
                text = repr(value)
                return text if "e" in text else text + "e0"  # 1.5 alone is a DECIMAL
            case Decimal() if not value.is_finite():
                raise QueryError("MySQL has no NaN or infinity")
            case Decimal():
                return format(value, "f")
            case datetime.timedelta():
                return str(value // datetime.timedelta(microseconds=1))
            case bytes():
                return f"X'{value.hex()}'"
            case str():
                return quoted(value)
            case datetime.datetime():
                if value.utcoffset() is not None:
                    value = value.astimezone(datetime.UTC).replace(tzinfo=None)
                return f"TIMESTAMP'{value.isoformat(' ')}'"
            case datetime.date():
                return f"DATE'{value.isoformat()}'"
            case datetime.time():
                return f"TIME'{value.isoformat()}'"
            case dict() | list() | tuple():
                return self.literal(encode_json(cast(object, value)))
            case _:
                return super().literal(value)

    @override
    def column_literal(self, column: ColumnBase, value: object) -> str:
        if column.sql_type == "json" and value is not None:
            return f"CAST({self.literal(value)} AS JSON)"
        return self.literal(value)

    # -- names ------------------------------------------------------------------------

    @override
    def quote(self, ident: str) -> str:
        return "`" + no_nul(ident).replace("`", "``") + "`"

    @override
    def type_name(self, sql_type: str) -> str:
        return cast_type(sql_type)

    @override
    def select_slot(self, slot: Slot) -> str:
        return self.named_slot(slot)

    # -- expressions ------------------------------------------------------------------

    @override
    def visit_Param(self, node: Param) -> str:
        if node.column is not None:
            check_type(node.column, node.value)
        text = super().visit_Param(node)
        column = node.column
        if column is not None and column.sql_type == "json" and not self.inline_literals:
            return f"CAST({text} AS JSON)"  # else it is one JSON string
        return text

    @override
    def visit_Placeholder(self, node: Placeholder) -> str:
        if node.column is not None and not node.validate_write:
            node = replace(node, column=_strict(node.column))
        text = super().visit_Placeholder(node)
        if node.column is not None and node.column.sql_type == "json" and not node.validate_write:
            return f"CAST({text} AS JSON)"
        return text

    @override
    def value(self, column: ColumnBase, value: object) -> str:
        if isinstance(value, Placeholder) and value.column is None:
            value = replace(value, column=column, validate_write=True)
        return super().value(column, value)

    def _text(self, node: Node, yes: str = "true", no: str = "false") -> str:
        """``node`` as text: a boolean is a number in MySQL."""
        text = self.scalar(node)
        if value_kind(node) != "bool":
            return text
        return f"CASE WHEN {text} THEN '{yes}' WHEN NOT ({text}) THEN '{no}' END"

    @override
    def visit_Cast(self, node: Cast) -> str:
        if (param := _literal(node)) is not None and not self.inline_literals:
            # The driver sends a value with its type.
            if node.type in ("json", "jsonb"):
                return self.visit(Param(param.value, _JSON))
            text = self.visit(param)
            return f"CAST({text} AS BINARY)" if isinstance(param.value, bytes) else text
        source, target = value_kind(node.expr), value_kind(node)
        if target == "bool" and source != "bool":
            if source not in ("int", "float", "numeric"):
                raise QueryError(f"MySQL cannot cast {source or 'this'} to a boolean")
            return f"({self.operand(node.expr)} <> 0)"
        if target == "text" and source == "bool":
            return self._text(node.expr)
        if node.type == "numeric" and source == "numeric":
            return self.scalar(node.expr)  # no fixed number of digits to cast it to
        if node.type == "numeric" and source == "int":
            return f"CAST({self.scalar(node.expr)} AS DECIMAL(20, 0))"
        if target == "interval":
            raise QueryError("MySQL has no interval type")
        return super().visit_Cast(node)

    @override
    def visit_Raw(self, node: Raw) -> str:
        if node is NOW:  # on_update_now(), not SQL supplied by the caller
            return "CURRENT_TIMESTAMP(6)"
        return super().visit_Raw(node)

    @override
    def visit_Fragment(self, node: Fragment) -> str:
        parts = node.parts
        if parts == ("CURRENT_TIMESTAMP",):
            return "CURRENT_TIMESTAMP(6)"
        if parts[0] == "extract(" and len(parts) == 5 and isinstance(parts[3], Node):
            field, value = str(parts[1]), parts[3]
            if field not in _EXTRACT or value_kind(value) == "interval":
                raise QueryError(f"MySQL does not support extract({field!r}) here")
            if field == "epoch" and _stored_kind(value) == "time":
                time = self.operand(value)
                return f"CAST(TIME_TO_SEC({time}) + MICROSECOND({time}) / 1e6 AS DECIMAL(20, 6))"
            digits = "(20, 6)" if field in ("second", "epoch") else "(10, 0)"
            return f"CAST({_EXTRACT[field].format(self.operand(value))} AS DECIMAL{digits})"
        return super().visit_Fragment(node)

    @override
    def visit_Func(self, node: Func) -> str:
        if node.opaque:
            return super().visit_Func(node)
        name = node.name
        if name in _NO_FUNCTION:
            raise QueryError(f"MySQL does not support {name}()")
        if issubclass(type(node), Aggregate):
            aggregate = cast("Aggregate[object]", node)
            if aggregate.within_group_:
                raise QueryError(f"MySQL does not support {name}() WITHIN GROUP")
            if "ARRAYAGG" in _RENAMED.get(name, ""):
                return self._json_agg(aggregate)
            if name == "json_object_agg" and aggregate.filter_ is not None:
                raise QueryError("MySQL does not support json_object_agg() with a filter")
            if aggregate.filter_ is not None:  # NULLs do not count in an aggregate
                first = aggregate.args[0]
                kept = "1" if isinstance(first, Star) else self.scalar(first)
                chosen = Fragment((f"CASE WHEN {self.visit(aggregate.filter_)} THEN {kept} END",))
                plain = Func(name, (chosen, *aggregate.args[1:]), aggregate.distinct)
                text = self.visit_Func(plain)
                return text if node is self._windowed else self._aggregated(aggregate, text)
        if name == "now":
            return "CURRENT_TIMESTAMP(6)"
        if name == "date_trunc":
            unit, value = self.visit(node.args[0]).strip("'"), self.operand(node.args[1])
            if unit not in _TRUNCATE or value_kind(node.args[1]) == "interval":
                raise QueryError(f"MySQL does not support date_trunc({unit!r}) here")
            return f"CAST({_TRUNCATE[unit].format(value)} AS DATETIME(6))"
        if name in ("left", "right") and (count := int(self.visit(node.args[1]))) < 0:
            # Without the last or the first characters: MySQL gives an empty string.
            text = self.scalar(node.args[0])
            return f"{name.upper()}({text}, CHAR_LENGTH({text}) - {-count})"
        if name in ("lpad", "rpad"):
            text, size = self.scalar(node.args[0]), max(0, int(self.visit(node.args[1])))
            if (fill := _literal(node.args[2])) is not None and fill.value == "":
                return f"LEFT({text}, {size})"
            return f"{name.upper()}({text}, {size}, {self.scalar(node.args[2])})"
        if name == "regexp_replace":
            return self._regexp_replace(node)
        if name in ("jsonb_build_object", "jsonb_build_array"):
            keyed = name == "jsonb_build_object"
            parts = [
                self.scalar(a) if keyed and i % 2 == 0 else self._json_item(a)
                for i, a in enumerate(node.args)
            ]
            return f"{_RENAMED[name]}({', '.join(parts)})"
        if name == "nullif" and (kind := _stored_kind(node)) in _NULLIF:
            # MySQL gives a string, and a cast of it to a time loses the microseconds, unless
            # it is cast to CHAR first.
            wide = "TIME(6)" if kind == "time" else "DATETIME(6)"
            a, b = (f"CAST({self.scalar(arg)} AS {wide})" for arg in node.args)
            return f"CAST(CAST(NULLIF({a}, {b}) AS CHAR) AS {_NULLIF[kind]})"
        if name == "strpos":
            text, part = map(self.scalar, node.args)
            return f"LOCATE({part}, {text})"
        if name == "starts_with":
            text, prefix = map(self.operand, node.args)
            return f"(LEFT({text}, CHAR_LENGTH({prefix})) = {prefix})"
        if name == "concat":  # NULL counts as empty
            texts = (f"COALESCE({self._text(a, 't', 'f')}, '')" for a in node.args)
            return f"CONCAT({', '.join(texts)})"
        if name == "substr":
            node = self._from_first(node)
        if name in ("greatest", "least"):
            return self._extreme(node)
        if name == "string_agg":
            if (separator := _literal(node.args[1])) is None:
                raise QueryError("MySQL string_agg() needs a literal delimiter")
            distinct = "DISTINCT " if node.distinct else ""
            between = self.literal(str(separator.value))
            return f"GROUP_CONCAT({distinct}{self.scalar(node.args[0])} SEPARATOR {between})"
        if name in _RENAMED and not (name == "log" and len(node.args) == 2):
            node = replace(node, name=_RENAMED[name])
        text = super().visit_Func(node)
        if name in ("sign", "ceil", "floor") and value_kind(node) == "float":
            return f"CAST({text} AS DOUBLE)"  # of an integer it is an integer
        if name == "nullif" and value_kind(node) == "float" != value_kind(node.args[0]):
            return f"CAST({text} AS DOUBLE)"  # it has the type of the first argument
        return text if node is self._windowed else self._aggregated(node, text)

    def _json_item(self, node: Node) -> str:
        """``node`` as an item of a JSON document: a boolean is a number in MySQL."""
        if value_kind(node) != "bool":
            return self.scalar(node)
        return f"CAST({self._text(node)} AS JSON)"

    def _json_agg(self, node: Aggregate[object]) -> str:
        item = self._json_item(node.args[0])
        if node.filter_ is None:
            return f"JSON_ARRAYAGG({item})"
        # JSON_ARRAYAGG() keeps the NULL of a row that is filtered out.
        kept = f"CASE WHEN {self.visit(node.filter_)} THEN JSON_EXTRACT(JSON_ARRAY({item}), '$[0]')"
        return f"CAST(CONCAT('[', GROUP_CONCAT({kept} END SEPARATOR ','), ']') AS JSON)"

    def _regexp_replace(self, node: Func) -> str:
        new = _literal(node.args[2])
        flags = _literal(node.args[3]) if len(node.args) > 3 else Param("")
        if new is None or flags is None:
            raise QueryError("MySQL regexp_replace() needs a literal replacement and flags")
        if extra := set(str(flags.value)) - {"g", "i"}:
            raise QueryError(f"MySQL regexp_replace() has no flag {min(extra)!r}, only g and i")
        every = 0 if "g" in str(flags.value) else 1
        case = "i" if "i" in str(flags.value) else "c"
        parts = [self.scalar(a) for a in node.args[:2]]
        parts.append(self.bind(_replacement(str(new.value))))
        return f"REGEXP_REPLACE({', '.join(parts)}, 1, {every}, '{case}')"

    def _aggregated(self, node: Func, text: str) -> str:
        """The result in the type it has elsewhere: MySQL's SUM() of integers is a decimal."""
        if node.name in _SPREADS and value_kind(node.args[0]) in ("int", "numeric"):
            return f"CAST({text} AS DECIMAL(65, 16))"
        if node.name not in ("sum", "avg") or not node.args:
            return text
        column = column_of(node.args[0])
        kind = value_kind(node.args[0])
        small = column is not None and column.sql_type in ("smallint", "integer", *_AUTO[:2])
        if kind == "interval" or (node.name == "sum" and kind == "int" and small):
            return f"CAST({text} AS SIGNED)"
        return text

    @override
    def visit_Over(self, node: Over) -> str:
        saved, self._windowed = self._windowed, node.func  # cast after OVER, not before
        try:
            text = super().visit_Over(node)
        finally:
            self._windowed = saved
        return self._aggregated(node.func, text)

    def _extreme(self, node: Func) -> str:
        """GREATEST() and LEAST() that skip NULL, as they do elsewhere: each argument falls
        back to the others."""
        if value_kind(node.args[0]) == "json":
            raise QueryError(f"MySQL cannot call {node.name}() on JSON")
        args = [self.scalar(a) for a in node.args]
        if len(args) == 1:
            return args[0]
        every = ", ".join(args)
        return f"{node.name}({', '.join(f'COALESCE({arg}, {every})' for arg in args)})"

    def _from_first(self, node: Func) -> Func:
        """``substr()`` that counts from before the first character, not from the end."""
        start, *length = [int(self.visit(a)) for a in node.args[1:]]
        if length and length[0] < 0:
            raise QueryError("substring() length must not be negative")
        if start >= 1:
            return node
        numbers = [1, *(max(0, start + n - 1) for n in length)]
        return replace(node, args=(node.args[0], *(Fragment((str(n),)) for n in numbers)))

    @override
    def visit_Operation(self, node: Operation) -> str:
        op, left, right = node.op, value_kind(node.left), value_kind(node.right)
        if op == "||":
            return f"CONCAT({self._text(node.left)}, {self._text(node.right)})"
        dates = (left in STAMPS, right in STAMPS)
        if any(dates) or "interval" in (left, right):
            return self._date_operation(node, left, right)
        text = super().visit_Operation(node)
        if op == "/" and left == right == "int":
            return super().visit_Operation(replace(node, op="DIV"))
        return text

    def _date_operation(self, node: Operation, left: str | None, right: str | None) -> str:
        op = node.op
        if left == right == "interval" and op in ("+", "-"):
            return super().visit_Operation(node)
        a, b = self.operand_of(node.left, node.right), self.operand_of(node.right, node.left)
        if left in STAMPS and right in STAMPS and op == "-":
            if left == right == "date":
                return f"DATEDIFF({a}, {b})"
            return f"TIMESTAMPDIFF(MICROSECOND, {b}, {a})"
        if right in STAMPS and op == "+":
            a, b, left, right = b, a, right, left
        if left in STAMPS and op in ("+", "-"):
            how = "DATE_ADD" if op == "+" else "DATE_SUB"
            if right == "interval":
                stamp = f"CAST({a} AS DATETIME(6))" if left == "date" else a
                return f"{how}({stamp}, INTERVAL {b} MICROSECOND)"
            if left == "date" and right == "int":
                return f"{how}({a}, INTERVAL {b} DAY)"
        raise QueryError(
            f"MySQL cannot compute {value_kind(node.left) or 'an unknown type'} {op} "
            f"{value_kind(node.right) or 'an unknown type'}: use a date or timestamp with a "
            "timedelta, or subtract two dates or timestamps"
        )

    @override
    def visit_BinaryOp(self, node: BinaryOp) -> str:
        op, left, right = node.op, node.left, node.right
        if issubclass(type(right), AnyAll):
            value = cast("AnyAll[object]", node.right).value
            if isinstance(value, Placeholder) and value.in_list:
                return self._in_placeholder(node, value)
        if op in _COMPARISONS:
            check_families(left, right)
        if op in _NO_OPERATOR:
            raise QueryError(f"MySQL does not support {_NO_OPERATOR[op]}")
        if op in ("IS DISTINCT FROM", "IS NOT DISTINCT FROM"):
            same = super().visit_BinaryOp(replace(node, op="<=>"))
            return f"NOT ({same})" if op == "IS DISTINCT FROM" else same
        if op in ("ILIKE", "NOT ILIKE"):
            a, b = self.operand_of(left, right), self.operand_of(right, left)
            return f"LOWER({a}) {op.replace('ILIKE', 'LIKE')} LOWER({b})"
        if op in _REGEX:
            a, b = self.operand_of(left, right), self.operand_of(right, left)
            negate, case = _REGEX[op]
            return f"{negate}REGEXP_LIKE({a}, {b}, '{case}')"
        if op in ("@>", "<@"):
            whole, part = (left, right) if op == "@>" else (right, left)
            return f"JSON_CONTAINS({self.scalar(whole)}, {self.scalar(part)})"
        if op in ("?", "?|", "?&"):
            keys = _key(right)
            listed = [keys] if op == "?" else list(cast("Sequence[object]", keys))
            document = self.operand(left)
            found = [
                f"(JSON_CONTAINS_PATH({document}, 'one', {self.bind(json_path(key))}) OR "
                f"(JSON_TYPE({document}) <> 'OBJECT' AND "
                f"JSON_CONTAINS({document}, {self.bind(encode_json(key))})))"
                for key in listed
            ]
            return f"({(' AND ' if op == '?&' else ' OR ').join(found) or 'FALSE'})"
        return super().visit_BinaryOp(node)

    @override
    def visit_AnyAll(self, node: AnyAll[object]) -> str:
        if node.values is not None or not isinstance(node.value, Node):
            raise QueryError("MySQL has no arrays: use in_() with a list")
        if isinstance(node.value, Param | Placeholder | ColumnBase):
            raise QueryError("MySQL has no arrays: use in_() with a list")
        return super().visit_AnyAll(node)

    @override
    def _quantified_array(self, values: tuple[object, ...], other: Node | None) -> str:
        raise QueryError("MySQL has no arrays: use in_() with a list")

    def _in_placeholder(self, node: BinaryOp, value: Placeholder) -> str:
        """``IN (?)``: CompiledQuery.bind() writes one ``?`` for each value of the list."""
        column = operand_column(node.left) if isinstance(node.left, ExprBase) else None
        if value_kind(node.left) == "json":
            raise QueryError("MySQL cannot compare JSON with a list placeholder")
        if column is not None:
            value = replace(value, column=_strict(column).array_column())
        op = "IN" if node.op == "=" else "NOT IN"
        return f"{self.operand_of(node.left)} {op} ({super().visit_Placeholder(value)})"

    @override
    def visit_InList(self, node: InList) -> str:
        values = node.values
        if isinstance(values, tuple):
            if values and value_kind(node.item) == "json":  # MySQL has no IN for JSON
                same = " OR ".join(self.visit(BinaryOp(node.item, "=", v)) for v in values)
                return f"NOT ({same})" if node.negate else f"({same})"
            check_families(node.item, *values)
            return super().visit_InList(node)
        if len(outputs := output_types(values)) == 1:
            check_families(node.item, outputs[0])
        text = super().visit_InList(node)
        limited = getattr(values, "limit_", None) is not None
        if limited and "AS `_rows`" not in text:  # MySQL has no LIMIT in this place
            op = "NOT IN" if node.negate else "IN"
            inner = f"SELECT * FROM ({self.visit(values)}) AS `_rows`"
            return f"{self.operand_of(node.item)} {op} ({inner})"
        return text

    @override
    def visit_Between(self, node: Between) -> str:
        if "json" in map(value_kind, (node.item, node.low, node.high)):
            above = self.visit(BinaryOp(node.item, ">=", node.low))
            return f"({above} AND {self.visit(BinaryOp(node.item, '<=', node.high))})"
        check_families(node.item, node.low, node.high)
        return super().visit_Between(node)

    @override
    def visit_PostfixOp(self, node: PostfixOp[object]) -> str:
        if node.op == "AT TIME ZONE":
            raise QueryError("MySQL does not support at_time_zone()")
        if node.op not in ("->", "->>", "#>", "#>>"):
            return super().visit_PostfixOp(node)
        source, key = self.operand_of(node.item), _key(node.right)
        steps = list(cast("Sequence[object]", key)) if node.op.startswith("#") else [key]
        plain: list[object] = []
        for step in steps:
            digits = isinstance(step, str) and re.fullmatch(r"-?\d{1,9}", step)
            if not isinstance(step, int) and not (digits and node.op.startswith("#")):
                plain.append(step)
                continue
            # MySQL reads $[0] of a value that is not an array as the value itself. In a path
            # "0" is a key of an object too.
            if plain:
                source, plain = f"JSON_EXTRACT({source}, {self.bind(json_path(*plain))})", []
            index = self.bind(json_path(int(cast("str | int", step))))
            other = self.bind(json_path(step)) if isinstance(step, str) else None
            named = f" ELSE JSON_EXTRACT({source}, {other})" if other else ""
            source = (
                f"CASE JSON_TYPE({source}) WHEN 'ARRAY' "
                f"THEN JSON_EXTRACT({source}, {index}){named} END"
            )
        if plain:
            source = f"JSON_EXTRACT({source}, {self.bind(json_path(*plain))})"
        if not node.op.endswith(">>"):
            return source
        return f"CASE WHEN JSON_TYPE({source}) <> 'NULL' THEN JSON_UNQUOTE({source}) END"

    @override
    def visit_OrderBy(self, node: OrderBy) -> str:
        text = super().visit_OrderBy(replace(node, nulls=None))
        if node.nulls is None:  # MySQL sorts NULL as the smallest value
            return text
        how = " DESC" if node.nulls == "first" else ""
        return f"({self.scalar(node.expr)}) IS NULL{how}, {text}"

    @override
    def visit_Cube(self, node: Cube) -> str:
        raise QueryError("MySQL does not support cube()")

    @override
    def visit_GroupingSets(self, node: GroupingSets) -> str:
        raise QueryError("MySQL does not support grouping_sets()")

    # -- SELECT -----------------------------------------------------------------------

    @override
    def visit_SelectBase(self, node: SelectBase) -> str:
        return self._subquery(node, super().visit_SelectBase)

    @override
    def visit_CompoundBase(self, node: CompoundBase) -> str:
        if node.offset_ is not None and node.limit_ is None:
            node = evolve(node, limit_=_ALL_ROWS)
        return self._subquery(node, super().visit_CompoundBase)

    @override
    def compound_arm(self, query: SelectBase | CompoundBase, _ordered: bool = False, /) -> str:
        from mizzle.core.query.select import CompoundBase  # import cycle at module level

        text = super().compound_arm(query)
        if isinstance(query, CompoundBase) and query.order_by_:
            # MySQL looks for the columns of its ORDER BY in the outer first query.
            return f"(SELECT * FROM {text} AS `_arm`)"
        return text

    def _subquery[N](self, node: N, visit: Callable[[N], str]) -> str:
        """MySQL refuses a subquery on the table a statement changes, unless its rows are
        collected first."""
        target, self._target = self._target, None
        try:
            text = visit(node)
        finally:
            self._target = target
        if target is None or target not in text:
            return text
        return f"SELECT * FROM ({text}) AS `_rows`"

    @override
    def _select_body(self, node: SelectBase) -> str:
        if node.distinct_on_ or node.tablesample_:
            raise QueryError("MySQL does not support DISTINCT ON or TABLESAMPLE")
        if any(join.kind.startswith("FULL") for join in node.joins):
            raise QueryError("MySQL does not support FULL JOIN")
        if node.lock is not None and node.lock.strength not in ("UPDATE", "SHARE"):
            raise QueryError(f"MySQL does not support FOR {node.lock.strength}")
        if node.offset_ is not None and node.limit_ is None:
            node = evolve(node, limit_=_ALL_ROWS)
        return super()._select_body(node)

    @override
    def count_value(self, value: int | Placeholder) -> str:
        return self.visit(value) if isinstance(value, Node) else super().count_value(value)

    @override
    def _with_ctes(self, ctes: Sequence[Cte]) -> str:
        if any(isinstance(cte.query, Returning) for cte in ctes):
            raise QueryError("MySQL does not support data-modifying CTEs")
        return super()._with_ctes(ctes)

    # -- INSERT / UPDATE / DELETE -----------------------------------------------------

    @override
    def visit_Returning(self, node: Returning[object]) -> str:
        raise QueryError("MySQL can only use returning() on an insert that is run by itself")

    def _insert_returning(self, node: Returning[object]) -> CompiledQuery:
        """MySQL has no RETURNING: the insert, and the SELECT that reads its rows back."""
        from mizzle.core.query.insert import Insert  # import cycle at module level

        query = node.query
        if not isinstance(query, Insert):
            raise QueryError(
                f"MySQL does not support returning() on {type(query).__name__.lower()}(): "
                "select the rows in the same transaction"
            )
        insert = cast("Insert[Table]", query)
        if insert.source is not None or insert.conflict is not None or insert.ctes:
            raise QueryError(
                "MySQL supports returning() on insert().values(...) only, without "
                "on_duplicate_key_update(): select the rows in the same transaction"
            )
        filled = insert.with_defaults()  # once: both statements use these values
        first = self.compile(filled)
        rows = type(self)(self.casing).compile(self._read_back(node, filled))
        return replace(first, dynamic=first.dynamic or bool(insert.defaulted), then=rows)

    def _read_back(self, node: Returning[object], insert: Insert[Table]) -> Node:
        table, rows = insert.table, insert.rows
        attrs = [c.attr for c in key_columns(real_table(table))]
        columns = table.__table__.columns
        name = table.__name__
        if not attrs:
            raise QueryError(f"MySQL needs a primary key on {name} for returning()")
        auto = [a for a in attrs if columns[a].sql_type in _AUTO and all(a not in r for r in rows)]
        given = [a for a in attrs if a not in auto]
        for attr in given:
            if any(attr not in row or isinstance(row[attr], Node) for row in rows):
                raise QueryError(
                    f"MySQL cannot find the new rows of {name} for returning(): give every "
                    f"row a value for {columns[attr].qualified_name}, or none if it is a serial()"
                )
        if auto and given and len(rows) > 1:
            raise QueryError(f"MySQL supports returning() on {name} for one row at a time")

        def match(row: Mapping[str, object]) -> list[str | Node]:
            parts: list[str | Node] = []
            for attr in given:
                before, after = as_stored(columns[attr])
                parts += [" AND " if parts else "", columns[attr], f" = {before}"]
                parts += [Param(row[attr], columns[attr]), after]
            for attr in auto:
                parts += [" AND " if parts else "", columns[attr], " = LAST_INSERT_ID()"]
            return parts

        text: list[str | Node] = ["SELECT "]
        projection = node.projection
        if projection is None:
            slots: list[tuple[str | None, Node]] = [(None, c) for c in columns.values()]
        elif isinstance(projection, dict):
            slots = list(projection.items())
        else:
            slots = [(None, e) for e in projection]
        for i, (key, slot) in enumerate(slots):
            text += [", " if i else "", slot, f" AS {self.quote(key)}" if key else ""]
        text.append(f" FROM {self.source(table)} WHERE ")
        if len(rows) == 1:
            text += match(rows[0])
        elif auto:  # InnoDB gives the rows of one INSERT ... VALUES numbers in a row
            key_ = columns[auto[0]]
            text += [key_, " >= LAST_INSERT_ID() AND ", key_, " < LAST_INSERT_ID() + "]
            text += [f"{len(rows)} * @@auto_increment_increment ORDER BY ", key_]
        else:
            orders: list[str | Node] = []
            for i, row in enumerate(rows):
                text += [" OR (" if i else "(", *match(row), ")"]
                orders += [" WHEN ", *match(row), f" THEN {i}"]
            text += [" ORDER BY CASE", *orders, " END"]
        return Fragment(tuple(text))

    @override
    def on_conflict_clause(self, table: type[Table], conflict: OnConflict, /) -> str:
        if conflict.action != "duplicate":
            raise QueryError(
                "MySQL has no ON CONFLICT: use on_duplicate_key_update(), which acts on a "
                "conflict with any unique key"
            )
        with self._from_items((table,)):
            self._froms[-1]["excluded"] = "excluded"
            return f"ON DUPLICATE KEY UPDATE {self.set_list(table, conflict.set_)}"

    @override
    def visit_Insert(self, node: Insert[Table]) -> str:
        if node.overriding is not None:
            raise QueryError("MySQL has no OVERRIDING clause")
        if issubclass(node.table, TableAlias):
            raise QueryError("MySQL cannot insert into an alias of a table")
        if not node.ctes:
            return super().visit_Insert(node)
        if node.source is None:
            raise QueryError("MySQL supports with_() only on insert().from_select()")
        saved, self._insert_ctes = self._insert_ctes, node.ctes
        try:
            return super().visit_Insert(evolve(node, ctes=()))
        finally:
            self._insert_ctes = saved

    @override
    def _insert_select_text(self, node: Insert[Table], source: SelectBase | CompoundBase) -> str:
        names = ", ".join(self.column_name(c) for c in node.source_columns)
        depth = len(self._ctes)
        prefix = self._with_ctes(self._insert_ctes)
        query = self.visit(source)
        del self._ctes[depth:]
        if prefix:
            query = f"{prefix}SELECT * FROM ({query}) AS `_source` ({names})"
        head = f"INSERT INTO {self.source(node.table)} ({names}) "
        if node.conflict is None:
            return head + query
        clause = self.on_conflict_clause(node.table, node.conflict)
        given = {c.attr for c in node.source_columns}
        if missing := self._unknown_new(node.table, clause, given):
            raise QueryError(
                f"excluded({node.table.__name__}.{missing[0]}) needs that column in from_select()"
            )
        return f"{head}SELECT * FROM ({query}) AS `excluded` ({names}) {clause}"

    @override
    def _insert_text(self, node: Insert[Table]) -> str:
        if node.conflict is None and not any(node.rows):
            rows = ", ".join(["()"] * len(node.rows))
            return f"INSERT INTO {self.source(node.table)} () VALUES {rows}"
        clause = ""
        if node.conflict is not None:
            clause = " AS `excluded` " + self.on_conflict_clause(node.table, node.conflict)
            # Unlike elsewhere, excluded() has only the columns that VALUES names.
            if missing := self._unknown_new(node.table, clause, {a for r in node.rows for a in r}):
                first_row = {**dict.fromkeys(missing, MISSING), **node.rows[0]}
                node = evolve(node, rows=(first_row, *node.rows[1:]))
        text = super()._insert_text(evolve(node, conflict=None))
        if text.endswith(" DEFAULT VALUES"):
            first = self.column_name(next(iter(node.table.__table__.columns.values())))
            text = text.removesuffix("DEFAULT VALUES") + f"({first}) VALUES (DEFAULT)"
        return text + clause

    def _unknown_new(self, table: type[Table], clause: str, known: set[str]) -> list[str]:
        """The columns that ``clause`` reads with excluded() and the insert does not give."""
        read = {m.group().rpartition(".")[2] for m in _NEW_VALUE.finditer(clause)}
        columns = table.__table__.columns.items()
        return [a for a, c in columns if a not in known and self.column_name(c) in read]

    @override
    def set_list(self, table: type[Table], values: Mapping[str, object]) -> str:
        """In an order where each value still reads the old columns: MySQL sets them one by
        one, so in ``SET a = b, b = a`` the second one reads the new ``a``."""
        items = dict(self.set_items(table, values))
        if len(items) > 1:
            items = self._ordered(table, items)
        prefix = f"{self.quote(self._qualifier(table))}." if self._joined else ""
        return ", ".join(f"{prefix}{name} = {value}" for name, value in items.items())

    @staticmethod
    def _qualifier(table: type[Table]) -> str:
        return table.__table__.name

    def _ordered(self, table: type[Table], items: dict[str, str]) -> dict[str, str]:
        reads: dict[str, set[str]] = {}
        for name, value in items.items():
            text = _NEW_VALUE.sub("", value)  # excluded(): not of the stored row
            reads[name] = {
                other for other in items if other != name and mentions(text, [unquote(other)])
            }
        if self._joined and any(reads.values()):
            raise QueryError(
                f"update({table.__name__}) with from_() sets a column that another value reads; "
                "MySQL does not promise an order. Use two updates in a transaction"
            )
        ordered: dict[str, str] = {}
        while len(ordered) < len(items):
            left = [name for name in items if name not in ordered]
            # The next one is a column that no other value still has to read.
            free = [n for n in left if not any(n in reads[m] for m in left if m != n)]
            if not free:
                names = ", ".join(left)
                raise QueryError(
                    f"update({table.__name__}): MySQL sets the columns one by one, so it cannot "
                    f"exchange {names}. Use two updates in a transaction"
                )
            ordered[free[0]] = items[free[0]]
        return ordered

    @override
    def visit_Update(self, node: Update[Table]) -> str:
        if not node.values_:
            raise QueryError(f"update({node.table.__name__}) needs .set(...)")
        self._note_write()
        self._require_filter(node, "update")
        prefix = self._with_ctes(node.ctes)
        with self._from_items((node.table, *node.from_sources)):
            sources = [self.source(node.table), *map(self.from_source, node.from_sources)]
            saved = self._target, self._joined
            self._target = self.table_name(real_table(node.table))
            self._joined = bool(node.from_sources)
            try:
                text = f"UPDATE {', '.join(sources)} SET {self.set_list(node.table, node.values_)}"
                if node.where_ is not None:
                    text += f" WHERE {self.visit(node.where_)}"
            finally:
                self._target, self._joined = saved
        return prefix + text

    @override
    def visit_Delete(self, node: Delete[Table]) -> str:
        self._note_write()
        self._require_filter(node, "delete")
        prefix = self._with_ctes(node.ctes)
        with self._from_items((node.table, *node.using_)):
            text = "DELETE "
            if node.using_:
                text += f"{self.quote(self._qualifier(node.table))} "
            sources = [self.source(node.table), *map(self.from_source, node.using_)]
            text += "FROM " + ", ".join(sources)
            saved, self._target = self._target, self.table_name(real_table(node.table))
            try:
                if node.where_ is not None:
                    text += f" WHERE {self.visit(node.where_)}"
            finally:
                self._target = saved
        return prefix + text

    # -- relational queries -----------------------------------------------------------

    def _tail(self, plan: LoadPlan) -> tuple[str, str]:
        order = ", ".join(self.scalar(o) for o in plan.order_by)
        text = f" ORDER BY {order}" if order else ""
        if plan.limit is not None:
            text += f" LIMIT {self.bind(plan.limit)}"
        elif plan.offset is not None:
            text += f" LIMIT {self.visit(_ALL_ROWS)}"
        if plan.offset is not None:
            text += f" OFFSET {self.bind(plan.offset)}"
        return order, text

    def _child(self, link: Link, plan: LoadPlan, parent: str) -> str:
        """Related rows as a JSON array of arrays."""
        alias = self.new_alias()
        self._scopes.append({plan.table: alias})
        self._froms.append({alias: plan.table})
        try:
            a = self.quote(alias)
            values = [json_text(c, f"{a}.{self.column_name(c)}") for _, c in plan.columns]
            for _, lk, child in plan.children:
                nested = self._child(lk, child, alias)
                values.append(f"CAST({nested} AS JSON)" if lk.many else nested)
            conditions = [
                f"{a}.{self.column_name(t)} = {self.quote(parent)}.{self.column_name(s)}"
                for s, t in zip(link.source_columns, link.target_columns, strict=True)
            ]
            if plan.where is not None:
                conditions.append(f"({self.visit(plan.where)})")
            self._check_cte_name(plan.table)
            source = f"{self.table_name(plan.table)} AS {a} WHERE {' AND '.join(conditions)}"
            order, tail = self._tail(plan) if link.many else ("", "")
            if order:  # the last item of each row: the decoder sorts by it
                values.append(f"ROW_NUMBER() OVER (ORDER BY {order})")
            row = f"JSON_ARRAY({', '.join(values)})"
            if not link.many:
                return f"(SELECT {row} FROM {source} LIMIT 1)"
            # JSON_ARRAYAGG() has no order. GROUP_CONCAT() has one, but it fails when a row is
            # larger than the server's sort buffer.
            if tail:
                source, row = f"(SELECT {row} AS r FROM {source}{tail}) AS `{alias}_rows`", "r"
            joined = f"CONCAT('[', GROUP_CONCAT({row} SEPARATOR ','), ']')"
            # NULL is a text above max_allowed_packet, not an empty list.
            return f"(SELECT IF(COUNT(*) = 0, '[]', {joined}) FROM {source})"
        finally:
            self._scopes.pop()
            self._froms.pop()

    def visit_RelationalStatement(self, node: RelationalStatement) -> str:
        plan = node.plan
        prefix = self._with_ctes(node.ctes)
        alias = self.new_alias()
        real = real_table(plan.table)
        self._scopes.append({plan.table: alias, real: alias})
        self._froms.append({alias: plan.table})
        try:
            columns = [self.visit(c) for _, c in plan.columns]
            columns += [self._child(link, child, alias) for _, link, child in plan.children]
            self._check_cte_name(real)
            text = f"SELECT {', '.join(columns)} FROM {self.table_name(real)} AS "
            text += self.quote(alias)
            if plan.where is not None:
                text += f" WHERE {self.visit(plan.where)}"
            return prefix + text + self._tail(plan)[1]
        finally:
            self._scopes.pop()
            self._froms.pop()
