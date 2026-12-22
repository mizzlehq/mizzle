"""Allow-listed, generated DDL for Studio's structure editor.

The browser never sends SQL. It sends a small operation (create/drop table, add/alter/drop
column) as JSON; this module turns it into mizzle migration ``Step`` objects, which the
dialect validates and renders. Identifiers must be simple names, column types and default
expressions are checked against conservative allow-lists, and every name is quoted. An
operation that is not on the list, or carries a value that does not fit, is rejected before
any SQL is generated. ``--read-only`` refuses to apply the result.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Collection, Mapping
from typing import Literal, cast

from mizzle.core.errors import SchemaError
from mizzle.core.schema.types import check_length, numeric_modifier, temporal_precision
from mizzle.core.snapshot import ColumnSnap, PrimaryKeySnap, TableSnap
from mizzle.core.steps import (
    AddColumn,
    AddPrimaryKey,
    AlterColumnDefault,
    AlterColumnNullability,
    AlterColumnType,
    CreateTable,
    DropColumn,
    DropTable,
    Step,
)
from mizzle.dialects.base import Dialect
from mizzle.studio import mysql

type Operation = Literal["create_table", "drop_table", "add_column", "alter_column", "drop_column"]

_OPERATIONS: tuple[Operation, ...] = (
    "create_table",
    "drop_table",
    "add_column",
    "alter_column",
    "drop_column",
)

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}\Z")

# A PostgreSQL type, built from the shapes PostgreSQL accepts and nothing else: never trailing
# words, so ``int references victim on delete cascade`` (SF1) and ``int unique``, ``collate``,
# ``default``, ``not null`` and the like are rejected. A quoted name is a single identifier
# to PostgreSQL, whatever it contains, so it cannot smuggle a clause in.
_NAME = r'(?:[A-Za-z_][A-Za-z0-9_]*|"(?:[^"]|"")+")'
_MODIFIER = r"(?:\s*\(\s*[0-9]+\s*(?:,\s*[0-9]+\s*)?\))"
_PRECISION = r"(?:\s*\(\s*[0-9]+\s*\))"
_INTERVAL_FIELDS = (
    r"(?:year\s+to\s+month|day\s+to\s+(?:hour|minute|second)|hour\s+to\s+(?:minute|second)"
    r"|minute\s+to\s+second|year|month|day|hour|minute|second)"
)
_TYPE_SHAPE = (
    r"(?:(?:timestamp|time)"
    rf"{_PRECISION}?(?:\s+with(?:out)?\s+time\s+zone)?"
    rf"|interval(?:{_PRECISION}|\s+{_INTERVAL_FIELDS}{_PRECISION}?)?"
    rf"|(?:double\s+precision|(?:character|char|bit)\s+varying){_MODIFIER}?"
    r"|(?:numeric|decimal)\s*\(\s*[0-9]+\s*,\s*-[0-9]+\s*\)"
    rf"|{_NAME}(?:\.{_NAME})?{_MODIFIER}?)"
    r"(?:\[[0-9]*\])*"
)
_TYPE = re.compile(rf"{_TYPE_SHAPE}\Z", re.IGNORECASE)

# A default expression: terms joined by + or -, each with an optional cast to an allowed type.
# A term is a literal, a known function or keyword, ``interval '...'`` or ``nextval('...')``.
# The operators need spaces around them, so ``1--1`` (a ``--`` comment) cannot be formed.
# No backslash: with ``standard_conforming_strings = off`` the server reads ``\'`` as an
# escaped quote, so a literal holding one could end somewhere this pattern did not (B74).
_STRING = r"'(?:[^'\\]|'')*'"
_TERM = (
    rf"(?:NULL|TRUE|FALSE|-?[0-9]+(?:\.[0-9]+)?|{_STRING}"
    r"|CURRENT_TIMESTAMP|CURRENT_DATE|CURRENT_TIME|CURRENT_USER|SESSION_USER"
    r"|(?:now|gen_random_uuid|uuid_generate_v4)\(\)"
    rf"|interval\s+{_STRING}|nextval\(\s*{_STRING}(?:::regclass)?\s*\))"
    rf"(?:::{_TYPE_SHAPE})?"
)
_DEFAULT = re.compile(rf"{_TERM}(?:\s+[-+]\s+{_TERM})*\Z", re.IGNORECASE)
# SQLite accepts unknown functions in CREATE TABLE but fails later on INSERT.
_SQLITE_TERM = (
    r"(?:NULL|TRUE|FALSE|-?[0-9]+(?:\.[0-9]+)?|'(?:[^']|'')*'|X'(?:[0-9A-F]{2})*'"
    r"|CURRENT_TIMESTAMP|CURRENT_DATE|CURRENT_TIME)"
)
_SQLITE_DEFAULT = re.compile(rf"{_SQLITE_TERM}(?:\s+[-+]\s+{_SQLITE_TERM})*", re.I | re.ASCII)

# The built-in types a COLLATE applies to (and arrays of them).
_COLLATABLE = re.compile(
    r"(?:pg_catalog\.)?(?:text|citext|name|varchar|bpchar|char|character)\b", re.IGNORECASE
)


def _str(data: Mapping[str, object], field: str) -> str:
    value = data.get(field)
    if not isinstance(value, str):
        raise SchemaError(f"{field} must be a string")
    return value


def _ident(data: Mapping[str, object], field: str) -> str:
    value = _str(data, field)
    if not _IDENT.fullmatch(value):
        raise SchemaError(f"{field} {value!r} is not a plain name")
    return value


def _schema(data: Mapping[str, object]) -> str:
    schema = data.get("schema", "public")
    if not isinstance(schema, str) or not _IDENT.fullmatch(schema):
        raise SchemaError("schema must be a plain name")
    return schema


def _type(data: Mapping[str, object], field: str = "type") -> str:
    value = _str(data, field)
    if len(value) > 100 or not _TYPE.fullmatch(value):
        raise SchemaError(f"unsupported column type {value!r}")
    # The server silently clamps excessive fractional precision. Validate the
    # unqualified built-ins here so the preview describes what will be stored.
    if match := re.match(r"([a-zA-Z\s]+)\(\s*(\d+)(?:\s*,\s*(-?\d+))?\s*\)", value):
        kind = " ".join(match[1].lower().split())
        size = int(match[2])
        scale = int(match[3]) if match[3] else None
        if kind in ("numeric", "decimal"):
            numeric_modifier(size, scale)
        elif kind in ("timestamp", "timestamptz", "time", "timetz", "interval") or kind.startswith(
            "interval "
        ):
            if scale is not None:
                raise SchemaError(f"{kind} takes one precision")
            temporal_precision(size)
        elif kind in (
            "varchar",
            "char",
            "character",
            "character varying",
            "char varying",
            "bit",
            "varbit",
            "bit varying",
        ):
            if scale is not None:
                raise SchemaError(f"{kind} takes one length")
            check_length(kind, size)
    return value


def _default(value: object, dialect: Dialect, kind: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise SchemaError("default must be a string or null")
    text = value.strip()
    if not text:
        return None
    if dialect.name == "mysql":
        return mysql.column_default(text, kind)
    if dialect.name == "sqlite":
        if not _SQLITE_DEFAULT.fullmatch(text):
            raise SchemaError(
                "Use a literal, NULL, CURRENT_DATE, CURRENT_TIME or CURRENT_TIMESTAMP as default"
            )
        return text
    if not _DEFAULT.fullmatch(text):
        raise SchemaError(
            "default must be a literal, a known function or NULL "
            "(a hand-written migration can set anything else)"
        )
    return text


def _bool(data: Mapping[str, object], field: str) -> bool:
    value = data.get(field, False)
    if not isinstance(value, bool):
        raise SchemaError(f"{field} must be true or false")
    return value


def _mapping(value: object, what: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise SchemaError(f"{what} must be an object")
    return cast(dict[str, object], value)


def _column_type(data: Mapping[str, object], dialect: Dialect) -> str:
    if dialect.name == "mysql":
        return mysql.column_type(_str(data, "type"))
    if dialect.name != "sqlite":
        return _type(data)
    from mizzle.dialects.sqlite.types import declared_type

    return declared_type(_str(data, "type"))


def _column(data: Mapping[str, object], dialect: Dialect) -> ColumnSnap:
    kind = _column_type(data, dialect)
    return ColumnSnap(
        name=_ident(data, "name"),
        type=kind,
        not_null=_bool(data, "not_null"),
        default=_default(data.get("default"), dialect, kind),
    )


def _columns(
    raw: object, table: str, dialect: Dialect
) -> tuple[dict[str, ColumnSnap], PrimaryKeySnap | None]:
    if not isinstance(raw, list) or not raw:
        raise SchemaError("columns must be a non-empty list")
    columns: dict[str, ColumnSnap] = {}
    primary: list[str] = []
    for item in cast(list[object], raw):
        data = _mapping(item, "column")
        column = _column(data, dialect)
        if column["name"] in columns:
            raise SchemaError(f"duplicate column {column['name']!r}")
        columns[column["name"]] = column
        if data.get("primary_key"):
            if dialect.name in ("sqlite", "mysql"):
                column["not_null"] = True
            primary.append(column["name"])
    pk = (
        PrimaryKeySnap(name=dialect.truncate_name(f"{table}_pkey"), columns=primary)
        if primary
        else None
    )
    return columns, pk


def build_steps(
    dialect: Dialect,
    data: Mapping[str, object],
    current: TableSnap | None = None,
    enums: Collection[str] = (),
    tables: Collection[TableSnap] = (),
) -> list[Step]:
    """Turn one operation into the migration steps that carry it out.

    ``current`` is the table's snapshot from the live database; operations that change an
    existing table need it (and raise if it is missing). ``enums`` are the enum types, as a
    column's type spells them.
    """
    operation = _str(data, "operation")
    if operation not in _OPERATIONS:
        raise SchemaError(f"unsupported operation {operation!r}")
    schema = _schema(data)
    if dialect.name == "sqlite" and (
        schema != "main" or str(data.get("name", "")).lower() == "__mizzle_migrations"
    ):
        raise SchemaError("SQLite Studio manages user tables in main")
    match operation:
        case "create_table":
            if current is not None:
                raise SchemaError(f"table {schema}.{_ident(data, 'name')} already exists")
            name = _ident(data, "name")
            columns, pk = _columns(data.get("columns"), name, dialect)
            return [
                CreateTable(
                    TableSnap(
                        schema=schema,
                        name=name,
                        columns=columns,
                        primary_key=pk,
                        uniques={},
                        checks={},
                        foreign_keys={},
                        indexes={},
                    )
                )
            ]
        case "drop_table":
            if current is None:
                raise SchemaError(f"table {schema}.{_ident(data, 'name')} does not exist")
            # The table that was checked, never a second name from the request (C8).
            return [DropTable(current["schema"], name=current["name"])]
        case _:
            table = _ident(data, "table")
            if current is None:
                raise SchemaError(f"table {schema}.{table} does not exist")
            changes = _change_column(operation, data, schema, table, current, dialect, enums)
            if dialect.name == "sqlite":
                from mizzle.dialects.sqlite.migrations import can_append

                if (
                    operation == "alter_column"
                    or len(changes) > 1
                    or any(
                        isinstance(step, AddColumn) and not can_append(step.column)
                        for step in changes
                    )
                ):
                    return _sqlite_rebuild(current, changes, tables)
            return changes


def _sqlite_rebuild(
    current: TableSnap, changes: list[Step], tables: Collection[TableSnap]
) -> list[Step]:
    from mizzle.core.steps import CreateIndex
    from mizzle.dialects.sqlite.migrations import Rebuild, occupied_names, temporary_name

    target = copy.deepcopy(current)
    for step in changes:
        if isinstance(step, AddColumn):
            target["columns"][step.column["name"]] = step.column
        elif isinstance(step, AddPrimaryKey):
            target["primary_key"] = step.primary_key
            for key in step.primary_key["columns"]:
                target["columns"][key]["not_null"] = True
        elif isinstance(step, AlterColumnType):
            target["columns"][step.column]["type"] = step.new_type
        elif isinstance(step, AlterColumnDefault):
            target["columns"][step.column]["default"] = step.default
        elif isinstance(step, AlterColumnNullability):
            if (pk := target["primary_key"]) and step.column in pk["columns"] and not step.not_null:
                raise SchemaError("a primary key cannot be nullable")
            target["columns"][step.column]["not_null"] = step.not_null
        else:
            raise SchemaError(f"unsupported SQLite change {step.describe()}")
    temporary = temporary_name(
        f"__mizzle_new_{target['name']}", occupied_names(tables or [current])
    )
    return [
        Rebuild(current, target, {}, temporary),
        *(CreateIndex("main", target["name"], idx) for idx in target["indexes"].values()),
    ]


def _change_column(
    operation: str,
    data: Mapping[str, object],
    schema: str,
    table: str,
    current: TableSnap,
    dialect: Dialect,
    enums: Collection[str],
) -> list[Step]:
    name = _ident(data, "name")
    before = current["columns"].get(name)
    match operation:
        case "add_column":
            if before is not None:
                raise SchemaError(f"column {table}.{name} already exists")
            raw = _mapping(data.get("column"), "column")
            column = _column(raw, dialect)
            if column["name"] != name:
                raise SchemaError("column.name must match name")
            if dialect.name == "mysql":
                return mysql.add_column(current, column, _bool(raw, "primary_key"))
            if not raw.get("primary_key"):
                return [AddColumn(schema, table, column)]
            # The Primary key box was ignored here (G16).
            if current["primary_key"] is not None:
                raise SchemaError(f"table {table} already has a primary key")
            pk = PrimaryKeySnap(name=dialect.truncate_name(f"{table}_pkey"), columns=[name])
            return [AddColumn(schema, table, column), AddPrimaryKey(schema, table, pk)]
        case "drop_column":
            if before is None:
                raise SchemaError(f"column {table}.{name} does not exist")
            if dialect.name == "mysql":
                return mysql.drop_column(current, name)
            return [DropColumn(schema, table, name)]
        case "alter_column":
            if before is None:
                raise SchemaError(f"column {table}.{name} does not exist")
            if dialect.name == "mysql":
                now = copy.deepcopy(before)
                if "type" in data:
                    now["type"] = _column_type(data, dialect)
                if "not_null" in data:
                    now["not_null"] = _bool(data, "not_null")
                if "default" in data:
                    now["default"] = _default(data["default"], dialect, now["type"])
                return mysql.change_column(current, before, now)
            steps: list[Step] = []
            old_default = before["default"]
            if "type" in data:
                new_type = _column_type(data, dialect)
                if new_type != before["type"]:
                    if old_default is not None:  # it may not cast: set again after (H21)
                        steps.append(AlterColumnDefault(schema, table, name, None))
                        old_default = None
                    collation = before.get("collation")
                    steps.append(
                        AlterColumnType(
                            schema,
                            table,
                            name,
                            before["type"],
                            new_type,
                            # (H22) no USING for a generated column; an enum casts via text.
                            generated="generated" in before,
                            # (H19) keep a COLLATE, unless the new type cannot have one.
                            collation=collation if _COLLATABLE.match(new_type) else None,
                            via_text=before["type"].removesuffix("[]") in enums,
                        )
                    )
            if "not_null" in data:
                not_null = _bool(data, "not_null")
                if not_null != before["not_null"]:
                    steps.append(AlterColumnNullability(schema, table, name, not_null))
            default = (
                _default(data.get("default"), dialect, "")
                if "default" in data
                else before["default"]
            )
            if default != old_default:
                steps.append(AlterColumnDefault(schema, table, name, default))
            if not steps:
                raise SchemaError("nothing to change")
            return steps
        case _:  # pragma: no cover - guarded by build_steps
            raise SchemaError(f"unsupported operation {operation!r}")


def statement_rows(dialect: Dialect, steps: list[Step]) -> list[dict[str, object]]:
    """Preview rows for the review screen: the SQL, what it does, and whether it loses data."""
    if dialect.name == "sqlite":
        return [
            {"sql": statement.sql, "description": step.describe(), "data_loss": step.data_loss}
            for step in steps
            for statement in dialect.render([step], qualify=True)
        ]
    return [
        {"sql": statement.sql, "description": step.describe(), "data_loss": step.data_loss}
        for step, statement in zip(steps, dialect.render(steps, qualify=True), strict=True)
    ]
