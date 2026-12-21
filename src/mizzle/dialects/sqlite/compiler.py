"""SQLite SQL generation."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, cast, final, override

from mizzle.core.compiler import Compiler
from mizzle.core.errors import QueryError
from mizzle.core.query.returning import Returning
from mizzle.core.schema.column import MISSING, NOW, ColumnBase
from mizzle.core.sql.alias import TableAlias, real_table
from mizzle.core.sql.functions import column_of
from mizzle.core.sql.nodes import (
    AnyAll,
    BinaryOp,
    Cast,
    CteColumn,
    Cube,
    Func,
    GroupingSets,
    InList,
    Nullable,
    Over,
    Param,
    Placeholder,
    PostfixOp,
    Raw,
    Rollup,
)
from mizzle.dialects.sqlite.types import custom

if TYPE_CHECKING:
    from mizzle.core.query.insert import Insert, OnConflict
    from mizzle.core.query.relational import LoadPlan, RelationalStatement
    from mizzle.core.query.select import CompoundBase, Cte, SelectBase, Slot
    from mizzle.core.query.update import Delete
    from mizzle.core.schema.relations import Link
    from mizzle.core.schema.table import Table
    from mizzle.core.sql.nodes import Node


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
    return encode_json(value)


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


@final
class SQLiteCompiler(Compiler):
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
            column = column_of(node.args[0])
            value, divisor = (self.operand_of(a) for a in node.args)
            if column and column.accepts and all(issubclass(t, int) for t in column.accepts):
                return f"({value} % {divisor})"
            return (
                f"CASE WHEN typeof({value}) = 'integer' AND typeof({divisor}) = 'integer' "
                f"THEN {value} % {divisor} ELSE mod({value}, {divisor}) END"
            )
        if node.name == "random" and not node.args:
            # SQLite returns a 64-bit integer. Keep 53 bits for a float in [0, 1).
            return "((random() & 9007199254740991) / 9007199254740992.0)"
        if node.name == "starts_with":
            text, prefix = (self.operand_of(a) for a in node.args)
            return f"(substr({text}, 1, length({prefix})) = {prefix})"
        if node.name == "concat":
            # Also works before SQLite 3.44, including NULL arguments.
            parts = [f"coalesce(CAST({self.scalar(a)} AS TEXT), '')" for a in node.args]
            return "(" + " || ".join(parts) + ")"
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
        return super().visit_Func(node)

    @override
    def value(self, column: ColumnBase, value: object) -> str:
        # SQLite affinity alone permits text in numeric and boolean columns.
        if isinstance(value, Placeholder):
            value = replace(value, column=column, validate_write=True)
        return super().value(column, value)

    @override
    def visit_InList(self, node: InList) -> str:
        if isinstance(node.values, tuple) and not node.values:
            # SQLite resolves TRUE and FALSE as column names when present.
            return "1" if node.negate else "0"
        if _json_lookup(node.item) and isinstance(node.values, tuple):
            # -> returns minified JSON, so minify the encoded values too.
            values = tuple(Func("json", (v,)) for v in node.values)
            if not all(_json_text(v) for v in node.values):
                item = _json_number(self.operand_of(node.item))
                inner = ", ".join(_json_number(self.visit(v)) for v in values)
                return f"{item} {'NOT IN' if node.negate else 'IN'} ({inner})"
            node = replace(node, values=values)
        return super().visit_InList(node)

    @override
    def visit_BinaryOp(self, node: BinaryOp) -> str:
        if isinstance(node.right, AnyAll):
            value = cast("AnyAll[object]", node.right).value
            if isinstance(value, Placeholder) and value.in_list:
                # Bind a list as a single JSON parameter. json_each also handles [].
                column = column_of(node.left)
                if column is None or column.accepts == (bytes,):
                    raise QueryError("SQLite list placeholders need a non-blob column")
                array = column.array_column()
                # Older json_each versions round some binary64 values. Carry each
                # scalar as JSON text for Python to parse, preserving mixed types
                # in custom columns as well as the exact value of REALs.
                exact = column.sql_type == "real" or isinstance(column, custom)

                def encode(items: object) -> str:
                    if not isinstance(items, list | tuple):
                        raise QueryError("expected a list or tuple for in_()")
                    entries = cast(Sequence[object], items)
                    for entry in entries:
                        column.validate(entry)
                    values = [column.encode(v) for v in entries]
                    if exact:
                        return encode_json([_list_scalar(v) for v in values])
                    return encode_json(values)

                array.encoder = encode
                op = "IN" if node.op == "=" else "NOT IN"
                arg = self.visit(replace(value, column=array))
                item = "__mizzle_list_scalar(value)" if exact else "value"
                return f"{self.operand_of(node.left)} {op} (SELECT {item} FROM json_each({arg}))"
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
        if _json_lookup(node.left) and isinstance(node.right, Param | Placeholder):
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
    def compound_arm(self, query: SelectBase | CompoundBase) -> str:
        return f"SELECT * FROM ({self.visit(query)})"

    @override
    def visit_CompoundBase(self, node: CompoundBase) -> str:
        if node.op in ("EXCEPT ALL", "INTERSECT ALL"):
            raise QueryError(f"SQLite does not support {node.op}")
        if node.offset_ is not None and node.limit_ is None:
            node = replace(node, limit_=-1)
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
        return super()._select_body(node)

    def _tail(self, plan: LoadPlan) -> str:
        text = ""
        if plan.order_by:
            text += " ORDER BY " + ", ".join(self.visit(o) for o in plan.order_by)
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
