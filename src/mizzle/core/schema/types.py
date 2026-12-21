"""Column types shared by every SQL dialect."""

from __future__ import annotations

from datetime import UTC
from datetime import date as _date
from datetime import datetime as _datetime
from decimal import Decimal
from typing import cast

from mizzle.core.errors import SchemaError
from mizzle.core.schema.column import Column


def check_size(label: str, value: int, low: int, high: int) -> None:
    if type(value) is not int or not low <= value <= high:
        raise SchemaError(f"{label} must be an integer between {low} and {high}")


def check_length(kind: str, length: int) -> None:
    limit = 83_886_080 if kind in ("bit", "varbit", "bit varying") else 10_485_760
    check_size(f"{kind} length", length, 1, limit)


def temporal_precision(precision: int | None) -> str:
    if precision is None:
        return ""
    check_size("fractional seconds precision", precision, 0, 6)
    return f"({precision})"


def integer(name: str | None = None) -> Column[int | None]:
    return Column("integer", (int,), name)


def smallint(name: str | None = None) -> Column[int | None]:
    return Column("smallint", (int,), name)


def bigint(name: str | None = None) -> Column[int | None]:
    return Column("bigint", (int,), name)


def text(name: str | None = None) -> Column[str | None]:
    return Column("text", (str,), name)


def varchar(length: int | None = None, name: str | None = None) -> Column[str | None]:
    if length is not None:
        check_length("varchar", length)
    return Column("varchar" if length is None else f"varchar({length})", (str,), name)


def char(length: int = 1, name: str | None = None) -> Column[str | None]:
    """A blank-padded fixed-length string: ``char()`` is ``character(1)``, ``char(4)`` is
    ``character(4)``. PostgreSQL pads on write and compares with the padding ignored, but
    reading returns the padding: ``'ab'`` stored in ``char(3)`` reads back as ``'ab '``."""
    check_length("char", length)
    return Column(f"char({length})", (str,), name)


def boolean(name: str | None = None) -> Column[bool | None]:
    return Column("boolean", (bool,), name)


def real(name: str | None = None) -> Column[float | None]:
    return Column("real", (float, int), name)


def double_precision(name: str | None = None) -> Column[float | None]:
    return Column("double precision", (float, int), name)


def numeric_modifier(precision: int | None, scale: int | None) -> str:
    if precision is None:
        if scale is not None:
            raise SchemaError("numeric scale requires a precision")
        return ""
    check_size("numeric precision", precision, 1, 1000)
    if scale is None:
        return f"({precision})"
    check_size("numeric scale", scale, -1000, 1000)
    return f"({precision}, {scale})"


def numeric(
    precision: int | None = None, scale: int | None = None, name: str | None = None
) -> Column[Decimal | None]:
    return Column(f"numeric{numeric_modifier(precision, scale)}", (Decimal, int), name)


def date(name: str | None = None) -> Column[_date | None]:
    return Column("date", (_date,), name)


def timestamp(
    name: str | None = None, *, tz: bool = False, precision: int | None = None
) -> Column[_datetime | None]:
    """``precision``: digits of fractional seconds kept, 0-6 (default 6). ``tz=True`` values
    are always read back as aware datetimes (in UTC)."""
    digits = temporal_precision(precision)
    if not tz:
        return Column(f"timestamp{digits}", (_datetime,), name)
    return Column(
        f"timestamptz{digits}", (_datetime,), name, encoder=_tz_encode, decoder=_tz_decode
    )


_MIN_UTC = _datetime.min.replace(tzinfo=UTC)
_MAX_UTC = _datetime.max.replace(tzinfo=UTC)


def _tz_decode(value: object) -> object:
    # asyncpg reads -infinity / infinity as naive datetime.min / max, even for timestamptz.
    stamp = cast(_datetime, value)
    # Relational JSON uses the session zone, unlike a binary select (B19).
    return stamp.astimezone(UTC) if stamp.tzinfo is not None else stamp.replace(tzinfo=UTC)


def _tz_encode(value: object) -> object:
    # ... and only writes the naive ones back as infinity, so they round-trip.
    if value in (_MAX_UTC, _MIN_UTC):
        return cast(_datetime, value).replace(tzinfo=None)
    return value
