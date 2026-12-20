"""Read SQLite catalog metadata plus the expressions SQLite keeps only in CREATE SQL."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from typing import cast

from mizzle.core.errors import SchemaError
from mizzle.core.snapshot import (
    ColumnSnap,
    ForeignKeySnap,
    IndexSnap,
    Snapshot,
    TableSnap,
    empty_snapshot,
)
from mizzle.dialects.base import Connection

_TOKEN = re.compile(
    r"""--[^\n]*|/\*.*?\*/|'(?:''|[^'])*'|"(?:""|[^"])*"|`(?:``|[^`])*`|\[[^\]]*\]|[\w$]+|[^\s]""",
    re.S,
)


def tokens(sql: str) -> Iterator[str]:
    """Treat a parenthesized group as one token, including nested expressions."""
    depth = start = 0
    for match in _TOKEN.finditer(sql):
        word = match[0]
        if word == "(":
            if not depth:
                start = match.start()
            depth += 1
        elif word == ")":
            depth -= 1
            if not depth:
                yield sql[start : match.end()]
        elif not depth and not word.startswith(("--", "/*")):
            yield word


def unquote(name: str) -> str:
    if name.startswith(('"', "'", "`", "[")):
        return name[1:-1].replace(name[-1] * 2, name[-1])
    return name


def _parts(sql: str) -> Iterator[list[str]]:
    body = next(t for t in tokens(sql) if t.startswith("("))
    part: list[str] = []
    for token in tokens(body[1:-1]):
        if token == ",":
            yield part
            part = []
        else:
            part.append(token)
    if part:
        yield part


def _constraints(table: TableSnap, sql: str) -> None:
    # PRAGMA foreign_key_list lists keys in reverse declaration order.
    refs = iter(reversed(list(table["foreign_keys"].values())))
    table["foreign_keys"] = {}
    for part in _parts(sql):
        upper = [t.upper() for t in part]
        field = unquote(part[0])
        column = table["columns"].get(field)
        name = ""
        for i, token in enumerate(upper):
            if i and upper[i - 1] == "CONSTRAINT":
                name = unquote(part[i])
                continue
            if token == "PRIMARY" and (pk := table["primary_key"]):
                if name:
                    pk["name"] = name
            elif token == "AUTOINCREMENT" and column:
                column["type"] = "INTEGER AUTOINCREMENT"
            elif token == "CHECK":
                key = name or f"{table['name']}_check{len(table['checks'])}"
                table["checks"][key] = {"name": key, "expression": part[i + 1][1:-1].strip()}
            elif token == "UNIQUE":
                cols = (
                    [field]
                    if column is not None
                    else [unquote(t) for t in tokens(part[i + 1][1:-1]) if t != ","]
                )
                key = name or f"{table['name']}_{'_'.join(cols)}_key"
                table["uniques"][key] = {"name": key, "columns": cols}
            elif token == "REFERENCES":
                fk = next(refs, None)
                if not fk:
                    raise SchemaError("cannot identify SQLite foreign key")
                fk["name"] = name or fk["name"]
                if "DEFERRABLE" in upper and upper[upper.index("DEFERRABLE") - 1] != "NOT":
                    fk["deferrable"] = True
                    if "DEFERRED" in upper:
                        fk["initially_deferred"] = True
                table["foreign_keys"][fk["name"]] = fk
            elif token == "AS" and column and "generated" in column:
                column["generated"]["expression"] = part[i + 1][1:-1].strip()
            elif token == "COLLATE" and column:
                column["collation"] = unquote(part[i + 1])
            else:
                continue
            name = ""


async def _table(conn: Connection, name: str, sql: str) -> TableSnap:
    table = TableSnap(
        schema="main",
        name=name,
        columns={},
        primary_key=None,
        uniques={},
        checks={},
        foreign_keys={},
        indexes={},
    )
    # Ignore keywords inside the definition, including literals and column names.
    table_tokens = iter(tokens(sql))
    next(t for t in table_tokens if t.startswith("("))
    options = [t.upper() for t in table_tokens]
    if "STRICT" in options:
        table.setdefault("options", {})["strict"] = "true"
    if "WITHOUT" in options and "ROWID" in options:
        table.setdefault("options", {})["without_rowid"] = "true"
    primary: dict[int, str] = {}
    for row in await conn.fetch_dicts("SELECT * FROM pragma_table_xinfo(?)", [name]):
        key = str(row["name"])
        typ = str(row["type"]).upper() or "BLOB"
        if row["pk"]:
            primary[cast(int, row["pk"])] = key
        col = ColumnSnap(
            name=key,
            type=typ,
            not_null=bool(row["notnull"]),
            default=cast(str | None, row["dflt_value"]),
        )
        if row["hidden"] in (2, 3):
            col["generated"] = {"stored": row["hidden"] == 3, "expression": ""}
        table["columns"][key] = col
    if primary:
        keys = [primary[i] for i in sorted(primary)]
        table["primary_key"] = {"name": f"{name}_pkey", "columns": keys}
        if len(keys) == 1 and table["columns"][keys[0]]["type"] == "INTEGER":
            table["columns"][keys[0]]["not_null"] = True

    foreign: dict[int, ForeignKeySnap] = {}
    for row in await conn.fetch_dicts(
        "SELECT * FROM pragma_foreign_key_list(?) ORDER BY id, seq", [name]
    ):
        ident = cast(int, row["id"])
        target = str(row["table"])
        if ident not in foreign:
            remove, update = str(row["on_delete"]).lower(), str(row["on_update"]).lower()
            foreign[ident] = ForeignKeySnap(
                name="",
                columns=[],
                ref_schema="main",
                ref_table=target,
                ref_columns=[],
                on_delete=None if remove == "no action" else remove,
                on_update=None if update == "no action" else update,
            )
        fk = foreign[ident]
        fk["columns"].append(str(row["from"]))
        if row["to"] is None:
            pk = await conn.fetch(
                "SELECT name FROM pragma_table_info(?) WHERE pk=?",
                [target, cast(int, row["seq"]) + 1],
            )
            if not pk:
                raise SchemaError(f"missing referenced primary key on {target}")
            fk["ref_columns"].append(str(pk[0][0]))
        else:
            fk["ref_columns"].append(str(row["to"]))
        fk["name"] = f"{name}_{'_'.join(fk['columns'])}_fkey"
        table["foreign_keys"][str(ident)] = fk
    _constraints(table, sql)
    for idx, unique, definition in await conn.fetch(
        'SELECT i.name,i."unique",s.sql FROM pragma_index_list(?) i '
        "JOIN sqlite_schema s ON s.name=i.name WHERE i.origin='c'",
        [name],
    ):
        parts = list(tokens(str(definition)))
        group = next(t for t in parts if t.startswith("("))
        where = str(definition).split(group, 1)[1].strip()
        cols = await conn.fetch("SELECT name FROM pragma_index_info(?) ORDER BY seqno", [idx])
        index = IndexSnap(
            name=str(idx),
            unique=bool(unique),
            columns=[],
            where=where[5:].strip() if where else None,
        )
        if len(list(tokens(group[1:-1]))) == 2 * len(cols) - 1 and all(
            c[0] is not None for c in cols
        ):
            index["columns"] = [str(c[0]) for c in cols]
        else:
            index["expression"] = group[1:-1]
        table["indexes"][str(idx)] = index
    return table


async def introspect(conn: Connection, schemas: Sequence[str]) -> Snapshot:
    if set(schemas) != {"main"}:
        raise SchemaError("SQLite supports only the main schema")
    result = empty_snapshot("sqlite")
    rows = await conn.fetch(
        "SELECT name,sql FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*' "
        "AND name <> '__mizzle_migrations' ORDER BY name",
        [],
    )
    for name, sql in rows:
        if str(sql).upper().startswith("CREATE VIRTUAL TABLE"):
            raise SchemaError(f"SQLite virtual table {name} needs a custom migration")
        result["tables"][f"main.{name}"] = await _table(conn, str(name), str(sql))
    return result
