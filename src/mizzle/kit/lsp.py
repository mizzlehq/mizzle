"""``mizzle lsp``: a language server for .mizzle files, over stdin and stdout.

It shows the errors ``mizzle schema`` would give while you type, and formats the file. An
editor starts it; it needs nothing beyond the standard library.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from importlib.metadata import version
from pathlib import PurePosixPath
from typing import BinaryIO, cast
from urllib.parse import unquote, urlparse

from mizzle.core.errors import MizzleError

type Json = dict[str, object]
type _Send = Callable[[Json], None]

_LINE = re.compile(r"^.*?:(\d+): (.*)$", re.S)
_UNKNOWN = object()  # a method this server does not answer


def serve(inp: BinaryIO, out: BinaryIO) -> int:
    """Answer messages until the editor says exit. Returns the exit code."""
    docs: dict[str, str] = {}
    shut_down = False

    def send(message: Json) -> None:
        body = json.dumps({"jsonrpc": "2.0", **message}).encode()
        out.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        out.flush()

    while (message := _read(inp)) is not None:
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
        case "textDocument/definition":
            position = cast(dict[str, int], params["position"])
            found = _definition(docs.get(uri, ""), position["line"], position["character"])
            return None if found is None else {"uri": uri, "range": found}
        case "shutdown":
            return None
        case _:
            return _UNKNOWN
    return None


def _read(inp: BinaryIO) -> Json | None:
    length = 0
    while True:
        line = inp.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        name, _, value = line.decode("ascii").partition(":")
        if name.strip().lower() == "content-length":
            length = int(value)
    return cast(Json, json.loads(inp.read(length)))


def _name(uri: str) -> str:
    return PurePosixPath(unquote(urlparse(uri).path)).name or "schema.mizzle"


def _diagnostics(uri: str, text: str) -> Json:
    from mizzle.kit.dsl import to_python

    try:
        to_python(text, _name(uri))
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
        formatted = format_mizzle(text, _name(uri))
    except MizzleError:
        return None  # the error is already shown; leave the file as it is
    if formatted == text:
        return []
    lines = text.split("\n")
    end = {"line": len(lines) - 1, "character": _utf16(lines[-1])}
    return [{"range": {"start": {"line": 0, "character": 0}, "end": end}, "newText": formatted}]


def _utf16(text: str) -> int:
    """A length in UTF-16 code units, which LSP positions count."""
    return len(text.encode("utf-16-le")) // 2


# -- go to definition -------------------------------------------------------------------

type _Span = tuple[int, int, int]  # line, start, end (code points)
type _Tok = tuple[str, str, int, int]  # kind, text, start, end


def _tokens(line: str) -> list[_Tok]:
    from mizzle.kit.dsl import _TOKEN  # pyright: ignore[reportPrivateUsage]

    return [
        (kind, m.group(), m.start(), m.end())
        for m in _TOKEN.finditer(line)
        if (kind := cast(str, m.lastgroup)) not in ("ws", "comment")
    ]


def _word(tok: _Tok) -> str:
    return tok[1][1:-1].replace("``", "`") if tok[0] == "quoted" else tok[1]


def _key(parts: list[str]) -> str:
    """A table or enum name as one key; public is the default schema."""
    return ".".join(parts[1:] if len(parts) == 2 and parts[0] == "public" else parts)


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


def _symbols(lines: list[str]) -> tuple[dict[str, _Span], dict[tuple[str, str], _Span], list[str]]:
    """Where each table, view, enum and role is named, where each column is, and the table
    each line is in."""
    names: dict[str, _Span] = {}
    columns: dict[tuple[str, str], _Span] = {}
    owner: list[str] = []
    braces = parens = 0
    table = ""
    for n, line in enumerate(lines):
        toks = _tokens(line)
        starts_in_sql = parens > 0
        if (
            not starts_in_sql
            and braces == 0
            and len(toks) > 1
            and toks[0][1] in ("table", "view", "enum", "role")
        ):
            first, last = _chain(toks, 1)
            names[_key([_word(t) for t in toks[first : last + 1 : 2]])] = (
                n,
                toks[first][2],
                toks[last][3],
            )
            table = _key([_word(t) for t in toks[first : last + 1 : 2]])
            table = table if toks[0][1] in ("table", "view") else ""
        elif (
            not starts_in_sql
            and braces == 1
            and table
            and toks
            and toks[0][0] in ("name", "quoted")
        ):
            columns.setdefault((table, _word(toks[0])), (n, toks[0][2], toks[0][3]))
        owner.append(table)
        for kind, text, _, _ in toks:
            if kind == "op" and text in "()":
                parens += 1 if text == "(" else -1
            elif kind == "op" and text in "{}" and parens == 0:
                braces += 1 if text == "{" else -1
                table = table if braces else ""
    return names, columns, owner


def _definition(text: str, line: int, character: int) -> Json | None:
    lines = text.split("\n")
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
    names, columns, owner = _symbols(lines)
    first, last = _chain(toks, at)
    parts = [_word(t) for t in toks[first : last + 1 : 2]]
    word = _word(toks[at])
    table = owner[line]
    found: _Span | None = None
    if first > 0 and toks[first - 1][1] == "->":  # -> users.id, -> users(id)
        calls = last + 1 < len(toks) and toks[last + 1][1] == "("
        if calls or len(parts) == 1:
            found = names.get(_key(parts))
        elif at == last:
            found = columns.get((_key(parts[:-1]), word))
        else:
            found = names.get(_key(parts[:-1]))
    else:
        depth, opened = 0, None  # the ( the cursor is inside, on this line
        for i in range(at - 1, -1, -1):
            depth += (toks[i][1] == ")") - (toks[i][1] == "(")
            if depth < 0:
                opened = i
                break
        if opened is not None and opened >= 1 and toks[opened - 1][0] in ("name", "quoted"):
            ref_first, ref_last = _chain(toks, opened - 1)
            if ref_first > 0 and toks[ref_first - 1][1] == "->":  # -> users(id, ...)
                ref = [_word(t) for t in toks[ref_first : ref_last + 1 : 2]]
                table = _key(ref)
        in_type = opened is None and at > 0  # a column's type: an enum (or a table)
        if in_type:
            found = names.get(_key(parts)) or columns.get((table, word))
        else:  # in ( ), or a column's own name
            found = columns.get((table, word)) or names.get(_key(parts))
    if found is None:
        return None
    n, start, end = found
    return {
        "start": {"line": n, "character": _utf16(lines[n][:start])},
        "end": {"line": n, "character": _utf16(lines[n][:end])},
    }
