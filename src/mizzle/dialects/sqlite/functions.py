"""SQL functions that generated SQLite queries call where SQLite alone would return other
rows than PostgreSQL. Schema expressions (CHECK...) never use them: other programs that open
the file do not have them."""

from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Context, Decimal
from typing import Never, cast

from mizzle.core.errors import QueryError

type Value = str | bytes | int | float | None

_MICROSECOND = timedelta(microseconds=1)


def _constant(name: str) -> Never:
    raise ValueError(f"{name} is not JSON")


def _loads(value: str | int | float) -> object:
    # Decimal keeps integers of any size apart, which SQLite's json_extract does not.
    text = value if isinstance(value, str) else repr(value)
    return cast(
        object,
        json.loads(text, parse_int=Decimal, parse_float=Decimal, parse_constant=_constant),
    )


def _number_key(value: Decimal) -> bytes:
    if not value:
        return b"\x01"
    _, digits, _ = value.as_tuple()
    key = (value.adjusted() + 2**63).to_bytes(8) + "".join(map(str, digits)).rstrip("0").encode()
    if value > 0:
        return b"\x02" + key + b"\x00"
    return b"\x00" + bytes(255 - b for b in key + b"\x00")


def _text_key(value: str) -> bytes:
    return value.encode("utf-8", "surrogatepass").replace(b"\x00", b"\x00\xff") + b"\x00\x00"


def _key(value: object) -> bytes:
    match value:
        case None:
            return b"\x01"
        case str():
            return b"\x02" + _text_key(value)
        case Decimal():
            return b"\x03" + _number_key(value)
        case bool():
            return b"\x04" + bytes([value])
        case list():
            items = cast(list[object], value)
            return b"\x05" + len(items).to_bytes(8) + b"".join(map(_key, items))
        case _:
            pairs = [(k.encode("utf-8", "surrogatepass"), k, v) for k, v in _items(value)]
            pairs.sort(key=lambda p: (len(p[0]), p[0]))  # the order jsonb keeps keys in
            head = b"\x06" + len(pairs).to_bytes(8)
            return head + b"".join(_text_key(k) + _key(v) for _, k, v in pairs)


def _items(value: object) -> list[tuple[str, object]]:
    return list(cast(dict[str, object], value).items())


def json_key(value: str | int | float | None) -> bytes | None:
    """Bytes that are equal, and sort, as PostgreSQL's jsonb values are and do."""
    if value is None:
        return None
    parsed = _loads(value)
    return b"\x00" if parsed == [] else _key(parsed)  # a top-level [] sorts first


_TRUE = ("true", "yes", "on", "1")
_FALSE = ("false", "no", "off", "0")


def _boolean(text: str) -> bool:
    word = text.strip().lower()
    if word and word != "o":  # any unambiguous prefix, as PostgreSQL reads one
        if any(w.startswith(word) for w in _TRUE):
            return True
        if any(w.startswith(word) for w in _FALSE):
            return False
    raise ValueError("invalid boolean")


def _parse(text: str, *, compact: bool = False) -> datetime:
    # fromisoformat() alone reads the digits of a Unix time as a date.
    text = text.strip()
    if not re.match(r"\d{4}-\d\d-\d\d" + (r"|\d{8}(?!\d)" if compact else ""), text):
        raise ValueError("expected YYYY-MM-DD")
    return datetime.fromisoformat(text)


def in_utc(value: datetime) -> datetime:
    try:
        return value.astimezone(UTC)
    except OverflowError:
        raise QueryError(f"{value} is outside the years 1 to 9999 in UTC") from None


def stored_moment(text: object) -> datetime:
    """A stored date or timestamp as a naive datetime (UTC for aware ones)."""
    if not isinstance(text, str):
        raise TypeError("expected a stored date or timestamp")
    stamp = _parse(text)
    return stamp if stamp.tzinfo is None else stamp.astimezone(UTC).replace(tzinfo=None)


def cast_value(value: Value, target: str, source: str) -> Value:
    """``CAST(value AS target)`` as PostgreSQL does it: ``source`` and ``target`` are kinds
    (see ``value_kind``), ``source`` is empty when unknown."""
    if value is None:
        return None
    item: object = value
    if source == "json":
        item = _loads(cast(str, value))
        if item is None:
            return None
        wanted = {"bool": bool, "int": Decimal, "float": Decimal}.get(target)
        if wanted is None or not isinstance(item, wanted):
            raise ValueError(f"cannot cast this JSON value to {target}")
    if target in ("date", "timestamp", "timestamptz"):
        if source == "text" and target != "timestamptz" and isinstance(item, str):
            # PostgreSQL ignores a zone in text it reads as a naive value.
            stamp = _parse(item, compact=True).replace(tzinfo=None)
        else:
            stamp = stored_moment(item)
        return stamp.date().isoformat() if target == "date" else stamp.isoformat(" ")
    if target == "text":  # only from a boolean
        return "true" if item else "false"
    if not isinstance(item, str | int | float | Decimal):
        raise TypeError(f"cannot cast this value to {target}")
    if target == "bool":
        return _boolean(item) if isinstance(item, str) else item != 0
    if target == "float":
        number = float(item)
        if number != number:
            raise ValueError("SQLite cannot hold NaN")
        return number
    if isinstance(item, Decimal) or (source == "numeric" and isinstance(item, float)):
        return int(Decimal(item).to_integral_value(ROUND_HALF_UP))
    return round(item) if isinstance(item, float) else int(item)  # double: half to even


def round_value(value: Value, digits: int | None, source: str) -> Value:
    """``round(value)`` or ``round(value::numeric, digits)``."""
    if value is None:
        return None
    if not isinstance(value, int | float):
        value = float(value)
    if value in (float("inf"), float("-inf")):
        return value
    if digits is None and source != "numeric":
        return float(round(value))
    # PostgreSQL converts double precision to numeric with 15 digits.
    exact = Decimal(value) if isinstance(value, int) else Decimal(format(value, ".15g"))
    places = max(-400, min(400, digits or 0))
    rounded = exact.quantize(Decimal(1).scaleb(-places), ROUND_HALF_UP, Context(prec=1000))
    number = float(rounded) + 0.0  # numeric has no -0
    if isinstance(value, int) and abs(rounded) > 2**53 and -(2**63) <= rounded < 2**63:
        return int(rounded)  # a REAL cannot hold it, or reads back with fewer digits
    return number


def mod_value(value: Value, divisor: Value) -> int | float | None:
    """``value % divisor`` for two integers, else ``mod(value, divisor)`` of SQLite."""
    try:
        if isinstance(value, int) and isinstance(divisor, int):
            left = abs(value) % abs(divisor)
            return -left if value < 0 else left
        if isinstance(value, str | int | float) and isinstance(divisor, str | int | float):
            return math.fmod(float(value), float(divisor))
        return None
    except (ValueError, ZeroDivisionError):
        return None


def date_add(value: str | None, microseconds: int | None) -> str | None:
    if value is None or microseconds is None:
        return None
    return (stored_moment(value) + timedelta(microseconds=microseconds)).isoformat(" ")


def date_diff(left: str | None, right: str | None) -> int | None:
    """``left - right`` in microseconds."""
    if left is None or right is None:
        return None
    return (stored_moment(left) - stored_moment(right)) // _MICROSECOND


def register(db: sqlite3.Connection) -> None:
    """Add the functions above to ``db``."""
    db.create_function("__mizzle_json_key", 1, json_key, deterministic=True)
    db.create_function("__mizzle_cast", 3, cast_value, deterministic=True)
    db.create_function("__mizzle_round", 3, round_value, deterministic=True)
    db.create_function("__mizzle_mod", 2, mod_value, deterministic=True)
    db.create_function("__mizzle_date_add", 2, date_add, deterministic=True)
    db.create_function("__mizzle_date_diff", 2, date_diff, deterministic=True)
