import io
import json
import re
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
        "definitionProvider": True,
        "completionProvider": {"triggerCharacters": ["@", ".", "(", ">", " "]},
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


BLOG = """enum role { admin, editor, reader }
enum shop.`Kind` { a }

table users {
  id    serial @id
  role  role   @default(reader)
  kind  shop.`Kind`?
}

table posts {
  id        serial  @id
  author_id integer -> users.id @on_delete(cascade)
  editor_id integer -> public.users.id
  @@index(author_id)
  @@foreign_key(author_id, editor_id) -> users(id, id)
}
"""


def definition(line: int, word: str, nth: int = 0) -> tuple[int, str] | None:
    """Ctrl+click on the nth `word` of a line: the line and text of where it goes."""
    lines = BLOG.split("\n")
    words = [m.start() for m in re.finditer(rf"(?<![\w`]){re.escape(word)}(?![\w`])", lines[line])]
    at = words[nth]
    request = {"textDocument": {"uri": URI}, "position": {"line": line, "character": at + 1}}
    _, got = session(
        opened(BLOG), {"id": 1, "method": "textDocument/definition", "params": request}
    )
    found = cast(dict[str, object] | None, got[-1]["result"])
    if found is None:
        return None
    assert found["uri"] == URI
    span = cast(dict[str, dict[str, int]], found["range"])
    start, end = span["start"], span["end"]
    assert start["line"] == end["line"]
    return start["line"], lines[start["line"]][start["character"] : end["character"]]


def test_go_to_definition() -> None:
    assert definition(11, "users") == (3, "users")  # -> users.id: the table
    assert definition(11, "id") == (4, "id")  # -> users.id: the column
    assert definition(12, "users") == (3, "users")  # public.users is users
    assert definition(12, "id") == (4, "id")
    assert definition(5, "role", 1) == (0, "role")  # a column's type: the enum
    assert definition(6, "`Kind`") == (1, "shop.`Kind`")
    assert definition(13, "author_id") == (11, "author_id")  # @@index(author_id)
    assert definition(14, "editor_id") == (12, "editor_id")  # @@foreign_key's own columns
    assert definition(14, "users") == (3, "users")
    assert definition(14, "id", 0) == (4, "id")  # -> users(id, ...): a column of users
    assert definition(11, "cascade") is None
    assert definition(4, "serial") is None
    assert definition(5, "role") == (5, "role")  # a column's own name: itself


def test_the_server_says_it_can_go_to_definitions() -> None:
    _, got = session({"id": 1, "method": "initialize", "params": {}})
    capabilities = cast(
        dict[str, object], cast(dict[str, object], got[0]["result"])["capabilities"]
    )
    assert capabilities["definitionProvider"] is True


SHOP = """enum role { admin, member }

table users @comment("people") {
  id   serial @id
  role role
}

table posts {
  id integer @id
  author_id integer -> users.id
CURSOR
}
"""


def complete(line: str) -> set[str]:
    """The suggestions where | is, with line in place of CURSOR."""
    text = SHOP.replace("CURSOR", line.replace("|", ""))
    n = SHOP.split("\n").index("CURSOR")
    if line.startswith("|top"):  # a new line at the top level instead
        text = SHOP.replace("CURSOR\n}", "}\n" + line[4:].replace("|", ""))
        n += 1
    at = line.replace("|top", "").index("|")
    request = {"textDocument": {"uri": URI}, "position": {"line": n, "character": at}}
    _, got = session(
        opened(text), {"id": 1, "method": "textDocument/completion", "params": request}
    )
    items = cast(list[dict[str, object]], got[-1]["result"])
    return {cast(str, item["label"]) for item in items}


def complete_after(text: str) -> dict[object, object]:
    """What is written for each suggestion at the | in ``text``."""
    before, _, after = text.partition("|")
    position = {"line": before.count("\n"), "character": len(before.rpartition("\n")[2])}
    request = {"textDocument": {"uri": URI}, "position": position}
    _, got = session(
        opened(before + after),
        {"id": 1, "method": "textDocument/completion", "params": request},
    )
    items = cast(list[dict[str, object]], got[-1]["result"])
    return {item["label"]: item.get("insertText", item["label"]) for item in items}


def test_completion_of_names_in_a_schema_after_an_open_backtick() -> None:
    tables = "table shop.orders {\n  id int @id\n}\ntable shop.`o o` {\n  id int @id\n}\n"
    refer = "table a {\n  id int @id\n  x int -> "
    written = complete_after(f"{tables}{refer}`|\n}}\n")
    assert written["shop.orders"] == "shop`.`orders`"
    assert complete_after(f"{tables}{refer}`|`\n}}\n")["shop.o o"] == "shop`.`o o"
    for text in ("  x int @`|", "  x int -> b.id @on_delete(`|", "  @@index(`id`|)", "  x `i|"):
        assert not {"id", "cascade", "integer", "`id`"} & set(
            complete_after(f"{refer}a.id\n{text}\n}}\n")
        )


def test_completion_after_an_open_backtick() -> None:
    for rest, end in (("", "`"), ("`", "")):
        text = f"table `Odd T` {{\n  id int @id\n}}\ntable a {{\n  x int -> `Odd{rest}\n}}\n"
        position = {"line": 4, "character": len("  x int -> `Odd")}
        request = {"textDocument": {"uri": URI}, "position": position}
        _, got = session(
            opened(text), {"id": 1, "method": "textDocument/completion", "params": request}
        )
        items = cast(list[dict[str, object]], got[-1]["result"])
        written = {item["label"]: item.get("insertText", item["label"]) for item in items}
        assert written["Odd T"] == f"Odd T{end}"  # the backtick before it stays
        assert written["a"] == f"a{end}"


def test_completion() -> None:
    types = complete("  title |")
    assert {"bigint", "integer", "text", "timestamptz", "jsonb", "uuid", "role"} <= types
    assert "cosine_distance" not in types and "users" not in types
    assert complete("  title big|") == types  # the editor filters by what is typed
    assert {"default", "unique", "id", "on_delete"} <= complete("  title text @|")
    assert "index" not in complete("  title text @|")
    assert {"index", "unique", "foreign_key", "check", "policy"} <= complete("  @@|")
    assert {"name", "using", "where"} <= complete("  @@index(id) @|")
    assert complete("  editor_id integer -> |") == {"users", "posts"}
    assert complete("  editor_id integer -> public.|") == {"users", "posts"}
    assert complete("  editor_id integer -> users.|") == {"id", "role"}
    assert {"cascade", "set_null", "restrict"} <= complete("  x integer -> users.id @on_delete(|)")
    assert complete("  @@index(|)") == {"id", "author_id"}
    assert complete("  @@foreign_key(author_id) -> users(|)") == {"id", "role"}
    assert {"btree", "gin"} <= complete("  @@index(id) @using(|)")
    assert complete("|top|") == {"table", "view", "enum", "role"}
    assert {"comment", "unlogged"} <= complete("|toptable t @|")
    assert complete("  title text @default(|)") == set()  # SQL: no guesses


def test_the_server_says_it_can_complete() -> None:
    _, got = session({"id": 1, "method": "initialize", "params": {}})
    capabilities = cast(
        dict[str, object], cast(dict[str, object], got[0]["result"])["capabilities"]
    )
    assert capabilities["completionProvider"] == {"triggerCharacters": ["@", ".", "(", ">", " "]}


def test_columns_of_a_table_written_on_one_line() -> None:
    # S12: the outline skipped the rest of the header line, so it missed `id`.
    from mizzle.kit.lsp import _completion, _definition

    line = "  owner int -> users.id"
    for head in ("table users {\n  id int @id\n}", "table users { id int @id }"):
        text = head + "\ntable posts {\n" + line + "\n}"
        n = text.count("\n") - 1
        found = _definition(text, n, line.index("id") + 1)
        expected = 1 if "\n" in head else 0
        assert found is not None
        assert cast(dict[str, int], found["start"])["line"] == expected
        assert "id" in {cast(str, i["label"]) for i in _completion(text, n, line.index("id"))}


def test_a_name_that_needs_quotes_is_completed_with_its_quotes() -> None:
    # S14: `Odd Name` was offered and inserted bare, which does not parse.
    from mizzle.kit.dsl import to_snapshot
    from mizzle.kit.lsp import _completion

    head = "table `Odd Name` {\n  id int @id\n  `the id` int\n}\ntable posts {\n  uid int -> "
    n, at = head.count("\n"), len(head.splitlines()[-1])
    item = next(i for i in _completion(head, n, at) if i["label"] == "Odd Name")
    to_snapshot(head + cast(str, item["insertText"]) + ".id\n}")
    columns = _completion(head + "`Odd Name`.", n, at + len("`Odd Name`."))
    assert {cast(str, i.get("insertText", i["label"])) for i in columns} == {"id", "`the id`"}


def test_dotted_completion_and_definition() -> None:
    from mizzle.kit.lsp import _completion, _definition

    text = "table `shop.users` { id int @id }\ntable shop.users { id int @id }\n"
    line = "table orders { uid int -> "
    choices = _completion(text + line, 2, len(line))
    inserts = {i.get("insertText", i["label"]) for i in choices}
    assert {"shop.users", "`shop.users`"} <= inserts
    for target, expected in [("`shop.users`", 0), ("shop.users", 1)]:
        found = _definition(text + line + target + ".id }", 2, len(line) + len(target) + 1)
        assert found and cast(dict[str, int], found["start"])["line"] == expected


def test_builder_errors_are_shown_on_their_line() -> None:
    # F37, F39: errors from option lists and from the schema builders were shown on line 0.
    from mizzle.kit.lsp import _diagnostics

    for text, line in [
        ("table order_items {\n  a int\n  b int @generated(a * 2) @default(1)\n}\n", 2),
        ("role a\nrole b\ntable t {\n  id int\n  @@policy(p) @to(a b) @using(true)\n}\n", 4),
        # G07, G08
        ("table t {\n  a int\n  @@index(a) @with(\n    fillfactor: 70\n    x: 1\n  )\n}\n", 4),
        (f'role r\n\ntable t {{\n  id int\n  @@index(id) @name("{"a" * 64}")\n}}\n', 4),
        (
            "table t {\n  a int\n}\n\ntable shop.t {\n  a int\n  @@check(a > 0)\n"
            '  @@check(a < 9) @name("t_check")\n}\n',
            4,
        ),
    ]:
        params = cast(
            dict[str, list[dict[str, dict[str, dict[str, int]]]]], _diagnostics(URI, text)["params"]
        )
        [diagnostic] = params["diagnostics"]
        assert diagnostic["range"]["start"]["line"] == line


def test_a_sql_comment_does_not_close_parens_in_the_outline() -> None:
    # F34: a "(" inside a -- comment kept the ( ) open, so column b was not found.
    from mizzle.kit.lsp import _definition

    text = "table t {\n  a int @default(\n    0 -- (\n  )\n  b int\n  @@index(b)\n}\n"
    assert _definition(text, 5, 10) == {
        "start": {"line": 4, "character": 2},
        "end": {"line": 4, "character": 3},
    }


def test_dollar_quotes_and_block_comments_in_the_outline() -> None:
    # G05: a "(" or -- inside a $$ string or /* */ comment that spans lines.
    from mizzle.kit.lsp import _definition

    for sql in ["$$ -- \n ( $$", "/* ( \n -- )) */", "$x$ $$ /* \n ( $x$"]:
        text = f"table t {{\n  a int @default({sql})\n  b int\n  @@index(b)\n}}\n"
        assert _definition(text, 4, 10) == {
            "start": {"line": 3, "character": 2},
            "end": {"line": 3, "character": 3},
        }, sql


def test_a_bad_frame_does_not_stop_the_server() -> None:
    # H24: one malformed message (bad Content-Length, JSON, UTF-8, header) ended the server.
    def raw(body: bytes) -> bytes:
        return f"Content-Length: {len(body)}\r\n\r\n".encode() + body

    shutdown = frame({"id": 9, "method": "shutdown"})
    for bad, code in [
        (b"Content-Length: abc\r\n\r\n", -32700),
        (b"Content-Length: 999999999999999999999999\r\n\r\n", -32700),
        (raw(b"[" * 1200), -32700),
        (raw(b"{not json"), -32700),
        (raw(b'{"id": 1, "method": "x\xff"}'), -32700),
        (raw(b"[1, 2]"), -32600),
        (raw(b"null"), -32600),
        ("X-Foo: é\r\n".encode(), None),
    ]:
        out = io.BytesIO()
        assert serve(io.BytesIO(bad + shutdown + frame({"method": "exit"})), out) == 0
        got = replies(out.getvalue())
        if code is None:  # a header the server does not know is skipped
            assert got == [{"jsonrpc": "2.0", "id": 9, "result": None}]
            continue
        error, reply = got
        assert error["id"] is None and cast(dict[str, object], error["error"])["code"] == code
        assert reply == {"jsonrpc": "2.0", "id": 9, "result": None}


def test_a_crlf_file_is_formatted_with_one_line_ending() -> None:
    # H29: lines inside ( ) kept their \r, so the file had mixed line endings.
    from mizzle.kit.lsp import _format

    text = "table t {\r\n  a int\r\n  @@check(a > 0\r\n    AND a < 9)\r\n  b   text\r\n}\r\n"
    [edit] = cast(list[dict[str, object]], _format(URI, text))
    assert edit["newText"] == "table t {\n  a int\n  @@check(a > 0\n    AND a < 9)\n  b text\n}\n"
    assert edit["range"] == {
        "start": {"line": 0, "character": 0},
        "end": {"line": 6, "character": 0},
    }


def test_sqlite_editor_resolves_explicit_main() -> None:
    from unittest.mock import patch

    from mizzle.kit.lsp import _completion, _definition

    text = "table users { id int @id }\ntable posts {\n  author int -> main.users.id\n}"
    with patch("mizzle.kit.lsp._dialect", return_value="sqlite"):
        tables = _completion(text, 2, len("  author int -> main."))
        assert {item["label"] for item in tables} == {"users", "posts"}
        found = _definition(text, 2, len(text.splitlines()[2]) - 1)
        assert found is not None and found["start"] == {"line": 0, "character": 14}
        assert [i["label"] for i in _completion(text, 2, len(text.splitlines()[2]) - 2)] == ["id"]


def test_editor_positions_respect_all_line_endings() -> None:
    from mizzle.kit.lsp import _completion, _definition, _diagnostics, _format

    text = "table users { id int @id }\ntable posts {\n  author int -> users.id\n}\n"
    invalid = text.replace("author int", "author int @no")
    for sep in ["\r\n", "\r"]:
        changed = text.replace("\n", sep)
        assert _diagnostics(URI, invalid.replace("\n", sep)) == _diagnostics(URI, invalid)
        assert _definition(changed, 2, 23) == _definition(text, 2, 23)
        assert _completion(changed, 2, 22) == _completion(text, 2, 22)
        assert _format(URI, changed) is not None


def test_inline_table_body_has_the_same_completions_as_a_new_line() -> None:
    from mizzle.kit.lsp import _completion

    for fragment in ("id ", "id int @", "@@", "@@index(id) @", "name text @default("):
        inline = "table t { " + fragment
        multiline = "table t {\n" + fragment
        assert _completion(inline, 0, len(inline)) == _completion(multiline, 1, len(fragment))


def test_inline_column_definition_precedes_a_table_with_the_same_name() -> None:
    from mizzle.kit.lsp import _definition

    line = "table t { users int }"
    found = _definition("table users { id int }\n" + line, 1, line.index("users") + 1)
    assert found is not None and found["start"] == {"line": 1, "character": line.index("users")}


def test_sqlite_completion_leaves_out_postgresql_only_items() -> None:
    # L3: a SQLite project was offered enum, role, @identity, @using(gin), ...
    from unittest.mock import patch

    from mizzle.kit.lsp import _completion

    def labels(text: str) -> set[str]:
        lines = text.split("\n")
        found = _completion(text, len(lines) - 1, len(lines[-1]))
        return {cast(str, item["label"]) for item in found}

    with patch("mizzle.kit.lsp._dialect", return_value="sqlite"):
        assert labels("") == {"table"}  # SQLite refuses a view
        assert labels("table t @") == {"storage"}
        column = labels("table t {\n  a text @")
        assert {"default", "collate", "on_delete"} <= column
        assert not column & {"identity", "comment", "not_valid"}
        assert labels("table t {\n  @@index(a) @") == {"name", "unique", "where"}
        assert labels("table t {\n  @@index(a) @using(") == {"btree"}
        assert not labels("table t {\n  @@") & {"rls", "policy"}


def labels_at(text: str, dialect: str = "postgresql") -> set[str]:
    """The suggestions where | is."""
    from unittest.mock import patch

    from mizzle.kit.lsp import _completion

    before, after = text.split("|")
    lines = before.split("\n")
    with patch("mizzle.kit.lsp._dialect", return_value=dialect):
        found = _completion(before + after, len(lines) - 1, len(lines[-1]))
    return {cast(str, item["label"]) for item in found}


def test_completion_sees_parens_opened_on_an_earlier_line() -> None:
    # L8: each line was read on its own.
    table = "table t {{\n  a int\n  {}\n}}\n"
    assert labels_at(table.format("@@index(\n    lower(a),\n    |")) == {"a"}
    index = labels_at(table.format("@@index(\n    a\n  ) @|"))
    assert index == {"name", "nulls_not_distinct", "ops", "unique", "using", "where", "with"}
    assert "cascade" in labels_at(table.format("b int -> t.a @on_delete(\n    |"))
    assert not labels_at(table.format("@@check(\n    a |\n  )"))
    assert not labels_at("view v {\n  a int\n} as (\n  |\n)")
    assert labels_at("view v {\n  a int\n} as (\n  SELECT 1\n)\n|") >= {"table", "view"}


def test_completion_knows_the_directive_and_statement() -> None:
    # L8: @using( of a policy offered index methods, a view column table attributes, ...
    table = "table t {{\n  a int\n  {}\n}}\n"
    assert "gin" in labels_at(table.format("@@index(a) @using(|"))
    for line in [
        "@@policy(p) @using(|",
        "@@index(a) @on_delete(|",
        "b int @check_option(|",
        "@@typo(a) @|",
        "// @|",
    ]:
        assert not labels_at(table.format(line)), line
    view = "view v {} {{\n  a int{}\n}} as (SELECT 1)"
    assert not labels_at(view.format("@materialized", " @|"))
    assert labels_at(view.format("@materialized", "\n  @@|")) == {"index"}
    assert not labels_at(view.format("", "\n  @@|"))  # only a materialized view has indexes
    assert not labels_at("table t {\n  a int\n}\n@|")
    assert not labels_at("view v @|", "sqlite")  # L6


def test_a_role_may_have_the_name_of_a_table() -> None:
    # L8: the role replaced the table of the same name.
    from mizzle.kit.lsp import _definition

    text = (
        "table admin {\n  id int\n}\nrole admin\n"
        "table t {\n  a int -> admin.id\n  @@policy(p) @to(admin)\n}\n"
    )
    assert labels_at(text.replace("admin.id", "|")) == {"admin", "t"}
    for line, expected in [(5, 0), (6, 3), (3, 3)]:
        at = text.split("\n")[line].index("admin") + 1
        found = _definition(text, line, at)
        assert found and cast(dict[str, int], found["start"])["line"] == expected


def test_definition_sees_parens_opened_on_an_earlier_line() -> None:
    from mizzle.kit.lsp import _definition

    text = "enum b { x }\ntable t {\n  a int\n  b text\n  @@index(\n    a, b\n  )\n}\n"
    found = _definition(text, 5, 8)
    assert found and cast(dict[str, int], found["start"])["line"] == 3


def test_completion_of_an_enum_type_after_an_open_backtick() -> None:
    text = "enum `my role` {\n  a\n}\ntable t {\n  id int @id\n  d `|\n}\n"
    assert complete_after(text)["my role"] == "my role`"
