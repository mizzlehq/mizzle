"""SQLite SQL generation."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, cast, final, override

from mizzle.core.compiler import Compiler
from mizzle.core.errors import QueryError
from mizzle.core.query.returning import Returning
from mizzle.core.schema.column import MISSING, ColumnBase
from mizzle.core.sql.alias import real_table
from mizzle.core.sql.functions import column_of
from mizzle.core.sql.nodes import AnyAll, BinaryOp, InList, Placeholder

if TYPE_CHECKING:
    from mizzle.core.query.insert import OnConflict
    from mizzle.core.query.relational import LoadPlan, RelationalStatement
    from mizzle.core.query.select import CompoundBase, Cte, SelectBase
    from mizzle.core.query.update import Delete
    from mizzle.core.schema.relations import Link
    from mizzle.core.schema.table import Table


def encode_json(value: object) -> str:
    try:
        return json.dumps(value, allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        raise QueryError("value cannot be stored as SQLite JSON") from None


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

                def encode(items: object) -> str:
                    if not isinstance(items, list | tuple):
                        raise QueryError("expected a list or tuple for in_()")
                    entries = cast(Sequence[object], items)
                    for entry in entries:
                        column.validate(entry)
                    return encode_json([column.encode(v) for v in entries])

                array.encoder = encode
                op = "IN" if node.op == "=" else "NOT IN"
                arg = self.visit(replace(value, column=array))
                return f"{self.operand_of(node.left)} {op} (SELECT value FROM json_each({arg}))"
            raise QueryError("SQLite does not support ANY or ALL comparisons")
        if isinstance(node.left, AnyAll) or node.op in ("ILIKE", "NOT ILIKE"):
            raise QueryError("SQLite does not support ANY, ALL or ILIKE")
        return super().visit_BinaryOp(node)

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
                if column.accepts == (bytes,):
                    ref = f"CASE WHEN {ref} IS NOT NULL THEN hex({ref}) END"
                elif column.sql_type == "real":
                    # SQLite JSON normally rounds REAL values to 15 significant digits.
                    ref = (
                        f"CASE WHEN typeof({ref}) = 'real' THEN printf('%!.17g', {ref}) "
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
