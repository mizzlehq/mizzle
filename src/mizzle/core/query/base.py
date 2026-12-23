"""Shared machinery for executable statements."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Protocol, cast, overload

from mizzle.core.compiler import CompiledQuery
from mizzle.core.errors import QueryError
from mizzle.core.naming import Casing
from mizzle.core.schema.column import ColumnBase
from mizzle.core.schema.table import Table
from mizzle.core.sql.functions import (
    CaseBase,
    column_of,
    declared,
    declared_datetime,
    is_text,
    sql_type_of,
    type_args,
)
from mizzle.core.sql.nodes import (
    Between,
    BinaryOp,
    BoolOp,
    Cast,
    CteColumn,
    Exists,
    ExprBase,
    Fragment,
    Func,
    InList,
    Node,
    Not,
    Nullable,
    Operation,
    Over,
    Param,
    Placeholder,
    Postfix,
    PostfixOp,
    Raw,
)


class Row(Protocol):
    """A result row (asyncpg Record, tuple...): positional access, slices and iteration."""

    @overload
    def __getitem__(self, index: int, /) -> object: ...
    @overload
    def __getitem__(self, index: slice, /) -> Sequence[object]: ...
    def __iter__(self) -> Iterator[object]: ...
    def __len__(self) -> int: ...


def evolve[N: Node](node: N, **changes: object) -> N:
    """``dataclasses.replace`` for builder nodes, without re-running ``__init__``.

    Builders copy themselves on every chained call, so this is on the hot path. The nodes
    are frozen dataclasses without ``__post_init__``; field names are still checked.
    """
    fields = node.__dict__
    if not changes.keys() <= fields.keys():
        raise TypeError(
            f"{type(node).__name__} has no field {sorted(changes.keys() - fields.keys())}"
        )
    new = object.__new__(type(node))
    new.__dict__.update(fields)
    new.__dict__.update(changes)
    return new


class Runner(Protocol):
    """What a statement needs to run: a compiler and a connection. ``Session`` implements it."""

    @property
    def casing(self) -> Casing | None: ...
    def compile(self, node: Node) -> CompiledQuery: ...
    def fetch(self, query: CompiledQuery, *, read_only: bool = False) -> Awaitable[list[Row]]:
        """``read_only=True`` marks a read that may go to a read replica, unless the
        query takes row locks (``query.locking``)."""
        ...

    def run(self, query: CompiledQuery) -> Awaitable[int]: ...
    def stream(
        self, query: CompiledQuery, batch_size: int, *, read_only: bool = False
    ) -> AsyncGenerator[list[Row]]:
        """Rows in batches of ``batch_size`` from a server-side cursor."""
        ...


@dataclass(frozen=True, eq=False)
class Executable[R](Node, ABC):
    """A statement that can be awaited, compiled with ``to_sql()``, or prepared."""

    runner: Runner = field(repr=False)

    @abstractmethod
    async def run_compiled(self, compiled: CompiledQuery) -> R: ...

    def to_sql(self) -> tuple[str, tuple[object, ...]]:
        compiled = self.runner.compile(self)
        return compiled.sql, compiled.params

    def prepare(self) -> Prepared[R]:
        """Compile once; run many times with ``await prepared.execute(name=value)``."""
        return Prepared(self, self.runner.compile(self))

    def _compile_for_run(self) -> CompiledQuery:
        compiled = self.runner.compile(self)
        if compiled.has_placeholders:
            raise QueryError(
                "query uses placeholder(); call .prepare() and pass values to execute()"
            )
        return compiled

    async def execute(self) -> R:
        return await self.run_compiled(self._compile_for_run())

    def __await__(self) -> Generator[object, None, R]:
        # Straight to run_compiled: every coroutine layer is re-entered on each I/O wait.
        return self.run_compiled(self._compile_for_run()).__await__()


@dataclass(frozen=True)
class Prepared[R]:
    query: Executable[R]
    compiled: CompiledQuery

    async def execute(self, **values: object) -> R:
        compiled = self.compiled
        if compiled.dynamic:  # an .on_update(fn) hook must run on every execution
            compiled = self.query.runner.compile(self.query)
        return await self.query.run_compiled(compiled.bind(values))


type Converter = Callable[[object], object]


# The converters below change only what SQLite and MySQL return: PostgreSQL's driver already
# gives the Python type of each kind.
def _utc(value: object) -> object:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if isinstance(value, datetime) and value.tzinfo is None:  # MySQL's session is in UTC
        return value.replace(tzinfo=UTC)
    return value


def _date(value: object) -> object:
    if not isinstance(value, str):
        return value
    try:
        return date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value)
    except ValueError:  # from a part whose type is not known, see unsure_date()
        return value


def _decimal(value: object) -> object:
    # SQLite computes numeric results as REAL.
    return Decimal(repr(value)) if isinstance(value, int | float) else value


_CONVERTERS: dict[str, Converter] = {
    "bool": bool,
    "numeric": _decimal,
    "float": lambda v: float(v) if isinstance(v, int) else v,  # greatest(integer, real)
    "date": _date,
    "timestamp": lambda v: datetime.fromisoformat(v) if isinstance(v, str) else v,
    "timestamptz": _utc,
    # SQLite and MySQL compute intervals in microseconds.
    "interval": lambda v: timedelta(microseconds=int(v)) if isinstance(v, int | Decimal) else v,
}

STAMPS = ("date", "timestamp", "timestamptz")  # a mix of them has the last one's type
NUMBERS = ("int", "numeric", "float")  # likewise
_KINDS = {
    **dict.fromkeys(("smallint", "integer", "bigint"), "int"),
    **dict.fromkeys(("smallserial", "serial", "bigserial"), "int"),
    **dict.fromkeys(("real", "double precision"), "float"),
    **dict.fromkeys(("text", "varchar", "char", "mediumtext", "longtext"), "text"),
    **dict.fromkeys(("json", "jsonb", "json text"), "json"),
    **{name: name for name in ("numeric", "interval", *STAMPS)},
    "boolean": "bool",
}


_AT_TIME_ZONE = {"date": "timestamp", "timestamptz": "timestamp", "timestamp": "timestamptz"}


def _kind(sql_type: str | None) -> str | None:
    if sql_type is None or sql_type.endswith("]"):  # numeric(5, 2)[] is not a number
        return None
    return _KINDS.get(sql_type.partition("(")[0])


def column_kind(column: ColumnBase) -> str | None:
    return None if column.enum is not None else _kind(column.sql_type)


def _is_null(node: Node) -> bool:
    if isinstance(node, Raw):
        return len(node.parts) == 1 and str(node.parts[0]).strip().upper() == "NULL"
    return isinstance(node, Param) and node.value is None


def common_kind(nodes: Sequence[Node | None]) -> str | None:
    """The kind of a CASE, COALESCE or arithmetic over ``nodes``; NULLs do not count."""
    typed = [n for n in nodes if n is not None and not _is_null(n)]
    kinds = {value_kind(n) for n in typed}
    known = kinds - {None}
    for family in (NUMBERS, STAMPS):
        if known and known <= set(family):
            kind = max(known, key=lambda k: family.index(k or ""))
            if family is NUMBERS:  # an unknown number may be a float, which makes it one
                return None if kind != "float" and None in kinds else kind
            # Next to an unknown expression a date stays a date: without a kind, SQLite
            # compared it as text and PostgreSQL's driver dropped the time of a datetime.
            unknown = (n for n in typed if value_kind(n) is None)
            timed = kind == "date" and any(map(declared_datetime, unknown))
            return "timestamp" if timed else kind
    return known.pop() if len(known) == 1 else None


def unsure_date(node: Node | None) -> bool:
    """Whether ``node`` has the kind "date", but a part whose type is not known (raw SQL, a
    ``custom()`` column) can make it a timestamp."""
    if node is None or value_kind(node) != "date":
        return False
    while isinstance(node, Nullable | Over | CteColumn):
        if isinstance(node, CteColumn):
            source = node.cte.source_expression(node.name)
            if source is None:
                return False
            node = source
        else:
            node = node.expr if isinstance(node, Nullable) else node.func
    match node:
        case CaseBase():
            parts = [*(value for _, value in node.whens), node.default]
        case Func(keeps_type=True):
            parts = list(type_args(node))
        case Operation():  # with a number of days
            return unsure_date(node.left) or unsure_date(node.right)
        case _:
            outputs = output_types(node)
            return len(outputs) == 1 and outputs[0] is not node and unsure_date(outputs[0])
    typed = [p for p in parts if p is not None and not _is_null(p)]
    return any(value_kind(p) is None or unsure_date(p) for p in typed)


def value_kind(node: Node) -> str | None:
    """The type of ``node``: a value of ``_KINDS``, or None when it is not certain."""
    while isinstance(node, Nullable | Over | CteColumn):
        if isinstance(node, CteColumn):
            source = node.cte.source_expression(node.name)
            if source is None:
                return "float" if node.type_ is float else None
            node = source
        else:
            node = node.expr if isinstance(node, Nullable) else node.func
    if isinstance(node, Operation | CaseBase | Func):
        kind = _computed_kind(node) or ("float" if declared(node, float) else None)
        return kind or ("numeric" if declared(node, Decimal) else None)
    if isinstance(node, PostfixOp):
        node = cast("PostfixOp[object]", node)
        if node.op == "AT TIME ZONE":
            kind = value_kind(node.item)
            return _AT_TIME_ZONE.get(kind or "")
        return "json" if node.op in ("->", "#>") else "text" if is_text(node) else None
    column = node.column if isinstance(node, Param | Placeholder) else column_of(node)
    if column is not None:
        return column_kind(column)
    if isinstance(node, BinaryOp | Between | BoolOp | Exists | InList | Not | Postfix):
        return "bool"
    match node:
        case Param():
            return "json" if isinstance(node.value, dict | list) else _kind(sql_type_of(node.value))
        case Cast():
            return _kind(node.type)
        case Fragment(parts=("CURRENT_TIMESTAMP",)):
            return "timestamptz"
        case Fragment(parts=("CURRENT_DATE",)):
            return "date"
        case _:
            outputs = output_types(node)
            return value_kind(outputs[0]) if len(outputs) == 1 else None


def _computed_kind(node: Operation | CaseBase | Func) -> str | None:
    """The kind, kept on the node: nested expressions ask for it at every level."""
    todo = [node]
    # The start of a long sum first, each term is one level deeper.
    while isinstance(last := todo[-1], Operation) and isinstance(last.left, Operation):
        if "_kind" in last.left.__dict__:
            break
        todo.append(last.left)
    for item in reversed(todo):
        cache: dict[str, object] = item.__dict__
        if "_kind" in cache:
            continue
        if isinstance(item, Operation):
            cache["_kind"] = _operation_kind(item)
        elif isinstance(item, CaseBase):
            cache["_kind"] = common_kind([*(value for _, value in item.whens), item.default])
        else:
            cache["_kind"] = None if item.opaque else _func_kind(item)
    return cast("str | None", node.__dict__["_kind"])


def output_rows(query: Node) -> list[list[ExprBase]]:
    """The output columns of each SELECT of a UNION..., or of the one ``query`` is."""
    from mizzle.core.query.select import CompoundBase, SelectBase  # import cycle at module level

    rows: list[list[ExprBase]] = []
    stack = [query]
    while stack:
        part = stack.pop()
        if isinstance(part, CompoundBase):
            stack += (part.right, part.left)
        elif isinstance(part, SelectBase):
            rows.append(
                [
                    column
                    for slot in part.slots()
                    for column in (
                        slot.__table__.columns.values() if isinstance(slot, type) else (slot,)
                    )
                ]
            )
    return rows


def output_types(query: Node) -> list[ExprBase]:
    """An expression with the type of each output column of ``query``."""
    rows = output_rows(query)
    return rows[0] if len(rows) == 1 else [_union_type(c) for c in zip(*rows, strict=False)]


def _union_type(nodes: Sequence[ExprBase]) -> ExprBase:
    kinds = {value_kind(node) for node in nodes}
    if len(kinds) == 1 or (None in kinds and common_kind(nodes) is None):
        return nodes[0]
    # PostgreSQL finds the type of a UNION as that of a CASE.
    return CaseBase(tuple((node, node) for node in nodes), None)


def _operation_kind(node: Operation) -> str | None:
    if node.op == "||":
        return "text"
    left, right = value_kind(node.left), value_kind(node.right)
    if left in STAMPS and right in STAMPS and node.op == "-":
        if left == right == "date":
            return None if unsure_date(node.left) or unsure_date(node.right) else "int"
        return "interval"
    if "interval" in (left, right) and node.op in ("+", "-"):
        other = right if left == "interval" else left
        if other in STAMPS:
            return "timestamptz" if other == "timestamptz" else "timestamp"
        return other if other == "interval" else None
    if (left, right, node.op) in (("date", "int", "+"), ("date", "int", "-"), ("int", "date", "+")):
        return "date"
    kind = common_kind((node.left, node.right))
    return kind if kind in NUMBERS else None


def _func_kind(node: Func) -> str | None:
    match node.name:
        case "bool_and" | "every" | "bool_or" | "starts_with":
            return "bool"
        case "now" | "to_timestamp":
            return "timestamptz"
        case "to_date":
            return "date"
        case "count" | "length" | "strpos" | "row_number" | "rank" | "dense_rank" | "ntile":
            return "int"
        case "random" | "percent_rank" | "cume_dist":
            return "float"
        case "log":
            return "numeric"
        case name if name in _JSON_DOCUMENTS:
            return "json"
        case "avg":  # of an integer or numeric it is numeric; of a float, a float
            kind = common_kind(node.args)
            return "numeric" if kind == "int" else kind
        case "round" if len(node.args) == 2:
            return "numeric"
        case "round" | "ceil" | "floor" | "sign" | "sqrt" | "exp" | "ln" | "power":
            kind = common_kind(node.args)
            return "float" if kind == "int" else kind if kind in NUMBERS else None
        case "abs" | "mod" | "sum":
            return common_kind(node.args)
        case "date_trunc" if (kind := common_kind(type_args(node)[-1:])) in STAMPS:
            return "timestamptz" if kind == "date" else kind
        case "array_agg" | "array_append" | "array_remove" | "array_cat" | "unnest" | "date_trunc":
            column = column_of(node)
            return None if column is None else column_kind(column)
        case _:
            if node.keeps_type:
                return common_kind(type_args(node))
            return "text" if is_text(node) else None


_JSON_DOCUMENTS = frozenset(
    ("json_agg", "jsonb_agg", "json_object_agg", "jsonb_build_object", "jsonb_build_array")
)


def _json_document(node: Node) -> bool:
    """Whether ``node`` is a JSON list or object, never a JSON string."""
    while isinstance(node, Nullable | Over):
        node = node.expr if isinstance(node, Nullable) else node.func
    if isinstance(node, Param):  # coalesce(jsonb_agg(...), [])
        return isinstance(node.value, list | dict)
    if not isinstance(node, Func) or node.opaque:
        return False
    return node.name in _JSON_DOCUMENTS or (
        node.keeps_type and bool(args := type_args(node)) and all(map(_json_document, args))
    )


def _loaded(value: object) -> object:
    # MySQL's driver returns the text of a JSON value.
    return cast(object, json.loads(value)) if isinstance(value, str) else value


def _expression_converter(node: Node) -> Converter | None:
    column = column_of(node)
    if column is not node and unsure_date(node):  # the date column's would refuse a time
        return _CONVERTERS["date"]
    if column is not None and (column is node or column.decoder is not None):
        return column.decoder
    if _json_document(node):
        return _loaded
    # Some drivers return integers and ISO strings for typed expressions.
    kind = value_kind(node)
    if kind is None:  # func[T]("name"): the type the user gave
        declared_kinds = (("bool", bool), ("timestamp", datetime), ("date", date))
        kind = next((k for k, t in declared_kinds if declared(node, t)), None)
    return _CONVERTERS.get(kind or "")


def value_decoder(index: int, node: Node) -> Callable[[Row], object]:
    convert = _expression_converter(node)
    if convert is None:
        return lambda row: row[index]

    def decode(row: Row) -> object:
        value = row[index]
        return None if value is None else convert(value)

    return decode


def column_decoder(column: ColumnBase) -> Converter | None:
    return column.decoder


def row_decoder[T: Table](
    table: type[T],
    columns: Sequence[tuple[str, ColumnBase]],
    start: int = 0,
    converter: Callable[[ColumnBase], Converter | None] = column_decoder,
) -> Callable[[Row], T]:
    """Build a function that turns ``row[start:start + len(columns)]`` into a ``table``
    row. Work that is the same for every row (names, converters) happens once, here.

    ``converter(column)`` gives the function applied to the column's non-NULL values, or
    None to keep them as they are."""
    key = (table, tuple(columns), start, converter)
    if (cached := _ROW_DECODERS.get(key)) is not None:
        return cast(Callable[[Row], T], cached)
    # Generated once per table and column list: a dict display with fixed positions is ~2x
    # faster per row than dict(zip(...)) plus a converter loop. Only repr()'d names,
    # integers and our own converters go into the code.
    env: dict[str, object] = {"new": object.__new__, "table": table}
    lines: list[str] = []
    items: list[str] = []
    for i, (name, col) in enumerate(columns, start):
        if (convert := converter(col)) is None:
            items.append(f"{name!r}: v[{i}]")
        else:
            env[f"c{i}"] = convert
            lines.append(f"    x{i} = v[{i}]")
            items.append(f"{name!r}: None if x{i} is None else c{i}(x{i})")
    source = (
        "def decode(v):\n"
        + "".join(f"{line}\n" for line in lines)
        + "    obj = new(table)\n"
        + f"    obj.__dict__ = {{{', '.join(items)}}}\n"
        + "    return obj\n"
    )
    exec(source, env)
    decode = _ROW_DECODERS[key] = cast(Callable[[Row], Table], env["decode"])
    return cast(Callable[[Row], T], decode)


# ponytail: never evicted; one entry per table and selected column list (a few per query
# shape), fine unless queries are built from unbounded column lists.
_ROW_DECODERS: dict[
    tuple[type[Table], tuple[tuple[str, ColumnBase], ...], int, object], Callable[[Row], Table]
] = {}


def table_columns(table: type[Table]) -> tuple[tuple[str, ColumnBase], ...]:
    return tuple(table.__table__.columns.items())


# ponytail: never evicted; one small entry per table class, fine unless classes are
# generated without bound.
_TABLE_DECODERS: dict[type[Table], Callable[[Row], Table]] = {}


def table_decoder[T: Table](table: type[T]) -> Callable[[Row], T]:
    """The decoder for rows holding exactly ``table``'s columns, built once per table."""
    decode = _TABLE_DECODERS.get(table)
    if decode is None:
        decode = _TABLE_DECODERS[table] = row_decoder(table, table_columns(table))
    return cast(Callable[[Row], T], decode)
