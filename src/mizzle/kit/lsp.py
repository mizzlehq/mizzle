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
                "capabilities": {"textDocumentSync": 1, "documentFormattingProvider": True},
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
