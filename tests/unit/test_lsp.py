import io
import json
import subprocess
import sys
from typing import cast

from mizzle.kit.lsp import serve

URI = "file:///work/db/app.mizzle"


def frame(message: dict[str, object]) -> bytes:
    body = json.dumps({"jsonrpc": "2.0", **message}).encode()
    return f"Content-Length: {len(body)}\r\n\r\n".encode() + body


def replies(data: bytes) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    while data:
        head, _, data = data.partition(b"\r\n\r\n")
        length = int(head.split(b":")[1])
        found.append(cast(dict[str, object], json.loads(data[:length])))
        data = data[length:]
    return found


def session(*messages: dict[str, object]) -> tuple[int, list[dict[str, object]]]:
    out = io.BytesIO()
    code = serve(io.BytesIO(b"".join(map(frame, messages))), out)
    return code, replies(out.getvalue())


def opened(text: str) -> dict[str, object]:
    doc = {"uri": URI, "languageId": "mizzle", "version": 1, "text": text}
    return {"method": "textDocument/didOpen", "params": {"textDocument": doc}}


def test_an_editor_session() -> None:
    changed = {"textDocument": {"uri": URI, "version": 2}, "contentChanges": [{"text": "x"}]}
    fmt = {"textDocument": {"uri": URI}, "options": {"tabSize": 2, "insertSpaces": True}}
    code, got = session(
        {"id": 1, "method": "initialize", "params": {"capabilities": {}}},
        {"method": "initialized", "params": {}},
        opened("table t {\n  a integer @nope\n}\n"),
        {
            "method": "textDocument/didChange",
            "params": {**changed, "contentChanges": [{"text": "table t {\n      a   integer\n}"}]},
        },
        {"id": 2, "method": "textDocument/formatting", "params": fmt},
        {"id": 3, "method": "textDocument/hover", "params": {}},
        {"id": 4, "method": "shutdown"},
        {"method": "exit"},
    )
    assert code == 0
    init, bad, good, edits, unknown, shutdown = got
    assert cast(dict[str, object], init["result"])["capabilities"] == {
        "textDocumentSync": 1,
        "documentFormattingProvider": True,
    }
    # The error, on its line, without the file name in front.
    [diagnostic] = cast(
        list[dict[str, object]], cast(dict[str, object], bad["params"])["diagnostics"]
    )
    assert diagnostic["message"] == "unknown attribute @nope on column 'a'"
    assert diagnostic["range"] == {
        "start": {"line": 1, "character": 0},
        "end": {"line": 1, "character": 17},
    }
    assert cast(dict[str, object], good["params"])["diagnostics"] == []
    assert edits["result"] == [
        {
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 1}},
            "newText": "table t {\n  a integer\n}\n",
        }
    ]
    assert cast(dict[str, object], unknown["error"])["code"] == -32601
    assert shutdown == {"jsonrpc": "2.0", "id": 4, "result": None}


def test_a_file_with_an_error_is_not_formatted() -> None:
    fmt = {"textDocument": {"uri": URI}, "options": {}}
    _, got = session(
        opened("table t {\n  a integer @nope\n}\n"),
        {"id": 1, "method": "textDocument/formatting", "params": fmt},
    )
    assert got[-1] == {"jsonrpc": "2.0", "id": 1, "result": None}


def test_exit_without_shutdown_is_code_1() -> None:
    assert session({"method": "exit"})[0] == 1


def test_the_cli_runs_the_server() -> None:
    data = (
        frame({"id": 1, "method": "initialize", "params": {}})
        + frame({"id": 2, "method": "shutdown"})
        + frame({"method": "exit"})
    )
    done = subprocess.run(
        [sys.executable, "-c", "from mizzle.kit.cli import main; raise SystemExit(main(['lsp']))"],
        input=data,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert [r["id"] for r in replies(done.stdout)] == [1, 2]
