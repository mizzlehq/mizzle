"""``mizzle lsp``: a language server for .mizzle files, over stdin and stdout.

It shows the errors ``mizzle schema`` would give while you type, and formats the file. An
editor starts it; it needs nothing beyond the standard library.
"""

from __future__ import annotations

import functools
import json
import re
import sys
from collections.abc import Callable, Iterable
from importlib.metadata import version
from pathlib import PurePosixPath
from typing import BinaryIO, NamedTuple, cast
from urllib.parse import unquote, urlparse

from mizzle.core.errors import MizzleError

type Json = dict[str, object]
type _Send = Callable[[Json], None]

_LINE = re.compile(r"^.*?:(\d+): (.*)$", re.S)
_UNKNOWN = object()  # a method this server does not answer
_KEYWORDS = ("table", "view", "enum", "role")


def serve(inp: BinaryIO, out: BinaryIO) -> int:
    """Answer messages until the editor says exit. Returns the exit code."""
    docs: dict[str, str] = {}
    shut_down = False

    def send(message: Json) -> None:
        body = json.dumps({"jsonrpc": "2.0", **message}).encode()
        out.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        out.flush()

    while (body := _read(inp)) is not None:
        try:  # one bad frame is answered, not the end of the server (H24)
            message = cast(object, json.loads(body))
        except (ValueError, RecursionError) as exc:  # invalid or excessively nested JSON
            send({"id": None, "error": {"code": -32700, "message": f"parse error: {exc}"}})
            continue
        if not isinstance(message, dict):
            send({"id": None, "error": {"code": -32600, "message": "not a JSON object"}})
            continue
        message = cast(Json, message)
        method = message.get("method")
        params = cast(Json, message.get("params") or {})
        msg_id = message.get("id")
        try:
            result = _handle(method, params, docs, send)
        except Exception as exc:  # never let one bad message stop the server
            if msg_id is not None:
                send({"id": msg_id, "error": {"code": -32603, "message": str(exc)}})
            continue
        if method == "exit":
            return 0 if shut_down else 1
        shut_down = shut_down or method == "shutdown"
        if msg_id is not None and method is not None:
            if result is _UNKNOWN:
                error = {"code": -32601, "message": f"unknown method {method}"}
                send({"id": msg_id, "error": error})
            else:
                send({"id": msg_id, "result": result})
    return 1


def _handle(method: object, params: Json, docs: dict[str, str], send: _Send) -> object:
    doc = cast(Json, params.get("textDocument") or {})
    uri = cast(str, doc.get("uri", ""))
    match method:
        case "initialize":
            return {
                "capabilities": {
                    "textDocumentSync": 1,
                    "documentFormattingProvider": True,
                    "definitionProvider": True,
                    "completionProvider": {"triggerCharacters": ["@", ".", "(", ">", " "]},
                },
                "serverInfo": {"name": "mizzle", "version": version("mizzle")},
            }
        case "textDocument/didOpen":
            docs[uri] = cast(str, doc["text"])
            send(_diagnostics(uri, docs[uri]))
        case "textDocument/didChange":
            changes = cast(list[Json], params["contentChanges"])
            docs[uri] = cast(str, changes[-1]["text"])  # full sync: the whole text
            send(_diagnostics(uri, docs[uri]))
        case "textDocument/didClose":
            docs.pop(uri, None)
            send(_publish(uri, []))
        case "textDocument/formatting":
            return _format(uri, docs.get(uri))
        case "textDocument/completion":
            position = cast(dict[str, int], params["position"])
            return _completion(docs.get(uri, ""), position["line"], position["character"])
        case "textDocument/definition":
            position = cast(dict[str, int], params["position"])
            found = _definition(docs.get(uri, ""), position["line"], position["character"])
            return None if found is None else {"uri": uri, "range": found}
        case "shutdown":
            return None
        case _:
            return _UNKNOWN
    return None


def _read(inp: BinaryIO) -> bytes | None:
    """The body of the next message, None at the end of the input. A frame without a
    readable Content-Length has an empty body, which the caller answers as not JSON."""
    length = 0
    while True:
        line = inp.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        name, _, value = line.decode("ascii", "replace").partition(":")
        if name.strip().lower() == "content-length":
            digits = value.strip().lstrip("0")
            if not digits.isdigit() or len(digits) > len(str(sys.maxsize)):
                length = 0
            else:
                length = int(digits)
                if length > sys.maxsize:
                    length = 0
    return inp.read(length)


def _name(uri: str) -> str:
    return PurePosixPath(unquote(urlparse(uri).path)).name or "schema.mizzle"


def _dialect() -> str:
    # Read settings from the language server's own project. Never import user code.
    from mizzle.kit.config import load_config

    try:
        return load_config().dialect_name
    except (MizzleError, OSError):
        return "postgresql"


def _normalize_lines(text: str) -> str:
    # Editors send their original line endings. Positions exclude both CR and LF.
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _diagnostics(uri: str, text: str) -> Json:
    from mizzle.kit.dsl import to_python

    text = _normalize_lines(text)
    try:
        to_python(text, _name(uri), dialect=_dialect())
    except MizzleError as exc:
        found = _LINE.match(str(exc))
        line = int(found.group(1)) - 1 if found else 0
        message = found.group(2) if found else str(exc)
        lines = text.split("\n")
        width = _utf16(lines[line]) if 0 <= line < len(lines) else 0
        span = {"start": {"line": line, "character": 0}, "end": {"line": line, "character": width}}
        return _publish(
            uri, [{"range": span, "severity": 1, "source": "mizzle", "message": message}]
        )
    return _publish(uri, [])


def _publish(uri: str, diagnostics: list[Json]) -> Json:
    return {
        "method": "textDocument/publishDiagnostics",
        "params": {"uri": uri, "diagnostics": diagnostics},
    }


def _format(uri: str, text: str | None) -> list[Json] | None:
    from mizzle.kit.dsl import format_mizzle

    if text is None:
        return None
    try:
        formatted = format_mizzle(_normalize_lines(text), _name(uri), dialect=_dialect())
    except MizzleError:
        return None  # the error is already shown; leave the file as it is
    if formatted == text:
        return []
    lines = _normalize_lines(text).split("\n")
    end = {"line": len(lines) - 1, "character": _utf16(lines[-1])}
    return [{"range": {"start": {"line": 0, "character": 0}, "end": end}, "newText": formatted}]


def _utf16(text: str) -> int:
    """A length in UTF-16 code units, which LSP positions count."""
    return len(text.encode("utf-16-le")) // 2


# -- go to definition -------------------------------------------------------------------

type _Span = tuple[int, int, int]  # line, start, end (code points)
type _Tok = tuple[str, str, int, int]  # kind, text, start, end


def _tokens(line: str, parens: int = 0) -> list[_Tok]:
    """The tokens of a line that starts inside ``parens`` ( ), where -- is a comment."""
    from mizzle.kit.dsl import _scan  # pyright: ignore[reportPrivateUsage]

    return [
        (kind, m.group(), m.start(), m.end())
        for m in _scan(line, parens)
        if (kind := cast(str, m.lastgroup)) not in ("ws", "comment")
    ]


def _word(tok: _Tok) -> str:
    return tok[1][1:-1].replace("``", "`") if tok[0] == "quoted" else tok[1]


type _Key = tuple[str, ...]


def _chain(toks: list[_Tok], i: int) -> tuple[int, int]:
    """The first and last token of the dotted name (a.b.c) around token i."""
    first = last = i
    while first >= 2 and toks[first - 1][1] == "." and toks[first - 2][0] in ("name", "quoted"):
        first -= 2
    while (
        last + 2 < len(toks)
        and toks[last + 1][1] == "."
        and toks[last + 2][0] in ("name", "quoted")
    ):
        last += 2
    return first, last


class _Outline(NamedTuple):
    dialect: str
    # ("table", "view", "enum" or "role", name): where it is defined. A role may have the
    # name of a table.
    names: dict[tuple[str, _Key], _Span]
    columns: dict[tuple[_Key, str], _Span]  # (table, column): where the column is
    owner: list[_Key]  # per line: the table or view it is in (() outside one)

    @property
    def default_schema(self) -> str:
        return {"sqlite": "main", "mysql": "default"}.get(self.dialect, "public")

    def key(self, parts: list[str]) -> _Key:
        return tuple(parts[1:] if len(parts) == 2 and parts[0] == self.default_schema else parts)

    def find(self, parts: list[str], *first: str) -> _Span | None:
        """Where a name is defined, as one of the kinds ``first`` if it can be."""
        key = self.key(parts)
        return next((s for k in (*first, *_KEYWORDS) if (s := self.names.get((k, key)))), None)


def _outline(lines: list[str]) -> _Outline:
    from mizzle.kit.dsl import _carried  # pyright: ignore[reportPrivateUsage]

    found = _Outline(_dialect(), {}, {}, [])
    braces = parens = 0
    table: _Key = ()
    statement = ""
    carried = _carried("\n".join(lines))
    for n, line in enumerate(lines):
        toks = _tokens(line[carried[n] :], parens)  # columns only matter outside ( )
        starts_in_sql = parens > 0
        if not starts_in_sql and braces == 0 and toks and toks[0][1] in _KEYWORDS:
            statement = toks[0][1]
            table = ()
            if len(toks) > 1 and toks[1][0] in ("name", "quoted"):
                first, last = _chain(toks, 1)
                key = found.key([_word(t) for t in toks[first : last + 1 : 2]])
                found.names[statement, key] = (n, toks[first][2], toks[last][3])
                table = key if statement in ("table", "view") else ()
                # table users { id int @id }: a column on the header line (S12)
                brace = next((i for i, t in enumerate(toks) if t[1] == "{"), None)
                if table and brace is not None and brace + 1 < len(toks):
                    col = toks[brace + 1]
                    if col[0] in ("name", "quoted"):
                        found.columns.setdefault((table, _word(col)), (n, col[2], col[3]))
        elif (
            not starts_in_sql
            and braces == 1
            and table
            and toks
            and toks[0][0] in ("name", "quoted")
        ):
            found.columns.setdefault((table, _word(toks[0])), (n, toks[0][2], toks[0][3]))
        found.owner.append(table)
        for kind, text, _, _ in toks:
            if kind == "op" and text in "()":
                parens += 1 if text == "(" else -1
            elif kind == "op" and text in "{}" and parens == 0:
                braces += 1 if text == "{" else -1
                table = table if braces else ()
    return found


def _before(text: str) -> tuple[list[_Tok], list[_Tok], bool]:
    """What the end of ``text`` continues: the tokens of its line (from where the first open
    ( ) started, which may be lines up), the header of the { } it is in, and whether it is
    in a comment."""
    from mizzle.kit.dsl import _scan  # pyright: ignore[reportPrivateUsage]

    toks: list[_Tok] = []
    header: list[_Tok] = []
    parens, comment = 0, False
    for m in _scan(text):
        kind, word = cast(str, m.lastgroup), m.group()
        comment = kind == "comment" or (word.startswith("/*") and not word.endswith("*/"))
        if kind in ("ws", "comment"):
            continue
        tok = (kind, word, m.start(), m.end())
        if parens == 0 and word in ("\n", "{", "}"):
            if word != "\n":
                header = (header or toks) if word == "{" else []
            toks = [tok] if word == "}" else []
        elif kind != "nl":
            parens = max(parens + (word == "(") - (word == ")"), 0)
            toks.append(tok)
    return toks, header, comment


def _opened(toks: list[_Tok]) -> int | None:
    """The ( that is still open at the end of the tokens."""
    depth = 0
    for i in range(len(toks) - 1, -1, -1):
        depth += (toks[i][1] == ")") - (toks[i][1] == "(")
        if depth < 0:
            return i
    return None


def _definition(text: str, line: int, character: int) -> Json | None:
    lines = _normalize_lines(text).split("\n")
    if not 0 <= line < len(lines):
        return None
    src = lines[line]
    col = len(src.encode("utf-16-le")[: character * 2].decode("utf-16-le", errors="ignore"))
    toks = _tokens(src)
    at = next(
        (i for i, t in enumerate(toks) if t[0] in ("name", "quoted") and t[2] <= col <= t[3]), None
    )
    if at is None:
        return None
    outline = _outline(lines)
    columns, owner = outline.columns, outline.owner
    first, last = _chain(toks, at)
    parts = [_word(t) for t in toks[first : last + 1 : 2]]
    word = _word(toks[at])
    table = owner[line]
    found: _Span | None = None
    if first > 0 and toks[first - 1][1] == "->":  # -> users.id, -> users(id)
        calls = last + 1 < len(toks) and toks[last + 1][1] == "("
        if calls or len(parts) == 1:
            found = outline.find(parts)
        elif at == last:
            found = columns.get((outline.key(parts[:-1]), word))
        else:
            found = outline.find(parts[:-1])
    else:
        toks, header, _ = _before("\n".join([*lines[:line], src[: toks[at][3]]]))
        opened = _opened(toks)
        if opened is not None and opened >= 1 and toks[opened - 1][0] in ("name", "quoted"):
            ref_first, ref_last = _chain(toks, opened - 1)
            if ref_first > 0 and toks[ref_first - 1][1] == "->":  # -> users(id, ...)
                ref = [_word(t) for t in toks[ref_first : ref_last + 1 : 2]]
                table = outline.key(ref)
        if opened is None and len(toks) > 1:  # a column's type, or a definition's own name
            found = outline.find(parts, "enum" if header else toks[0][1])
            found = found or columns.get((table, word))
        elif opened and [t[1] for t in toks[opened - 2 : opened]] == ["@", "to"]:
            found = outline.find(parts, "role")
        else:  # in ( ), or a column's own name
            found = columns.get((table, word)) or outline.find(parts)
    if found is None:
        return None
    n, start, end = found
    return {
        "start": {"line": n, "character": _utf16(lines[n][:start])},
        "end": {"line": n, "character": _utf16(lines[n][:end])},
    }


# -- completion ---------------------------------------------------------------------------

# CompletionItemKind numbers from the LSP spec.
_FIELD, _CLASS, _PROPERTY, _VALUE, _ENUM, _KEYWORD, _ENUM_MEMBER, _TYPE = (
    5,
    7,
    10,
    12,
    13,
    14,
    20,
    25,
)
_INDEX_METHODS = ("btree", "hash", "gist", "spgist", "gin", "brin")


@functools.cache
def _types(dialect: str = "postgresql") -> tuple[str, ...]:
    """Every type name the reader builds a mizzle.pg column for."""
    from mizzle import pg
    from mizzle.kit.dsl import _ALIASES, _builtin  # pyright: ignore[reportPrivateUsage]

    if dialect == "sqlite":
        return (
            "blob",
            "bool",
            "boolean",
            "date",
            "int",
            "integer",
            "json",
            "real",
            "serial",
            "text",
            "timestamp",
            "timestamptz",
            "untyped",
        )
    if dialect == "mysql":
        from mizzle import mysql
        from mizzle.kit.dsl import _MYSQL_TYPES  # pyright: ignore[reportPrivateUsage]

        names = {*mysql.__all__, *_ALIASES, "timestamptz"}
        built = (n for n in names if _builtin(n, [], None, mysql) is not None)
        return tuple(sorted({*built, *_MYSQL_TYPES}))
    names = {*pg.__all__, *_ALIASES, "timestamptz", "timetz"}
    return tuple(sorted(n for n in names if _builtin(n, [], None) is not None))


def _quote(word: str) -> str:
    """A name as the file writes it: `Odd Name` needs its backticks."""
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", word):
        return word
    return "`" + word.replace("`", "``") + "`"


def _item(label: str, kind: int, written: str) -> Json:
    item: Json = {"label": label, "kind": kind}
    if written != label:
        item["insertText"] = written
    return item


def _names(keys: Iterable[_Key], kind: int) -> list[Json]:
    return [_item(".".join(k), kind, ".".join(map(_quote, k))) for k in sorted(keys)]


def _items(labels: Iterable[str], kind: int) -> list[Json]:
    return [_item(label, kind, _quote(label)) for label in sorted(set(labels))]


def _completion(text: str, line: int, character: int) -> list[Json]:
    items = _completions(text, line, character)
    lines = _normalize_lines(text).split("\n")
    if not items or not 0 <= line < len(lines):
        return items
    src = lines[line].encode("utf-16-le")
    prefix = src[: character * 2].decode("utf-16-le", errors="ignore")
    if not (tick := re.search(r"`[A-Za-z0-9_]*$", prefix)):
        return items
    before = "\n".join([*lines[:line], prefix[: tick.start() + 1]])
    toks, _, _ = _before(before)
    if toks and toks[-1][3] == len(before):
        return []  # right after a closed name
    # A backtick opened the name already: write the rest of it, with one at the end.
    end = "" if src[character * 2 :].decode("utf-16-le", errors="ignore").startswith("`") else "`"
    names = [item for item in items if item["kind"] in (_FIELD, _CLASS, _ENUM)]
    for item in names:
        written = str(item.get("insertText", item["label"]))
        parts = [m[1] or m[2] for m in re.finditer(r"`((?:[^`]|``)*)`|([^.`]+)", written)]
        item["insertText"] = "`.`".join(parts) + end
    return names


def _completions(text: str, line: int, character: int) -> list[Json]:
    from mizzle.kit import dsl

    lines = _normalize_lines(text).split("\n")
    if not 0 <= line < len(lines):
        return []
    src = lines[line]
    prefix = src[
        : len(src.encode("utf-16-le")[: character * 2].decode("utf-16-le", errors="ignore"))
    ]
    before = prefix.rstrip("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
    outline = _outline(lines)
    table = outline.owner[line]
    toks, header, comment = _before("\n".join([*lines[:line], before]))
    if comment:
        return []
    sqlite = outline.dialect == "sqlite"
    own = outline.dialect in ("sqlite", "mysql")
    keywords = {"sqlite": ("table",), "mysql": ("table", "enum")}.get(outline.dialect, _KEYWORDS)
    if not header and not toks:
        return _items(keywords, _KEYWORD)
    statement = (header or toks)[0][1]
    if statement not in keywords:
        return []

    # The @@ rules of this table or view, and the @ attributes that may stand here.
    rules: Iterable[str] = ()
    if header and statement == "table":
        rules = [r for r in dsl._DIRECTIVES if not (own and r in ("rls", "policy"))]  # pyright: ignore[reportPrivateUsage]
    elif "@materialized" in "".join(t[1] for t in header):
        rules = dsl._VIEW_DIRECTIVES  # pyright: ignore[reportPrivateUsage]
    rule = toks[1][1] if len(toks) > 1 and toks[0][1] == "@@" else ""
    allowed: set[str] = set()
    if rule in rules:
        place, allowed = rule, dsl._DIRECTIVES[rule]  # pyright: ignore[reportPrivateUsage]
    elif not header:
        place = statement
        allowed = {
            "table": dsl._TABLE_ATTRS,  # pyright: ignore[reportPrivateUsage]
            "view": dsl._VIEW_ATTRS,  # pyright: ignore[reportPrivateUsage]
            "role": dsl._ROLE_ATTRS,  # pyright: ignore[reportPrivateUsage]
        }.get(statement, allowed)
    else:
        place = "column"
        if statement == "table" and not rule:
            allowed = dsl._COLUMN_ATTRS  # pyright: ignore[reportPrivateUsage]

    def columns_of(key: _Key) -> list[Json]:
        return _items((c for t, c in outline.columns if t == key), _FIELD)

    def chain_before(i: int) -> tuple[_Key, bool]:
        """The dotted name ending at token i, and whether -> comes before it."""
        first, _ = _chain(toks, i)
        name = outline.key([_word(t) for t in toks[first : i + 1 : 2]])
        return name, first > 0 and toks[first - 1][1] == "->"

    opened = _opened(toks)
    if opened is not None:
        head = toks[:opened]
        if len(head) >= 2 and head[-2][1] in ("@", "@@"):
            marker, attr = head[-2][1], head[-1][1]
            if marker == "@@":
                keyed = attr in rules and attr in ("id", "unique", "index", "foreign_key")
                return columns_of(table) if keyed else []
            if attr not in allowed or (attr == "using" and place != "index"):
                return []  # @using(...) of a policy is SQL
            choices: dict[str, Iterable[str]] = {
                "on_delete": dsl._ACTIONS,  # pyright: ignore[reportPrivateUsage]
                "on_update": dsl._ACTIONS,  # pyright: ignore[reportPrivateUsage]
                "using": ("btree",) if sqlite else _INDEX_METHODS,
                "for": dsl._COMMANDS,  # pyright: ignore[reportPrivateUsage]
                "check_option": ("local", "cascaded"),
                "identity": ("always", "by_default"),
            }
            return _items(choices.get(attr, ()), _VALUE)
        if head and head[-1][0] in ("name", "quoted"):
            name, referenced = chain_before(len(head) - 1)
            return columns_of(name) if referenced else []
        return []
    last = toks[-1][1] if toks else ""
    if last == "->":
        return _names((k for kind, k in outline.names if kind == "table"), _CLASS)
    if last == "." and len(toks) >= 2 and toks[-2][0] in ("name", "quoted"):
        name, referenced = chain_before(len(toks) - 2)
        if not referenced:
            return []
        # Default-schema tables are indexed by their unqualified name.
        schema = () if name == (outline.default_schema,) else name
        schema_tables = (k[-1] for kind, k in outline.names if kind == "table" and k[:-1] == schema)
        return columns_of(name) + _items(schema_tables, _CLASS)
    if last == "@@" and len(toks) == 1:
        return _items(rules, _PROPERTY)
    if last == "@":  # leave out what the database of the project refuses
        refused = dsl._REFUSED[outline.dialect].get(place, set[str]())  # pyright: ignore[reportPrivateUsage]
        return _items(allowed - refused, _PROPERTY)
    if (
        header
        and statement in ("table", "view")
        and len(toks) == 1
        and toks[0][0] in ("name", "quoted")
        and before.removesuffix("`").endswith((" ", "\t"))
    ):  # a column's type
        enums = (k for kind, k in outline.names if kind == "enum")
        return _items(_types(outline.dialect), _TYPE) + _names(enums, _ENUM)
    return []
