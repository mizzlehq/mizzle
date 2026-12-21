"""Shared machinery for executable statements."""

from __future__ import annotations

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
from mizzle.core.sql.functions import CaseBase, column_of, is_text, sql_type_of
from mizzle.core.sql.nodes import (
    Between,
    BinaryOp,
    BoolOp,
    Cast,
    CteColumn,
    Exists,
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


# The converters below change only what SQLite returns: PostgreSQL's driver already gives the
# Python type of each kind.
def _utc(value: object) -> object:
    return datetime.fromisoformat(value).replace(tzinfo=UTC) if isinstance(value, str) else value


def _decimal(value: object) -> object:
    # SQLite computes numeric results as REAL.
    return Decimal(repr(value)) if isinstance(value, int | float) else value


_CONVERTERS: dict[str, Converter] = {
    "bool": bool,
    "numeric": _decimal,
    "date": lambda v: date.fromisoformat(v) if isinstance(v, str) else v,
    "timestamp": lambda v: datetime.fromisoformat(v) if isinstance(v, str) else v,
    "timestamptz": _utc,
    # SQLite computes intervals in microseconds.
    "interval": lambda v: timedelta(microseconds=v) if isinstance(v, int) else v,
}

STAMPS = ("date", "timestamp", "timestamptz")  # a mix of them has the last one's type
_NUMBERS = ("int", "numeric", "float")  # likewise
_KINDS = {
    **dict.fromkeys(("smallint", "integer", "bigint"), "int"),
    **dict.fromkeys(("smallserial", "serial", "bigserial"), "int"),
    **dict.fromkeys(("real", "double precision"), "float"),
    **dict.fromkeys(("text", "varchar", "char"), "text"),
    **dict.fromkeys(("json", "jsonb", "json text"), "json"),
    **{name: name for name in ("numeric", "interval", *STAMPS)},
    "boolean": "bool",
}


def _kind(sql_type: str | None) -> str | None:
    return _KINDS.get(sql_type.partition("(")[0]) if sql_type is not None else None


def _common_kind(nodes: Sequence[Node | None]) -> str | None:
    """The kind of a CASE, COALESCE or arithmetic over ``nodes``; NULLs do not count."""
    typed = [n for n in nodes if n is not None and not (isinstance(n, Param) and n.value is None)]
    kinds = {value_kind(n) for n in typed}
    known = kinds - {None}
    for family in (_NUMBERS, STAMPS):
        if known and known <= set(family):
            # An unknown number may be a float, which makes the result one.
            unsure = family is _NUMBERS and None in kinds
            return None if unsure else max(known, key=lambda k: family.index(k or ""))
    return known.pop() if len(known) == 1 else None


def value_kind(node: Node) -> str | None:
    """The type of ``node``: a value of ``_KINDS``, or None when it is not certain."""
    while isinstance(node, Nullable | Over | CteColumn):
        if isinstance(node, CteColumn):
            source = node.cte.source_expression(node.name)
            if source is None:
                return None
            node = source
        else:
            node = node.expr if isinstance(node, Nullable) else node.func
    if isinstance(node, PostfixOp):
        node = cast("PostfixOp[object]", node)
        return "json" if node.op in ("->", "#>") else "text" if is_text(node) else None
    column = node.column if isinstance(node, Param | Placeholder) else column_of(node)
    if column is not None:
        return None if column.enum is not None else _kind(column.sql_type)
    if isinstance(node, BinaryOp | Between | BoolOp | Exists | InList | Not | Postfix):
        return "bool"
    match node:
        case Param():
            return "json" if isinstance(node.value, dict | list) else _kind(sql_type_of(node.value))
        case Cast():
            return _kind(node.type)
        case CaseBase():
            return _common_kind([*(value for _, value in node.whens), node.default])
        case Operation():
            return _operation_kind(node)
        case Func() if not node.opaque:
            return _func_kind(node)
        case Fragment(parts=("CURRENT_TIMESTAMP",)):
            return "timestamptz"
        case Fragment(parts=("CURRENT_DATE",)):
            return "date"
        case _:
            return _subquery_kind(node)


def _subquery_kind(node: Node) -> str | None:
    from mizzle.core.query.select import CompoundBase, SelectBase  # import cycle at module level

    while isinstance(node, CompoundBase):
        node = node.left
    if not isinstance(node, SelectBase):
        return None
    projection = node.projection
    slots = tuple(projection.values()) if isinstance(projection, dict) else node.slots()
    return value_kind(slots[0]) if len(slots) == 1 and isinstance(slots[0], Node) else None


def _operation_kind(node: Operation) -> str | None:
    if node.op == "||":
        return "text"
    left, right = value_kind(node.left), value_kind(node.right)
    if left in STAMPS and right in STAMPS and node.op == "-":
        return "int" if left == right == "date" else "interval"
    if "interval" in (left, right) and node.op in ("+", "-"):
        other = right if left == "interval" else left
        if other in STAMPS:
            return "timestamptz" if other == "timestamptz" else "timestamp"
        return other if other == "interval" else None
    kind = _common_kind((node.left, node.right))
    return kind if kind in _NUMBERS else None


def _func_kind(node: Func) -> str | None:
    match node.name:
        case "bool_and" | "every" | "bool_or" | "starts_with":
            return "bool"
        case "now":
            return "timestamptz"
        case "count" | "length" | "strpos" | "row_number" | "rank" | "dense_rank" | "ntile":
            return "int"
        case "random":
            return "float"
        case "nullif":
            return value_kind(node.args[0])
        case "round" | "avg" if node.args:
            if node.name == "round" and len(node.args) == 2:
                return "numeric"
            kind = value_kind(node.args[0])
            # avg of an integer or numeric is numeric; of a float, a float.
            return "numeric" if (kind, node.name) == ("int", "avg") else _round_kind(kind)
        case "abs" | "mod" | "sum":
            return _common_kind(node.args)
        case _:
            if node.keeps_type:
                return _common_kind(node.args)
            return "text" if is_text(node) else None


def _round_kind(kind: str | None) -> str | None:
    return "float" if kind == "int" else kind if kind in _NUMBERS else None


def _expression_converter(node: Node) -> Converter | None:
    # Some drivers return integers and ISO strings for typed expressions.
    column = column_of(node)
    return column.decoder if column is not None else _CONVERTERS.get(value_kind(node) or "")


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
