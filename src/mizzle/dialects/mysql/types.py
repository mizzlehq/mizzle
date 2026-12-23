"""MySQL column types, and their names in DDL and in CAST."""

from __future__ import annotations

import datetime as _dt
import enum
import json as _json
import re
import uuid as _uuid
from collections.abc import Callable
from decimal import Decimal
from typing import cast

from mizzle.core.errors import DatabaseError, QueryError, SchemaError
from mizzle.core.schema.column import Column, ColumnBase
from mizzle.core.schema.types import check_size, temporal_precision

# MySQL's own name of each type, as information_schema shows it.
_STORAGE = {
    "smallint": "smallint",
    "integer": "int",
    "bigint": "bigint",
    "smallserial": "smallint auto_increment",
    "serial": "int auto_increment",
    "bigserial": "bigint auto_increment",
    "boolean": "tinyint(1)",
    "real": "float",
    "double precision": "double",
    "numeric": "decimal",
    "timestamp": "datetime",
    "timestamptz": "timestamp",
}
# What CAST() calls it: another, shorter list.
_CAST = {
    **dict.fromkeys(("smallint", "integer", "bigint"), "SIGNED"),
    **dict.fromkeys(("smallserial", "serial", "bigserial"), "SIGNED"),
    **dict.fromkeys(("text", "mediumtext", "longtext", "varchar", "char", "enum"), "CHAR"),
    **dict.fromkeys(("blob", "longblob", "binary", "varbinary", "bytea"), "BINARY"),
    **dict.fromkeys(("json", "jsonb"), "JSON"),
    "real": "FLOAT",
    "double precision": "DOUBLE",
    "numeric": "DECIMAL",
    "date": "DATE",
    "time": "TIME",
    "timestamp": "DATETIME",
    "timestamptz": "DATETIME",
}


def _split(sql_type: str) -> tuple[str, str]:
    base, paren, rest = sql_type.partition("(")
    return base.strip().lower(), paren + rest


def storage_type(sql_type: str) -> str:
    """The type in CREATE TABLE, spelled as MySQL prints it. ``timestamp`` alone would keep
    no fractional seconds."""
    base, size = _split(sql_type)
    if base in ("enum", "set"):
        return sql_type
    if base in ("timestamp", "timestamptz", "time"):
        size = size or "(6)"
    if size == "(0)" and base not in ("char", "varchar", "binary", "varbinary"):
        size = ""
    return _STORAGE.get(base, base) + size.replace(", ", ",").lower()


def cast_type(sql_type: str) -> str:
    base, size = _split(sql_type)
    if base not in _CAST:
        return sql_type
    if base in ("timestamp", "timestamptz", "time"):
        size = size or "(6)"
    elif base == "numeric":  # DECIMAL alone is DECIMAL(10, 0)
        size = size or "(65, 30)"
    elif base not in ("varchar", "char", "binary", "varbinary"):
        size = ""
    return _CAST[base] + size


class Stored[T](Column[T]):
    """A column whose type in the database is not the one ``sql_type`` stands for."""

    storage: str = ""


def _unsigned[T](column: Column[T], storage: str) -> Column[T]:
    out = Stored[T](
        column.sql_type,
        column.accepts,
        column.name,
        nullable=column.nullable,
        generated=column.generated,
    )
    out.storage = storage
    return out


def integer(name: str | None = None, *, unsigned: bool = False) -> Column[int | None]:
    column = Column[int | None]("bigint" if unsigned else "integer", (int,), name)
    return _unsigned(column, "int unsigned") if unsigned else column


def smallint(name: str | None = None, *, unsigned: bool = False) -> Column[int | None]:
    column = Column[int | None]("integer" if unsigned else "smallint", (int,), name)
    return _unsigned(column, "smallint unsigned") if unsigned else column


def bigint(name: str | None = None, *, unsigned: bool = False) -> Column[int | None]:
    """With ``unsigned=True`` too, a value is at most 9223372036854775807."""
    column = Column[int | None]("bigint", (int,), name)
    return _unsigned(column, "bigint unsigned") if unsigned else column


def serial(name: str | None = None, *, unsigned: bool = False) -> Column[int]:
    """``int AUTO_INCREMENT``: MySQL gives each new row the next number. It must be the
    primary key, or the first column of an index."""
    kind = "bigserial" if unsigned else "serial"
    column = Column[int](kind, (int,), name, nullable=False, generated=True)
    return _unsigned(column, "int unsigned auto_increment") if unsigned else column


def bigserial(name: str | None = None, *, unsigned: bool = False) -> Column[int]:
    """``bigint AUTO_INCREMENT``, see ``serial()``."""
    column = Column[int]("bigserial", (int,), name, nullable=False, generated=True)
    return _unsigned(column, "bigint unsigned auto_increment") if unsigned else column


def boolean(name: str | None = None) -> Column[bool | None]:
    """``tinyint(1)``: MySQL has no other boolean."""
    return Column("boolean", (bool,), name, decoder=bool)


def double_precision(name: str | None = None) -> Column[float | None]:
    column = Column[float | None]("double precision", (float, int), name, encoder=_finite)
    column.json_decoder = lambda v: float(cast(float, v))
    return column


def _finite(value: object) -> float:
    number = float(cast("float | int", value))
    if number - number != 0:
        raise QueryError("MySQL cannot store NaN or infinity")
    return number


def numeric(precision: int, scale: int = 0, name: str | None = None) -> Column[Decimal | None]:
    """``decimal(precision, scale)``. MySQL rounds a value with more digits after the point,
    and refuses one with more digits before it."""
    check_size("numeric precision", precision, 1, 65)
    check_size("numeric scale", scale, 0, min(30, precision))

    def encode(value: object) -> Decimal:
        number = Decimal(cast("Decimal | int", value))
        if not number.is_finite():
            raise QueryError("MySQL cannot store NaN or infinity")
        return number

    return Column(f"numeric({precision}, {scale})", (Decimal, int), name, encoder=encode)


def text(name: str | None = None) -> Column[str | None]:
    """At most 65,535 bytes; see also ``mediumtext()`` and ``longtext()``."""
    return Column("text", (str,), name)


def mediumtext(name: str | None = None) -> Column[str | None]:
    """At most 16 MB."""
    return Column("mediumtext", (str,), name)


def longtext(name: str | None = None) -> Column[str | None]:
    """At most 4 GB."""
    return Column("longtext", (str,), name)


def varchar(length: int, name: str | None = None) -> Column[str | None]:
    check_size("varchar length", length, 1, 16_383)  # 65,535 bytes, 4 a character
    return Column(f"varchar({length})", (str,), name)


def char(length: int = 1, name: str | None = None) -> Column[str | None]:
    """MySQL drops spaces at the end of the value when it is read."""
    check_size("char length", length, 1, 255)
    return Column(f"char({length})", (str,), name)


def blob(name: str | None = None) -> Column[bytes | None]:
    """At most 65,535 bytes; see also ``longblob()``."""
    return Column("blob", (bytes,), name)


def longblob(name: str | None = None) -> Column[bytes | None]:
    """At most 4 GB."""
    return Column("longblob", (bytes,), name)


def varbinary(length: int, name: str | None = None) -> Column[bytes | None]:
    check_size("varbinary length", length, 1, 65_535)
    return Column(f"varbinary({length})", (bytes,), name)


def binary(length: int = 1, name: str | None = None) -> Column[bytes | None]:
    """MySQL fills a shorter value with zero bytes."""
    check_size("binary length", length, 1, 255)
    return Column(f"binary({length})", (bytes,), name)


def date(name: str | None = None) -> Column[_dt.date | None]:
    return Column("date", (_dt.date,), name)


def time(name: str | None = None, *, precision: int | None = None) -> Column[_dt.time | None]:
    """The time of a day, without a time zone."""

    def encode(value: object) -> object:
        if cast(_dt.time, value).tzinfo is not None:
            raise QueryError("MySQL time() has no time zone")
        return value

    def decode(value: object) -> object:
        if not isinstance(value, _dt.timedelta):
            return value
        if not _dt.timedelta(0) <= value < _dt.timedelta(days=1):
            raise DatabaseError(f"the stored MySQL time {value} is not a time of day")
        return (_dt.datetime.min + value).time()

    digits = temporal_precision(precision)
    return Column(f"time{digits}", (_dt.time,), name, encoder=encode, decoder=decode)


def timestamp(
    name: str | None = None, *, tz: bool = False, precision: int | None = None
) -> Column[_dt.datetime | None]:
    """``datetime``, or with ``tz=True`` MySQL's ``timestamp``: a moment, read back as an
    aware datetime in UTC. MySQL's ``timestamp`` ends in January 2038. ``precision``: digits
    of fractional seconds, 0-6 (default 6)."""

    def encode(value: object) -> object:
        if (cast(_dt.datetime, value).utcoffset() is not None) != tz:
            kind = "an aware" if tz else "a naive"
            raise QueryError(f"MySQL timestamp(tz={tz}) requires {kind} datetime")
        return value

    def decode(value: object) -> object:
        return cast(_dt.datetime, value).replace(tzinfo=_dt.UTC)

    digits = temporal_precision(precision)
    name_ = "timestamptz" if tz else "timestamp"
    decoder = decode if tz else None
    return Column(f"{name_}{digits}", (_dt.datetime,), name, encoder=encode, decoder=decoder)


def uuid(name: str | None = None) -> Column[_uuid.UUID | None]:
    """Stored as ``char(36)``."""
    column = Column[_uuid.UUID | None](
        "char(36)", (_uuid.UUID,), name, encoder=str, decoder=lambda v: _uuid.UUID(str(v))
    )
    column.json_decoder = lambda v: v
    return column


def encode_json(value: object) -> str:
    try:
        return _json.dumps(value, allow_nan=False, ensure_ascii=False)
    except (ValueError, TypeError, RecursionError):
        raise QueryError("value cannot be stored as MySQL JSON") from None


def decode_json(value: object) -> object:
    return cast(object, _json.loads(value)) if isinstance(value, str) else value


class json[T](Column[T | None]):
    """A JSON document. ``T`` describes the decoded value: ``json[list[str]]()``. MySQL
    sorts the keys of objects, and stores a number with a fraction as a double."""

    def __init__(self, name: str | None = None) -> None:
        super().__init__("json", None, name, encoder=encode_json, decoder=decode_json)


def _label(member: enum.Enum) -> str:
    return str(cast(object, member.value))


def mysql_enum[E: enum.Enum](enum_cls: type[E], name: str | None = None) -> Column[E | None]:
    """A MySQL ``ENUM`` of the values of ``enum_cls``, in their order."""
    members = {_label(m): m for m in enum_cls}
    if not members:
        raise SchemaError(f"{enum_cls.__name__} has no members")
    for label in members:
        if not label or label != label.rstrip(" ") or "\x00" in label:
            raise SchemaError(f"{enum_cls.__name__}: MySQL cannot store the enum value {label!r}")
    if len({label.lower() for label in members}) < len(members):
        raise SchemaError(f"{enum_cls.__name__}: two enum values differ only in case")

    def encode(value: object) -> str:
        if isinstance(value, enum_cls):
            return _label(value)
        if isinstance(value, str) and value in members:
            return value
        raise QueryError(f"{value!r} is not a value of {enum_cls.__name__}")

    def decode(value: object) -> object:
        try:
            return members[str(value)]
        except KeyError:
            raise DatabaseError(
                f"{enum_cls.__name__} has no member for the stored value {value!r}"
            ) from None

    labels = ",".join(quoted(label) for label in members)
    return Column(f"enum({labels})", (enum_cls,), name, encoder=encode, decoder=decode)


def quoted(value: str) -> str:
    """A string literal. It also ends where it must with sql_mode NO_BACKSLASH_ESCAPES."""
    if "\x00" in value:
        raise QueryError("a MySQL string literal cannot contain a NUL character")
    return "'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


_LABELS = r"\('(?:[^'\\]|''|\\\\)*'(?:,'(?:[^'\\]|''|\\\\)*')*\)"
_CUSTOM = re.compile(
    rf"(?:[A-Za-z][A-Za-z0-9_ ]*(?:\([0-9, ]+\))?(?: [A-Za-z][A-Za-z_ ]*)?|(?:enum|set){_LABELS})"
)


class custom(Column[object]):
    """A column of any other MySQL type: ``custom("year")``. Values are those of the driver.
    One with ``auto_increment`` in it gets its value from MySQL."""

    def __init__(self, declaration: str, name: str | None = None) -> None:
        if not _CUSTOM.fullmatch(declaration):
            raise SchemaError(f"invalid MySQL type {declaration!r}")
        kind = declaration if "'" in declaration else declaration.lower()
        auto = kind.endswith(" auto_increment")
        super().__init__(kind, None, name, nullable=not auto, generated=auto)
        self.json_decoder: Callable[[object], object] | None = _from_json(kind)


def _duration(value: object) -> _dt.timedelta:
    hours, minutes, seconds = str(value).lstrip("-").split(":")
    size = _dt.timedelta(hours=int(hours), minutes=int(minutes), seconds=float(seconds))
    return -size if str(value).startswith("-") else size


def _from_json(sql_type: str) -> Callable[[object], object] | None:
    """What turns the ``json_text()`` of a type into the value that the driver returns."""
    base, size = _split(sql_type)
    match base.partition(" ")[0]:
        case "tinyblob" | "blob" | "mediumblob" | "longblob" | "binary" | "varbinary":
            return lambda v: bytes.fromhex(str(v))
        case "bit":
            digits = (int(size[1:-1] or 1) + 7) // 8 * 2
            return lambda v: bytes.fromhex(str(v).zfill(digits))
        case "decimal" | "numeric" | "dec" | "fixed":
            return lambda v: Decimal(str(v))
        case "float" | "double" | "real":
            return lambda v: float(cast(float, v))
        case "datetime" | "timestamp":
            return lambda v: _dt.datetime.fromisoformat(str(v))
        case "date":
            return lambda v: _dt.date.fromisoformat(str(v))
        case "time":
            return _duration
        case _:
            return None


_BUILDERS = {
    "int": "integer",
    "tinyint(1)": "boolean",
    "double": "double_precision",
    **{n: n for n in ("smallint", "bigint", "text", "mediumtext", "longtext", "blob")},
    **{n: n for n in ("longblob", "date", "json")},
}


def builder(sql_type: str) -> tuple[str, list[str]]:
    """The function of ``mizzle.mysql`` that makes ``sql_type``, and its arguments."""
    kind, auto = sql_type.removesuffix(" auto_increment"), sql_type.endswith(" auto_increment")
    kind, unsigned = kind.removesuffix(" unsigned"), kind.endswith(" unsigned")
    args = ["unsigned=True"] if unsigned else []
    if auto and kind in ("int", "bigint"):
        return ("serial" if kind == "int" else "bigserial"), args
    if not auto and kind in (("smallint", "int", "bigint") if unsigned else _BUILDERS):
        return _BUILDERS[kind], args
    base, size = _split(kind)
    if not unsigned and not auto:
        if base in ("varchar", "char", "varbinary", "binary") and size != "(0)":
            return base, [size[1:-1]]
        if base == "decimal":
            return "numeric", [size[1:-1].replace(",", ", ")]
        if base in ("datetime", "timestamp", "time"):
            args = ["tz=True"] if base == "timestamp" else []
            digits = size[1:-1] or "0"
            args += [] if digits == "6" else [f"precision={digits}"]
            return ("time" if base == "time" else "timestamp"), args
    return "custom", [repr(sql_type)]


def as_stored(column: ColumnBase) -> tuple[str, str]:
    """The SQL around a value that makes it what the column keeps of it: MySQL rounds numbers
    and times, fills up binary(n) and removes the spaces at the end of char(n)."""
    base = _split(column.sql_type)[0]
    if base in ("numeric", "timestamp", "timestamptz", "time", "binary"):
        return "CAST(", f" AS {cast_type(column.sql_type)})"
    return ("TRIM(TRAILING ' ' FROM ", ")") if base == "char" else ("", "")


def json_text(column: ColumnBase, ref: str) -> str:
    """``ref`` in a JSON_ARRAY(), where a decimal would become a float and bytes base64."""
    base = _split(column.sql_type)[0].partition(" ")[0]
    if base in ("blob", "longblob", "mediumblob", "tinyblob", "binary", "varbinary", "bit"):
        return f"HEX({ref})"
    if base in ("numeric", "decimal", "dec", "fixed", "json"):
        return f"CAST({ref} AS CHAR)"
    return ref
