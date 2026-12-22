"""Read SQLite catalog metadata plus the expressions SQLite keeps only in CREATE SQL."""

from __future__ import annotations

import re
import sqlite3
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
from mizzle.dialects.sqlite.migrations import trimmed
from mizzle.dialects.sqlite.types import identifier_key, rowid_column

# SQLite skips a byte order mark at the start of a token; inside a word it is a letter.
_TOKEN = re.compile(
    r"""--[^\n]*|/\*.*?\*/|'(?:''|[^'])*'|"(?:""|[^"])*"|`(?:``|[^`])*`|\[[^\]]*\]|\ufeff|[\w$\x80-\U0010ffff]+|[^\s]""",
    re.S,
)


def standalone_comments(text: str) -> Iterator[tuple[int, int]]:
    """Whole-line comments outside SQLite strings and quoted identifiers."""
    for match in _TOKEN.finditer(text):
        if match[0].startswith("--"):
            start = text.rfind("\n", 0, match.start()) + 1
            if not text[start : match.start()].strip():
                yield start, match.end()


def semicolons(text: str) -> Iterator[int]:
    """The end of each ``;`` outside strings, quoted names and comments."""
    return (m.end() for m in _TOKEN.finditer(text) if m[0] == ";")


_CRLF = re.compile(_TOKEN.pattern + r"|\r\n", re.S)
_QUOTES = tuple("'\"`[")


def newlines(sql: str) -> str:
    """``sql`` with a plain newline for each CRLF, except in strings and quoted names."""

    def one(match: re.Match[str]) -> str:
        text = match[0]
        return text if text.startswith(_QUOTES) else text.replace("\r\n", "\n")

    return _CRLF.sub(one, sql) if "\r\n" in sql else sql


def loses_carriage_return(sql: str) -> bool:
    """Whether a string holds a CRLF, which a migration file reads back as a newline."""
    return "\r\n" in sql and any(
        "\r\n" in m[0] and m[0].startswith(_QUOTES) for m in _TOKEN.finditer(sql)
    )


def spell_carriage_returns(sql: str) -> str:
    """``sql`` with each CRLF of a string as ``char(13, 10)``, which a file can hold."""

    def spell(match: re.Match[str]) -> str:
        text = match[0]
        if not text.startswith("'") or "\r\n" not in text:
            return text
        return "(" + text.replace("\r\n", "' || char(13, 10) || '") + ")"

    return _TOKEN.sub(spell, sql)


def one_form(sql: str) -> str:
    """``sql`` with the line ends that a migration file can hold."""
    return spell_carriage_returns(newlines(sql))


def numbered_parameters(sql: str) -> str:
    """SQLite treats $2 as a name, assigned a slot by order of appearance."""

    def positional(match: re.Match[str]) -> str:
        token = match[0]
        return "?" + token[1:] if token.startswith("$") and token[1:].isdecimal() else token

    # Leave quoted strings, comments and identifiers containing dollar signs alone.
    return _TOKEN.sub(positional, sql)


def _spans(sql: str) -> Iterator[tuple[str, int]]:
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
                yield sql[start : match.end()], match.end()
        elif not depth and word != "\ufeff" and not word.startswith(("--", "/*")):
            yield word, match.end()


def tokens(sql: str) -> Iterator[str]:
    for token, _ in _spans(sql):
        yield token


def unquote(name: str) -> str:
    if name.startswith(('"', "'", "`", "[")):
        return name[1:-1].replace(name[-1] * 2, name[-1])
    return name


TRANSACTION_COMMANDS = frozenset({"BEGIN", "END", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE"})


def statement_command(sql: str) -> str:
    return next((w.upper() for w in tokens(sql) if w != ";"), "")


def _default(text: str | None) -> str | None:
    # In DEFAULT name (without parentheses), SQLite treats a bare identifier
    # as a string. It would become a column reference in DEFAULT (name).
    if text is None or text.upper() in (
        "TRUE",
        "FALSE",
        "NULL",
        "CURRENT_TIMESTAMP",
        "CURRENT_DATE",
        "CURRENT_TIME",
    ):
        return text
    if _TOKEN.fullmatch(text) and (text.startswith(('"', "`", "[")) or text.isidentifier()):
        return "'" + unquote(text).replace("'", "''") + "'"
    return text


def key_parts(sql: str) -> Iterator[list[str]]:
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
    columns = {identifier_key(n): n for n in table["columns"]}
    for part in key_parts(sql):
        upper = [t.upper() for t in part]
        field = unquote(part[0])
        # A quoted column named "UNIQUE" can coexist with UNIQUE(a, b).
        table_constraint = upper[0] in {"CONSTRAINT", "PRIMARY", "CHECK", "UNIQUE", "FOREIGN"}
        column = None if table_constraint else table["columns"].get(field)
        if any(upper[i : i + 2] == ["ON", "CONFLICT"] for i in range(len(part))):
            table["sqlite_unsupported"] = "ON CONFLICT"
        name = ""
        for i, token in enumerate(upper):
            if i and upper[i - 1] == "CONSTRAINT":
                name = unquote(part[i])
                continue
            if token == "PRIMARY" and (pk := table["primary_key"]):
                if name:
                    pk["name"] = name
                if upper[i + 1 : i + 3] == ["KEY", "DESC"]:
                    table["sqlite_unsupported"] = "PRIMARY KEY DESC"
                if i + 2 < len(part) and part[i + 2].startswith("("):
                    modifiers = {t.upper() for t in tokens(part[i + 2][1:-1])}
                    if "AUTOINCREMENT" in modifiers:
                        table["columns"][pk["columns"][0]]["type"] = "INTEGER AUTOINCREMENT"
                    if modifiers & {"COLLATE", "DESC"}:
                        table["sqlite_unsupported"] = (
                            "a primary key with sort or collation modifiers"
                        )
            elif token == "AUTOINCREMENT" and column:
                column["type"] = "INTEGER AUTOINCREMENT"
            elif token == "CHECK":
                key = name or f"{table['name']}_check{len(table['checks'])}"
                if key in table["checks"]:
                    table["sqlite_unsupported"] = "duplicate CHECK constraint names"
                table["checks"][key] = {"name": key, "expression": part[i + 1][1:-1].strip()}
            elif token == "UNIQUE":
                cols = [field]
                if column is None:
                    keys = list(key_parts(part[i + 1]))
                    if any(len(k) > 1 for k in keys):
                        table["sqlite_unsupported"] = (
                            "a UNIQUE key with sort or collation modifiers"
                        )
                    cols = [columns[identifier_key(unquote(k[0]))] for k in keys]
                key = name or f"{table['name']}_{'_'.join(cols)}_key"
                if key in table["uniques"]:
                    table["sqlite_unsupported"] = "duplicate UNIQUE constraint names"
                table["uniques"][key] = {"name": key, "columns": cols}
            elif token == "REFERENCES":
                fk = next(refs, None)
                if not fk:
                    raise SchemaError("cannot identify SQLite foreign key")
                fk["name"] = name or fk["name"]
                # One column may have multiple REFERENCES clauses.
                end = next(
                    (j for j in range(i + 1, len(part)) if upper[j] == "REFERENCES"), len(part)
                )
                clause = upper[i:end]
                if "DEFERRABLE" in clause and clause[clause.index("DEFERRABLE") - 1] != "NOT":
                    fk["deferrable"] = True
                    if "DEFERRED" in clause:
                        fk["initially_deferred"] = True
                if fk["name"] in table["foreign_keys"]:
                    table["sqlite_unsupported"] = "duplicate foreign key names"
                table["foreign_keys"][fk["name"]] = fk
            elif token == "AS" and column and "generated" in column:
                column["generated"]["expression"] = part[i + 1][1:-1].strip()
            elif token == "COLLATE" and column:
                column["collation"] = unquote(part[i + 1])
            elif token not in {"NOT", "NULL", "DEFAULT"}:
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
    for row in await conn.fetch_dicts("SELECT * FROM pragma_table_xinfo(?, 'main')", [name]):
        key = str(row["name"])
        typ = str(row["type"]).upper()
        if row["pk"]:
            primary[cast(int, row["pk"])] = key
        col = ColumnSnap(
            name=key,
            type=typ,
            not_null=bool(row["notnull"]),
            default=_default(cast(str | None, row["dflt_value"])),
        )
        if row["hidden"] in (2, 3):
            col["generated"] = {"stored": row["hidden"] == 3, "expression": ""}
        table["columns"][key] = col
    if primary:
        keys = [primary[i] for i in sorted(primary)]
        table["primary_key"] = {"name": f"{name}_pkey", "columns": keys}

    columns = {identifier_key(n): n for n in table["columns"]}
    foreign: dict[int, ForeignKeySnap] = {}
    for row in await conn.fetch_dicts(
        "SELECT * FROM pragma_foreign_key_list(?, 'main') ORDER BY id, seq", [name]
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
        fk["columns"].append(columns[identifier_key(str(row["from"]))])
        if row["to"] is None:
            pk = await conn.fetch(
                "SELECT name FROM pragma_table_info(?, 'main') WHERE pk=?",
                [target, cast(int, row["seq"]) + 1],
            )
            if pk:
                fk["ref_columns"].append(str(pk[0][0]))
            else:  # a missing table, or one without a primary key
                table["sqlite_unsupported"] = "a reference to a missing primary key"
        else:
            fk["ref_columns"].append(str(row["to"]))
        fk["name"] = f"{name}_{'_'.join(fk['columns'])}_fkey"
        table["foreign_keys"][str(ident)] = fk
    _constraints(table, sql)
    if (alias := rowid_column(table)) is not None:
        table["columns"][alias]["not_null"] = True
    for idx, unique, definition in await conn.fetch(
        """SELECT i.name,i."unique",s.sql FROM pragma_index_list(?, 'main') i """
        "JOIN main.sqlite_schema s ON s.name=i.name AND s.type='index' WHERE i.origin='c'",
        [name],
    ):
        parts = _spans(str(definition))
        group = next(t for t, _ in parts if t.startswith("("))
        where = next((end for token, end in parts if token.upper() == "WHERE"), None)
        cols = await conn.fetch(
            "SELECT name FROM pragma_index_info(?, 'main') ORDER BY seqno", [idx]
        )
        index = IndexSnap(
            name=str(idx),
            unique=bool(unique),
            columns=[],
            where=str(definition)[where:].strip() if where else None,
        )
        if len(list(tokens(group[1:-1]))) == 2 * len(cols) - 1 and all(
            c[0] is not None for c in cols
        ):
            index["columns"] = [str(c[0]) for c in cols]
        else:
            index["expression"] = group[1:-1]
        table["indexes"][str(idx)] = index
    return trimmed(table)


def _virtual(sql: str) -> tuple[str, str]:
    """The module of a CREATE VIRTUAL TABLE and its FTS ``content`` option, if any."""
    words = list(tokens(sql))
    at = [w.upper() for w in words].index("USING") + 1
    for part in key_parts(words[at + 1]) if words[at + 1 :] else ():
        if len(part) == 3 and part[0].lower() == "content" and part[1] == "=":
            return unquote(words[at]), unquote(part[2])
    return unquote(words[at]), ""


async def introspect(conn: Connection, schemas: Sequence[str]) -> Snapshot:
    if set(schemas) != {"main"}:
        raise SchemaError("SQLite supports only the main schema")
    result = empty_snapshot("sqlite")
    rows = await conn.fetch(
        "SELECT name,sql,rootpage=0 FROM main.sqlite_schema WHERE type='table' "
        "AND name NOT GLOB 'sqlite_*' AND name <> '__mizzle_migrations' ORDER BY name",
        [],
    )
    # Virtual tables (FTS5, R*Tree...) and the shadow tables that store them are not
    # managed: custom migrations create them (pull warns).
    virtual = {identifier_key(str(name)): _virtual(str(sql)) for name, sql, v in rows if v}
    shadow: set[str] = set()
    modules: set[str] = set()
    if sqlite3.sqlite_version_info >= (3, 37):
        listed = await conn.fetch(
            "SELECT name FROM pragma_table_list WHERE schema='main' AND type='shadow'", []
        )
        shadow = {identifier_key(str(row[0])) for row in listed}
        loaded = await conn.fetch("SELECT name FROM pragma_module_list", [])
        modules = {identifier_key(str(row[0])) for row in loaded}
    # SQLite before 3.37 cannot list shadow tables, and no version can while the module (an
    # extension such as sqlite-vec) is not loaded: fall back to the name prefix, which also
    # hides a user table named like "<virtual table>_...".
    prefixes = tuple(f"{n}_" for n, (m, _) in virtual.items() if identifier_key(m) not in modules)
    shadow |= {k for name, _, _ in rows if (k := identifier_key(str(name))).startswith(prefixes)}
    # FTS makes no <name>_content table when the user's own table is its external content.
    shadow -= {
        f"{n}_content" for n, (_, c) in virtual.items() if identifier_key(c) == f"{n}_content"
    }
    for name, sql, is_virtual in rows:
        if is_virtual or identifier_key(str(name)) in shadow:
            continue
        result["tables"][f"main.{name}"] = await _table(conn, str(name), str(sql))
    tables = {identifier_key(t["name"]): t for t in result["tables"].values()}
    for table in tables.values():
        for fk in table["foreign_keys"].values():
            target = tables.get(identifier_key(fk["ref_table"]))
            if target is None:
                table["sqlite_unsupported"] = "a reference to a missing table"
                continue
            fk["ref_table"] = target["name"]
            columns = {identifier_key(n): n for n in target["columns"]}
            if any(identifier_key(c) not in columns for c in fk["ref_columns"]):
                table["sqlite_unsupported"] = "a reference to a missing column"
                continue
            fk["ref_columns"] = [columns[identifier_key(c)] for c in fk["ref_columns"]]
    return result
