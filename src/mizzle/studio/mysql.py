"""What Studio's grid, SQL console and structure editor need for MySQL."""

from __future__ import annotations

import datetime
import json
import re
import struct
from collections.abc import Mapping, Sequence
from contextlib import aclosing
from decimal import Decimal, InvalidOperation
from typing import cast

from mizzle.core.errors import SchemaError
from mizzle.core.query.base import Row
from mizzle.core.snapshot import ColumnSnap, TableSnap
from mizzle.core.steps import Step
from mizzle.dialects.base import Connection
from mizzle.dialects.mysql.ddl import column_sql, default_text, quote
from mizzle.dialects.mysql.driver import MySQLConnection
from mizzle.dialects.mysql.introspect import has_collation
from mizzle.dialects.mysql.migrations import AlterTable, widens
from mizzle.dialects.mysql.text import first_token, skip, tokens

COLUMN_TYPES = (
    "SELECT TABLE_NAME AS `table`, COLUMN_NAME AS name, COLUMN_TYPE AS base "
    "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = IF(? = 'default', DATABASE(), ?)"
)
AUTO = " auto_increment"

_INTS = ("tinyint", "smallint", "mediumint", "int", "bigint", "year")
_BINARY = ("binary", "varbinary", "tinyblob", "blob", "mediumblob", "longblob")
_SHAPES = (
    *("geometry", "point", "linestring", "polygon", "multipoint", "multilinestring"),
    *("multipolygon", "geomcollection", "geometrycollection"),
)
_AS_TEXT = ("decimal", "date", "datetime", "timestamp", "time", "json")
_HEX = re.compile(r"\\x((?:[0-9a-fA-F]{2})*)")

# The only statements of a read-only console. None of them can end the READ ONLY transaction
# they run in, and MySQL refuses a write inside it.
_READS = re.compile(r"\(*\s*(SELECT|WITH|SHOW|DESCRIBE|DESC|EXPLAIN|TABLE|VALUES)\b", re.IGNORECASE)


def _kind(base: str) -> str:
    if base == "tinyint(1)":
        return "boolean"
    word = re.match(r"\w+", base)
    return word[0].lower() if word else ""


def unsortable(base: str) -> bool:
    return _kind(base) in (*_SHAPES, "json")


# -- values -------------------------------------------------------------------------------


def cell(ref: str, base: str) -> str:
    """A column as ``shown`` takes it. Dates and decimals come as MySQL's own text: Python has
    no 0000-00-00 and no time of 100 hours."""
    kind = _kind(base)
    if kind in _AS_TEXT:
        return f"CAST({ref} AS CHAR)"
    if kind == "bit":
        return f"{ref} + 0"
    if kind == "float":  # MySQL prints 6 digits of it
        return f"{ref} + 0e0"
    return f"HEX({ref})" if kind in _BINARY or kind in _SHAPES else ref


def shown(value: object, base: str) -> object:
    kind = _kind(base)
    if value is None:
        return None
    if kind == "boolean" and value in (0, 1):
        return bool(value)
    if kind == "float" and isinstance(value, float):  # 1.1, not 1.100000023841858
        single = struct.pack("f", value)
        for digits in range(6, 9):
            short = float(f"{value:.{digits}g}")
            if abs(short) < 3.4e38 and struct.pack("f", short) == single:
                return short
    if kind in _BINARY or kind in _SHAPES:
        return "\\x" + str(value).lower()
    return value


def json_row(columns: Mapping[str, str], cells: Sequence[object]) -> str:
    """A row of the JSON export. Decimals and JSON keep every digit."""

    def text(value: object, kind: str) -> str:
        if kind == "decimal" and isinstance(value, str):
            return re.sub(r"^0+(?=\d)", "", value)  # ZEROFILL
        return value if kind == "json" and isinstance(value, str) else json.dumps(value)

    pairs = [
        f"{json.dumps(name)}: {text(value, _kind(base))}"
        for (name, base), value in zip(columns.items(), cells, strict=True)
    ]
    return "{" + ", ".join(pairs) + "}"


def _bytes(value: object) -> bytes:
    match = _HEX.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise SchemaError("enter binary values as hexadecimal with a backslash-x prefix")
    return bytes.fromhex(match[1])


def _truth(value: object) -> object:
    return {"true": 1, "false": 0}.get(value.lower(), value) if isinstance(value, str) else value


def _text(value: object) -> object:
    if isinstance(value, dict | list):
        return json.dumps(value)
    return value if value is None or isinstance(value, str) else str(value)


def param(params: list[object], value: object, base: str) -> str:
    """``value`` as a new value of a column: MySQL reads its text, and refuses a wrong one."""
    kind = _kind(base)
    sql = "?"
    if value is None:
        pass
    elif kind == "boolean":
        value = _text(int(value) if isinstance(value, bool) else _truth(value))
    elif kind in ("bit", "year"):  # the text '0' is the year 2000
        value = _number(value)
    elif kind in _BINARY:
        value = _bytes(value)
    elif kind in _SHAPES:
        if isinstance(value, str) and not value.startswith("\\x"):
            sql = "ST_GeomFromText(?)"
        else:
            value = _bytes(value)
    else:
        value = _text(value)
    params.append(value)
    return sql


def _number(value: object) -> object:
    """A number as itself: MySQL compares text with a number as floats, and
    '9007199254740993' was equal to 9007199254740992."""
    try:
        number = Decimal(str(value).strip())
        if not number.is_finite():
            raise InvalidOperation
    except InvalidOperation:
        raise SchemaError(f"{value!r} is not a number") from None
    whole = abs(number) < 2**63 and number == int(number)
    return int(number) if whole else number


def compare(params: list[object], ref: str, op: str, value: object, base: str) -> str:
    kind = _kind(base)
    sql = "?"
    if value is None:
        pass
    elif kind in (*_INTS, "decimal", "bit", "boolean"):
        value = _number(int(value) if isinstance(value, bool) else _truth(value))
        ref = f"{ref} + 0" if kind == "bit" else ref
    elif kind in ("float", "double"):
        value = float(cast("int | Decimal", _number(value)))
        sql = "CAST(? AS FLOAT)" if kind == "float" else "?"
    elif kind in _BINARY or kind in _SHAPES:
        value = _bytes(value)
    else:
        value = _text(value)
        sql = "CAST(? AS JSON)" if kind == "json" else "?"
    params.append(value)
    return f"{ref} {op} {sql}"


def like(params: list[object], ref: str, base: str, pattern: str, exact: bool) -> str:
    """``pattern`` in the text the grid shows."""
    kind = _kind(base)
    text = cell(ref, base)
    if kind in _BINARY or kind in _SHAPES:
        params.append("\\x")
        text = f"CONCAT(?, LOWER({text}))"
    elif kind == "boolean":
        text = f"CASE {ref} WHEN 1 THEN 'true' WHEN 0 THEN 'false' ELSE {ref} END"
    params.append(pattern)
    collation = "utf8mb4_bin" if exact else "utf8mb4_0900_as_ci"
    return f"CONVERT({text} USING utf8mb4) COLLATE {collation} LIKE ?"


def new_key(table: TableSnap, values: Mapping[str, object], insert_id: int) -> dict[str, object]:
    """The primary key of a row that was added, as far as Studio knows it."""
    key: dict[str, object] = {}
    for name in (table["primary_key"] or {"columns": []})["columns"]:
        value = values.get(name)
        if table["columns"][name]["type"].endswith(AUTO) and insert_id:
            value = insert_id
        if value is not None:
            key[name] = value
    return key


# -- the console --------------------------------------------------------------------------


def refuse_writes(statements: Sequence[str]) -> str | None:
    for statement in statements:
        if not _READS.match(statement, first_token(statement)):
            return "read-only Studio runs only SELECT, WITH, TABLE, VALUES, SHOW and EXPLAIN"
        if _locks(statement):
            return "read-only Studio refuses FOR UPDATE, FOR SHARE and /*! */: they can lock rows"
    return None


def _locks(statement: str) -> bool:
    """Whether a query takes row locks. One with ``/*! ... */`` in it, which MySQL runs, may."""
    i = 0
    while i < len(statement):
        if statement.startswith("/*!", i):
            return True
        i = skip(statement, i) or i + 1
    before = ""
    for token in tokens(statement):
        word = token.upper()
        if word[0] == "(" and _locks(token[1:-1]):
            return True
        if (before, word) in (("FOR", "UPDATE"), ("FOR", "SHARE"), ("LOCK", "IN")):
            return True
        before = word
    return False


def _console(value: object) -> object:
    if isinstance(value, Decimal):
        return f"{value:f}"  # not 0E-10
    if isinstance(value, datetime.datetime):
        return str(value)
    if isinstance(value, datetime.timedelta):  # TIME
        micros = abs(value) // datetime.timedelta(microseconds=1)
        seconds, micros = divmod(micros, 1_000_000)
        sign = "-" if value < datetime.timedelta() else ""
        text = f"{sign}{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}"
        return text + (f".{micros:06}" if micros else "")
    return value


async def query(conn: Connection, sql: str, limit: int) -> tuple[list[str], list[list[object]]]:
    """The first ``limit`` rows of a statement, which runs to its end."""
    assert isinstance(conn, MySQLConnection)
    names: list[str] = []
    kept: list[Row] = []
    async with aclosing(conn.cursor(sql, [], 1000, names=names)) as batches:
        async for batch in batches:
            kept += batch[: limit - len(kept)]
    return names, [[_console(v) for v in row] for row in kept]


async def server_access(conn: Connection) -> list[str]:
    """What lets a SELECT act on the server's files: LOAD_FILE() and INTO OUTFILE."""
    for (grant,) in await conn.fetch("SHOW GRANTS", []):
        found = re.match(r"GRANT (.*) ON \*\.\* TO ", str(grant))
        if found and {"FILE", "ALL PRIVILEGES"} & set(re.split(r",\s*", found[1])):
            return ["the FILE privilege"]
    return []


# -- the structure editor -----------------------------------------------------------------

_ALIASES = {
    "integer": "int",
    "bool": "tinyint(1)",
    "boolean": "tinyint(1)",
    "numeric": "decimal",
    "double precision": "double",
    "real": "double",
}
_TYPE = re.compile(
    rf"(?:(?:tinyint|smallint|mediumint|int|bigint)(?:\(1\))?(?: unsigned)?(?:{AUTO})?"
    r"|decimal(?:\([0-9]+(?:,[0-9]+)?\))?(?: unsigned)?|(?:float|double)(?: unsigned)?|year|json"
    r"|(?:char|varchar|binary|varbinary|bit)(?:\([0-9]+\))?|date|(?:datetime|timestamp|time)"
    r"(?:\([0-6]\))?|(?:tiny|medium|long)?(?:text|blob)"
    rf"|{'|'.join(_SHAPES)})"
)
_LABEL = r"'(?:[^'\\]|'')*'"
_LABELS = re.compile(rf"(?:enum|set)\({_LABEL}(?:,\s*{_LABEL})*\)", re.IGNORECASE)
_DEFAULT = re.compile(
    rf"[-+]?[0-9]+(?:\.[0-9]+)?|TRUE|FALSE|b'[01]*'|{_LABEL}"
    r"|\(*(?:(?:CURRENT_TIMESTAMP|NOW)(?:\([0-6]?\))?|CURRENT_DATE(?:\(\))?"
    r"|CURRENT_TIME(?:\([0-6]?\))?|UUID\(\))\)*",
    re.IGNORECASE,
)


def column_type(text: str) -> str:
    text = " ".join(text.split())
    if _LABELS.fullmatch(text):
        return text[: text.index("(")].lower() + text[text.index("(") :]
    text = re.sub(r"\s*([(),])\s*", r"\1", text.lower()).replace(")u", ") u")
    word = re.match(r"double precision|\w+", text)
    if word and word[0] in _ALIASES:
        text = _ALIASES[word[0]] + text[word.end() :]
    if len(text) > 100 or not _TYPE.fullmatch(text):
        raise SchemaError(f"unsupported column type {text!r}")
    return text


def column_default(text: str, kind: str) -> str | None:
    if text.upper() == "NULL":
        return None
    if not _DEFAULT.fullmatch(text) or text.count("(") != text.count(")"):
        raise SchemaError(
            "default must be a literal, NULL, CURRENT_TIMESTAMP, CURRENT_DATE, CURRENT_TIME or "
            "UUID() (a hand-written migration can set anything else)"
        )
    return default_text(text, kind.removesuffix(AUTO))


def alter(
    table: TableSnap, clause: str, what: str, name: str, *, data_loss: bool = False
) -> list[Step]:
    said = (f"{what} {name}",)
    return [AlterTable(table["schema"], table["name"], (clause,), said, data_loss)]


def add_column(table: TableSnap, column: ColumnSnap, primary_key: bool) -> list[Step]:
    clause = f"ADD COLUMN {column_sql(column)}" + (" PRIMARY KEY" if primary_key else "")
    return alter(table, clause, "add column", column["name"])


def drop_column(table: TableSnap, name: str) -> list[Step]:
    return alter(table, f"DROP COLUMN {quote(name)}", "drop column", name, data_loss=True)


def change_column(table: TableSnap, before: ColumnSnap, now: ColumnSnap) -> list[Step]:
    """``now`` has the whole column: what MODIFY does not name, it takes away."""
    old, kind = before["type"], now["type"]
    if kind != old:
        if not has_collation(kind):
            now.pop("collation", None)
        if not kind.startswith(("datetime", "timestamp")):
            now.pop("on_update", None)
        if (default := now["default"]) is not None:
            now["default"] = default_text(default, kind.removesuffix(AUTO))
    if now == before:
        raise SchemaError("nothing to change")
    loss = kind != old and not widens(old.removesuffix(AUTO), kind.removesuffix(AUTO))
    clause = f"MODIFY COLUMN {column_sql(now)}"
    return alter(table, clause, "change column", now["name"], data_loss=loss)
