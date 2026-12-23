"""Reading a MySQL schema. ``SHOW CREATE TABLE`` is the source: it also works for a temporary
table, so a schema can be compared as MySQL prints it."""

from __future__ import annotations

import copy
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

from mizzle.core.errors import ConnectionError as DbConnectionError
from mizzle.core.errors import DatabaseError, MizzleError, SchemaError
from mizzle.core.snapshot import (
    CheckSnap,
    ColumnSnap,
    ForeignKeySnap,
    GeneratedSnap,
    IndexSnap,
    PrimaryKeySnap,
    Snapshot,
    TableSnap,
    UniqueSnap,
    empty_snapshot,
    key,
)
from mizzle.dialects.base import Connection
from mizzle.dialects.mysql.compiler import DEFAULT_SCHEMA
from mizzle.dialects.mysql.ddl import create_table, default_text, keys, quote, table_sql
from mizzle.dialects.mysql.text import group_end, names, one_form, rewrite, split, tokens, unquote
from mizzle.dialects.mysql.types import quoted

MIGRATIONS_TABLE = "__mizzle_migrations"
_PROBE = "__mizzle_probe"
_TYPE_WORDS = ("unsigned", "zerofill")
_QUOTED = re.compile(r"'(?:[^'\\]|''|\\.)*'|`(?:[^`]|``)*`", re.DOTALL)
_ORDER = re.compile(r"(`(?:[^`]|``)+`)( DESC)?", re.IGNORECASE)


@dataclass
class Found:
    """One table, and what of it mizzle cannot manage."""

    table: TableSnap
    skipped: list[str] = field(default_factory=list[str])


@dataclass(frozen=True)
class Defaults:
    """The database's collation, and the default one of each character set."""

    collation: str
    charsets: dict[str, str]


def _find(words: list[str], *wanted: str) -> int | None:
    """The index after the words ``wanted``, or None."""
    upper = [w.upper() for w in words]
    for i in range(len(words) - len(wanted) + 1):
        if upper[i : i + len(wanted)] == list(wanted):
            return i + len(wanted)
    return None


def _column(words: list[str], collation: str, defaults: Defaults) -> ColumnSnap:
    name, kind, rest = unquote(words[0]), words[1], words[2:]
    if rest and rest[0].startswith("("):
        size = rest.pop(0)
        if "'" in size:
            size = f"({','.join(quoted(unquote(v.strip())) for v in split(size[1:-1], ','))})"
        kind += size
    while rest and rest[0].lower() in _TYPE_WORDS:
        kind += f" {rest.pop(0).lower()}"
    column = ColumnSnap(name=name, type=kind, not_null=False, default=None)
    # The words after the values, so that a value never looks like one of them.
    generated = _find(rest, "GENERATED", "ALWAYS", "AS")
    if generated is not None:
        column["generated"] = GeneratedSnap(
            expression=one_form(rest[generated]), stored=rest[generated + 1].upper() == "STORED"
        )
    column["not_null"] = _find(rest, "NOT", "NULL") is not None
    if _find(rest, "AUTO_INCREMENT") is not None:
        column["type"] += " auto_increment"
    if (at := _find(rest, "DEFAULT")) is not None:
        value = rest[at]
        if value.lower() == "b" or value.upper().startswith("CURRENT_TIMESTAMP"):
            value += "".join(rest[at + 1 : at + 2]) if rest[at + 1 : at + 2] else ""
            value = re.sub(r"^(CURRENT_TIMESTAMP)[^(].*", r"\1", value, flags=re.DOTALL)
        if value.upper() != "NULL":
            column["default"] = default_text(value, kind)
    if _find(rest, "ON", "UPDATE") is not None:
        column["on_update"] = True
    if (at := _find(rest, "COMMENT")) is not None:
        column["comment"] = unquote(rest[at])
    if has_collation(kind):
        own = collation
        if (at := _find(rest, "COLLATE")) is not None:
            own = rest[at]
        elif (at := _find(rest, "CHARACTER", "SET")) is not None:
            own = defaults.charsets[rest[at]]
        if own != collation:
            column["collation"] = own
    return column


def has_collation(kind: str) -> bool:
    return bool(re.match(r"(var)?char|(tiny|medium|long)?text|enum|set", kind))


def _key_text(group: str) -> str:
    """The keys of an index, as in an index's ``expression``."""

    def part(text: str) -> str:
        text = text.strip()
        if not text.startswith("("):
            return text
        end = group_end(text, 0)
        return f"({one_form(text[:end])}){' DESC' if text[end:].strip() else ''}"

    return ", ".join(part(p) for p in split(group[1:-1], ","))


def parse_table(text: str, schema: str, current: str, defaults: Defaults) -> Found:
    """The table of a ``SHOW CREATE TABLE``. ``current``: the database of the connection."""
    start = text.index("(")
    end = group_end(text, start)
    head = [t for t in tokens(text[:start]) if t[0] == "`"]
    name = unquote(head[-1])
    options = [t for part in split(text[end:], "\n") for t in tokens(part)]
    table = TableSnap(
        schema=schema,
        name=name,
        columns={},
        primary_key=None,
        uniques={},
        checks={},
        foreign_keys={},
        indexes={},
    )
    found = Found(table)
    at = _find(options, "COLLATE", "=")
    charset = _find(options, "CHARSET", "=")
    collation = (
        options[at]
        if at is not None
        else defaults.charsets[options[charset]]
        if charset is not None
        else defaults.collation
    )
    if collation != defaults.collation:
        table["options"] = {"collate": collation}
    if re.search(r"/\*!\d+ PARTITION BY", text[end:]):
        found.skipped.append(f"partitions of {name}")
    if (at := _find(options, "COMMENT", "=")) is not None:
        table["comment"] = unquote(options[at])
    plain: list[IndexSnap] = []
    for item in split(text[start + 1 : end - 1], ","):
        words = list(tokens(item))
        marks = _QUOTED.sub("", item)
        if words[0][0] == "`":
            column = _column(words, collation, defaults)
            table["columns"][column["name"]] = column
            if "INVISIBLE */" in marks:
                found.skipped.append(f"INVISIBLE of column {name}.{column['name']}")
            if re.search(r"/\*!\d+ SRID \d+ \*/", marks):
                found.skipped.append(f"SRID of column {name}.{column['name']}")
            continue
        kind = words[0].upper()
        if kind == "PRIMARY":
            group = words[2]
            if any(not _ORDER.fullmatch(p.strip()) or "DESC" in p for p in split(group[1:-1], ",")):
                raise SchemaError(f"{name}: mizzle cannot manage a primary key {group}")
            table["primary_key"] = PrimaryKeySnap(name=f"{name}_pkey", columns=names(group))
        elif kind in ("FULLTEXT", "SPATIAL"):
            found.skipped.append(f"{kind} index {unquote(words[2])} on {name}")
        elif kind in ("KEY", "UNIQUE"):
            words = words[1:] if kind == "UNIQUE" else words
            iname, group = unquote(words[1]), words[2]
            parts = [p.strip() for p in split(group[1:-1], ",")]
            prefix = any(p[0] == "`" and not _ORDER.fullmatch(p) for p in parts)
            hidden = "INVISIBLE */" in marks
            if prefix or hidden:
                what = "INVISIBLE" if hidden else "prefix"
                found.skipped.append(f"{what} index {iname} on {name}")
                continue
            if any(p[0] == "(" or p.upper().endswith("DESC") for p in parts):
                table["indexes"][iname] = IndexSnap(
                    name=iname,
                    columns=[],
                    unique=kind == "UNIQUE",
                    where=None,
                    expression=_key_text(group),
                )
            elif kind == "UNIQUE":
                table["uniques"][iname] = UniqueSnap(name=iname, columns=names(group))
            else:
                plain.append(IndexSnap(name=iname, columns=names(group), unique=False, where=None))
        elif kind == "CONSTRAINT":
            cname = unquote(words[1])
            if words[2].upper() == "CHECK":
                if "NOT ENFORCED */" in item:
                    found.skipped.append(f"NOT ENFORCED check {cname} on {name}")
                else:
                    table["checks"][cname] = CheckSnap(name=cname, expression=one_form(words[3]))
                continue
            fk = _foreign_key(cname, words[4:], schema, current)
            if fk["ref_schema"] == DEFAULT_SCHEMA != schema:  # see foreign_key_sql()
                found.skipped.append(f"foreign key {cname} on {name} to the default database")
            else:
                table["foreign_keys"][cname] = fk
        else:
            raise DatabaseError(f"cannot read {item.strip()!r} of MySQL table {name}")
    made: dict[str, IndexSnap] = {}  # for a foreign key
    for index in plain:
        same = table["foreign_keys"].get(index["name"])
        own = same is not None and same["columns"] == index["columns"]
        (made if own else table["indexes"])[index["name"]] = index
    # keys() must name the ones that are there: of two foreign keys that share an index, MySQL
    # may have named it after either.
    if made and made.keys() != keys(table).keys() - {*table["uniques"], *table["indexes"]}:
        table["indexes"] |= made
    return found


def _foreign_key(name: str, words: list[str], schema: str, current: str) -> ForeignKeySnap:
    """``(cols) REFERENCES `t` (cols) ON DELETE CASCADE``."""
    columns, rest = names(words[0]), words[2:]
    ref_schema = schema
    if rest[1] == ".":
        other = unquote(rest[0])
        ref_schema, rest = (DEFAULT_SCHEMA if other == current else other), rest[2:]

    def action(event: str) -> str | None:
        if (at := _find(rest, "ON", event)) is None:
            return None
        word = rest[at].lower()
        word += f" {rest[at + 1].lower()}" if word in ("set", "no") else ""
        return None if word == "no action" else word

    return ForeignKeySnap(
        name=name,
        columns=columns,
        ref_schema=ref_schema,
        ref_table=unquote(rest[0]),
        ref_columns=names(rest[1]),
        on_delete=action("DELETE"),
        on_update=action("UPDATE"),
    )


async def _defaults(conn: Connection, schema: str) -> tuple[str, Defaults]:
    """The name of the database ``schema`` stands for, and what its tables use."""
    [(current,)] = await conn.fetch("SELECT DATABASE()", [])
    database = str(current) if schema == DEFAULT_SCHEMA else schema
    rows = await conn.fetch(
        "SELECT DEFAULT_COLLATION_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = ?",
        [database],
    )
    charsets = await conn.fetch(
        "SELECT CHARACTER_SET_NAME, DEFAULT_COLLATE_NAME FROM information_schema.CHARACTER_SETS",
        [],
    )
    return database, Defaults(
        str(rows[0][0]) if rows else "", {str(name): str(collation) for name, collation in charsets}
    )


async def read(
    conn: Connection, schemas: Sequence[str], unreadable: list[str] | None = None
) -> list[Found]:
    """The tables of ``schemas``. With ``unreadable``, a table that mizzle cannot manage or
    the user cannot see is left out, and the reason goes into the list."""
    [(current,)] = await conn.fetch("SELECT DATABASE()", [])
    found: list[Found] = []
    for schema in dict.fromkeys(DEFAULT_SCHEMA if s == current else s for s in schemas):
        database, defaults = await _defaults(conn, schema)
        rows = await conn.fetch(
            "SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = ? "
            "AND TABLE_TYPE = 'BASE TABLE' AND TABLE_NAME <> ? ORDER BY TABLE_NAME",
            [database, MIGRATIONS_TABLE],
        )
        for (name,) in rows:
            try:
                [row] = await conn.fetch(f"SHOW CREATE TABLE {table_sql(schema, str(name))}", [])
                found.append(parse_table(str(row[1]), schema, str(current), defaults))
            except MizzleError as exc:
                if unreadable is None or isinstance(exc, DbConnectionError):
                    raise
                unreadable.append(f"table {name}: {exc}")
    return found


async def introspect(
    conn: Connection, schemas: Sequence[str], unreadable: list[str] | None = None
) -> Snapshot:
    snapshot = empty_snapshot("mysql")
    for item in await read(conn, schemas, unreadable):
        table = item.table
        snapshot["tables"][key(table["schema"], table["name"])] = table
        if table["schema"] != DEFAULT_SCHEMA and table["schema"] not in snapshot["schemas"]:
            snapshot["schemas"].append(table["schema"])
    return snapshot


async def skipped_objects(conn: Connection, schemas: Sequence[str]) -> list[str]:
    skipped = [what for found in await read(conn, schemas) for what in found.skipped]
    for schema in schemas:
        database, _ = await _defaults(conn, schema)
        for kind, name in await conn.fetch(
            "SELECT 'view', TABLE_NAME FROM information_schema.VIEWS WHERE TABLE_SCHEMA = ? "
            "UNION ALL SELECT 'trigger', TRIGGER_NAME FROM information_schema.TRIGGERS "
            "WHERE TRIGGER_SCHEMA = ? UNION ALL SELECT LOWER(ROUTINE_TYPE), ROUTINE_NAME "
            "FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA = ? "
            "UNION ALL SELECT 'event', EVENT_NAME FROM information_schema.EVENTS "
            "WHERE EVENT_SCHEMA = ? ORDER BY 1, 2",
            [database] * 4,
        ):
            skipped.append(f"{kind} {name}")
    return skipped


async def normalize_snapshot(conn: Connection, snapshot: Snapshot) -> Snapshot:
    """Each table as MySQL prints it: made as a temporary one, and read back."""
    out = copy.deepcopy(snapshot)
    database, defaults = await _defaults(conn, DEFAULT_SCHEMA)
    for k, table in out["tables"].items():
        probe = copy.deepcopy(table)
        probe["schema"], probe["name"], probe["foreign_keys"] = DEFAULT_SCHEMA, _PROBE, {}
        await conn.execute(f"DROP TEMPORARY TABLE IF EXISTS {quote(_PROBE)}", [])
        text = create_table(probe, strict=True).replace("CREATE TABLE", "CREATE TEMPORARY TABLE", 1)
        try:
            await conn.execute(text, [])
            [row] = await conn.fetch(f"SHOW CREATE TABLE {quote(_PROBE)}", [])
        except DatabaseError as exc:
            raise SchemaError(f"MySQL refuses table {table['name']}: {exc}") from exc
        finally:
            await conn.execute(f"DROP TEMPORARY TABLE IF EXISTS {quote(_PROBE)}", [])
        printed = parse_table(str(row[1]), table["schema"], database, defaults).table
        printed["name"], printed["foreign_keys"] = table["name"], table["foreign_keys"]
        if printed["primary_key"] and table["primary_key"]:
            printed["primary_key"]["name"] = table["primary_key"]["name"]
        out["tables"][k] = printed
    return out


def index_parts(text: str) -> Iterator[tuple[str, bool, bool]]:
    """Each key of an index's ``expression``: the column or expression, whether it is a
    column, and whether it is descending."""
    for part in split(text, ","):
        part = part.strip()
        if match := _ORDER.fullmatch(part):
            yield unquote(match[1]), True, bool(match[2])
        else:
            end = group_end(part, 0)
            yield rewrite(part[1 : end - 1]), False, part[end:].strip().upper() == "DESC"
