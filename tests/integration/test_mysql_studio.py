"""Studio over HTTP against a real MySQL server."""

import csv
import io
import json
import os
import re
from collections.abc import Iterator, MutableMapping
from contextlib import suppress
from typing import cast
from urllib.parse import quote

import pytest
from httpx import Response
from starlette.testclient import TestClient

from mizzle.core.errors import MigrationError
from mizzle.mysql import MySQLDialect
from mizzle.studio.mysql import refuse_writes
from mizzle.studio.server import create_app

URL = os.environ.get("MIZZLE_TEST_MYSQL_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="MIZZLE_TEST_MYSQL_URL is not set")
NAME = "mizzle_studio"
ROWS = "/api/tables/default/items/rows"


def client(url: str, *, read_only: bool = False, schemas: tuple[str, ...] = ()) -> TestClient:
    app = create_app(
        dialect=MySQLDialect(),
        url=url,
        schemas=["default", *schemas],
        token="test-token",
        allowed_hosts={"testserver"},
        read_only=read_only,
    )
    return TestClient(app, headers={"Authorization": "Bearer test-token"})


def run(c: TestClient, sql: str, status: int = 200) -> dict[str, object]:
    answer = c.post("/api/sql", json={"sql": sql})
    assert answer.status_code == status, answer.text
    return answer.json()


def ok(answer: Response, status: int = 200) -> dict[str, object]:
    assert answer.status_code == status, answer.text
    return answer.json()


def page(c: TestClient, *filters: dict[str, object], **query: str) -> list[dict[str, object]]:
    answer = ok(c.get(ROWS, params={"filters": json.dumps(filters), **query}))
    found = cast(list[dict[str, object]], answer["rows"])
    assert answer["total"] == len(found)
    return found


@pytest.fixture
def c() -> Iterator[TestClient]:
    with client(URL) as admin:
        run(
            admin,
            f"DROP DATABASE IF EXISTS {NAME}; DROP DATABASE IF EXISTS {NAME}_2;"
            f"CREATE DATABASE {NAME}; CREATE DATABASE {NAME}_2",
        )
    with client(re.sub(r"/[^/]*$", f"/{NAME}", URL)) as c:
        yield c


def test_rows(c: TestClient) -> None:
    run(c, "CREATE TABLE items (id int AUTO_INCREMENT PRIMARY KEY, title varchar(20) NOT NULL)")
    assert c.get("/api/meta").json()["dialect"] == "mysql"
    [table] = c.get("/api/tables").json()["tables"]
    assert table["columns"]["id"]["auto_id"] is True
    assert table["columns"]["id"]["base_type"] == "int"
    added = ok(c.post(ROWS, json={"values": {"title": "One"}}), 201)
    assert added == {"row": {"id": 1, "title": "One"}}
    ok(c.post(ROWS, json={"values": {"title": "two", "id": 7}}), 201)
    changed = ok(c.patch(ROWS, json={"key": {"id": 7}, "values": {"title": "Two", "id": 8}}))
    assert changed == {"row": {"id": 8, "title": "Two"}}
    # The same value again is a row that was found.
    assert ok(c.patch(ROWS, json={"key": {"id": 8}, "values": {"title": "Two"}})) == changed
    assert c.patch(ROWS, json={"key": {"id": 7}, "values": {"title": "x"}}).status_code == 404
    long = c.patch(ROWS, json={"key": {"id": 8}, "values": {"title": "x" * 21}})
    assert long.status_code == 400 and "Data too long for column 'title'" in long.text
    assert [r["id"] for r in page(c, order="title", dir="desc")] == [8, 1]
    assert ok(c.request("DELETE", ROWS, json={"keys": [{"id": 1}, {"id": 8}]})) == {"deleted": 2}
    assert page(c) == []


def test_big_keys_are_exact(c: TestClient) -> None:
    run(
        c,
        "CREATE TABLE items (id bigint unsigned PRIMARY KEY, n int);"
        "INSERT INTO items VALUES (9007199254740992, 0), (9007199254740993, 1),"
        "(18446744073709551614, 2), (18446744073709551615, 3)",
    )
    ids = [r["id"] for r in page(c)]
    assert ids[1:] == ["9007199254740993", "18446744073709551614", "18446744073709551615"]
    for n, id in enumerate(ids):
        assert [r["n"] for r in page(c, {"column": "id", "op": "eq", "value": id})] == [n]
    assert ok(c.request("DELETE", ROWS, json={"keys": [{"id": ids[3]}]})) == {"deleted": 1}
    assert [r["n"] for r in page(c)] == [0, 1, 2]
    bad = c.request("DELETE", ROWS, json={"keys": [{"id": "1 or 1"}]})
    assert bad.status_code == 400 and "is not a number" in bad.text


VALUES = {
    "tinyint(1)": ["0", "1", "5"],
    "smallint unsigned": ["0", "65535"],
    "bigint": ["-9223372036854775808", "9223372036854775807"],
    "decimal(40,10)": ["0", "1.5", "-123456789012345678901234567890.0000000001"],
    "float": ["1.1", "-0.0001", "16777216", "3.4e38", "1e-40"],
    "double": ["1.1", "1e300", "9007199254740993", "0.30000000000000004"],
    "bit(9)": ["b'101'", "b'111111111'"],
    "year": ["1901", "2155", "0"],
    "char(5)": ["'a'", "''", "'true'"],
    "text": ["'\\\\x41'", "'héé 🎉'", "'null'", "'1'"],
    "varchar(9) CHARACTER SET latin1": ["'é'", "'50%'"],
    "enum('a','1','x y')": ["'a'", "'1'", "'x y'"],
    "set('a','b')": ["''", "'a,b'"],
    "varbinary(9)": ["x'00ff5c78'", "''"],
    "blob": ["x'41'", "'\\\\x41'"],
    "json": ["'null'", "'[1.50, \"a\"]'", "'{\"a\": 12345678901234567890}'", "'\"text\"'", "'1'"],
    "date": ["'0001-01-01'", "'9999-12-31'"],
    "datetime(6)": ["'2024-02-29 23:59:59.999999'", "'0001-01-01 00:00:00'"],
    "timestamp": ["'2024-02-29 23:59:59'"],
    "time(3)": ["'-838:59:59'", "'100:00:00.125'"],
    "point": ["ST_GeomFromText('POINT(1 2)')"],
    "geometry": ["ST_GeomFromText('POLYGON((0 0,1 0,1 1,0 0))', 4326)"],
}


@pytest.mark.parametrize("kind", VALUES)
def test_shown_value_is_the_value(c: TestClient, kind: str) -> None:
    """What the grid shows can be saved again without a change, and a filter finds it."""
    run(c, f"CREATE TABLE items (id int PRIMARY KEY, v {kind} NULL)")
    values = VALUES[kind]
    run(c, "".join(f"INSERT INTO items VALUES ({i}, {v});" for i, v in enumerate(values)))
    raw = "SELECT id, HEX(v), HEX(CAST(v AS CHAR)) FROM items ORDER BY id"
    if kind in ("point", "geometry"):
        raw = "SELECT id, HEX(v) FROM items"
    before = run(c, raw)["rows"]
    exported = c.get("/api/tables/default/items/export", params={"format": "json"}).json()
    table = c.get("/api/tables/default/items/export").text
    assert len(exported) == len(list(csv.reader(io.StringIO(table)))) - 1 == len(values)
    for i, row in enumerate(page(c)):
        assert row["id"] == i and row["v"] is not None
        # The UI sends text, or the value itself.
        for value in (row["v"], row["v"] if isinstance(row["v"], str) else json.dumps(row["v"])):
            found = page(c, {"column": "v", "op": "eq", "value": value})
            assert [r["id"] for r in found] == [i], value
            others = page(c, {"column": "v", "op": "ne", "value": value})
            assert len(others) == len(values) - 1
            saved = ok(c.patch(ROWS, json={"key": {"id": i}, "values": {"v": value}}))
            assert saved == {"row": row}
        if isinstance(row["v"], str):
            text = re.sub(r"([\\%_])", r"\\\1", row["v"])
            assert i in [r["id"] for r in page(c, {"column": "v", "op": "ilike", "value": text})]
    assert run(c, raw)["rows"] == before
    ok(c.post(ROWS, json={"values": {"id": 99, "v": None}}), 201)
    assert [r["id"] for r in page(c, {"column": "v", "op": "is_null"})] == [99]


def test_old_dates(c: TestClient) -> None:
    run(
        c,
        "CREATE TABLE items (id int PRIMARY KEY, d date); SET SESSION sql_mode = '';"
        "INSERT INTO items VALUES (1, '0000-00-00'), (2, '2024-00-00')",
    )
    assert [r["d"] for r in page(c)] == ["0000-00-00", "2024-00-00"]
    assert run(c, "SELECT 1")["rows"] == [[1]]  # the next one has mizzle's settings again
    refused = c.post(ROWS, json={"values": {"id": 3, "d": "0000-00-00"}})
    assert refused.status_code == 400


def test_like_and_case(c: TestClient) -> None:
    run(
        c,
        "CREATE TABLE items (id int PRIMARY KEY, v varchar(9), ok boolean);"
        "INSERT INTO items VALUES (1, 'Ada', true), (2, 'ada', false), (3, 'a%a', null)",
    )

    def ids(op: str, value: str, column: str = "v") -> list[object]:
        return [r["id"] for r in page(c, {"column": column, "op": op, "value": value})]

    assert ids("ilike", "ADA") == [1, 2] and ids("like", "ada") == [2]
    assert ids("ilike", r"%\%%") == [3]
    assert ids("eq", "ADA") == [1, 2]  # the rule of the column's collation
    assert ids("ilike", "tru%", "ok") == [1] and ids("eq", "false", "ok") == [2]


def test_names_and_other_databases(c: TestClient) -> None:
    other = f"{NAME}_2"
    odd = "a/b`c\"d'e%?"
    column = "x`y'?%"
    name, field = odd.replace("`", "``"), column.replace("`", "``")
    run(c, f"CREATE TABLE {other}.`{name}` (`{field}` varchar(9) PRIMARY KEY, n int)")
    run(c, f"CREATE TABLE `{name}` (id int)")
    with client(re.sub(r"/[^/]*$", f"/{NAME}", URL), schemas=(other,)) as both:
        found = {(t["schema"], t["name"]) for t in both.get("/api/tables").json()["tables"]}
        assert found == {("default", odd), (other, odd)}
        rows = f"/api/tables/{other}/{quote(odd, safe='')}/rows"
        added = ok(both.post(rows, json={"values": {column: "k", "n": "1"}}), 201)
        assert added == {"row": {column: "k", "n": 1}}
        ok(both.patch(rows, json={"key": {column: "k"}, "values": {"n": 2}}))
        filters = json.dumps([{"column": column, "op": "ilike", "value": "K"}])
        got = ok(both.get(rows, params={"filters": filters, "order": column}))
        assert got == {"total": 1, "rows": [{column: "k", "n": 2}]}
        ok(both.request("DELETE", rows, json={"keys": [{column: "k"}]}))


def test_rows_without_a_known_key(c: TestClient) -> None:
    run(
        c,
        "CREATE TABLE items (a int, b int); INSERT INTO items VALUES (1, 2), (1, 1);"
        "CREATE TABLE ids (id char(36) PRIMARY KEY DEFAULT (uuid()), n int AS (1) STORED)",
    )
    assert ok(c.post(ROWS, json={"values": {}}), 201) == {"row": None}
    assert [r["b"] for r in page(c, order="a", dir="desc")] == [1, 2, None]
    assert "no primary key" in c.patch(ROWS, json={"key": {"a": 1}, "values": {"b": 3}}).text
    ids = "/api/tables/default/ids/rows"
    assert ok(c.post(ids, json={"values": {}}), 201) == {"row": None}
    assert ok(c.get(ids))["total"] == 1
    refused = c.post(ids, json={"values": {"n": "3"}})
    assert refused.status_code == 400 and "generated column" in refused.text


def test_columns_changed_outside_studio(c: TestClient) -> None:
    run(c, "CREATE TABLE items (id int PRIMARY KEY, v int); INSERT INTO items VALUES (1, 5)")
    assert page(c) == [{"id": 1, "v": 5}]
    with client(re.sub(r"/[^/]*$", f"/{NAME}", URL)) as other:
        run(other, "ALTER TABLE items MODIFY v varbinary(9), ADD w json")
    assert page(c) == [{"id": 1, "v": r"\x35", "w": None}]


def test_export_keeps_digits(c: TestClient) -> None:
    run(
        c,
        "CREATE TABLE items (id bigint PRIMARY KEY, d decimal(30,10), j json, t text);"
        "INSERT INTO items VALUES (9007199254740993, 1.5, '{\"a\": 1.0}', '=1+1')",
    )
    export = "/api/tables/default/items/export"
    text = c.get(export, params={"format": "json"}).text
    assert '"id": 9007199254740993, "d": 1.5000000000, "j": {"a": 1.0}' in text
    assert c.get(export).text.splitlines()[1] == (
        '9007199254740993,1.5000000000,"{""a"": 1.0}",\'=1+1'
    )


def test_console(c: TestClient) -> None:
    answer = run(
        c,
        "CREATE TABLE items (id int PRIMARY KEY); INSERT INTO items VALUES (1); -- ; end\n"
        "SELECT 1 AS n, 2 AS n; SELECT id FROM items WHERE id = 5;"
        "SELECT CAST('-100:00:01.5' AS time(1)), 0.0000000000, x'41', 1/3,"
        " CAST('2024-01-02 03:04:05' AS datetime)",
    )
    results = cast(list[dict[str, object]], answer["results"])
    assert (results[2]["columns"], results[2]["rows"]) == (["n", "n"], [[1, 2]])
    assert (results[3]["columns"], results[3]["rows"]) == (["id"], [])
    [row] = cast(list[list[object]], results[4]["rows"])
    assert row[:2] == ["-100:00:01.500000", "0.0000000000"]
    assert row[4] == "2024-01-02 03:04:05"
    big = run(
        c,
        "SET SESSION cte_max_recursion_depth = 5000;"
        "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 3000)"
        " SELECT n FROM r",
    )
    last = cast(list[dict[str, object]], big["results"])[1]
    assert last["truncated"] is True and last["count"] == 1000
    wrong = c.post("/api/sql", json={"sql": "SELECT 1; SELEC 2"})
    assert wrong.status_code == 400 and "MySQL error 1064" in wrong.text
    run(
        c,
        "CREATE PROCEDURE two() BEGIN SELECT 1 AS a; INSERT INTO items VALUES (50);"
        " SELECT 2 AS b; END",
    )
    assert cast(
        list[dict[str, object]], run(c, "CALL two(); SELECT COUNT(*) FROM items")["results"]
    )[1]["rows"] == [[2]]


def test_console_session_ends(c: TestClient) -> None:
    run(c, "CREATE TABLE items (id int PRIMARY KEY)")
    run(c, "USE mysql; SET @a = 1; SET SESSION sql_mode = ''; LOCK TABLES user READ")
    assert run(c, "SELECT DATABASE(), @a, @@sql_mode = ''")["rows"] == [[NAME, None, 0]]
    ok(c.post(ROWS, json={"values": {"id": 1}}), 201)


def test_console_transactions(c: TestClient) -> None:
    run(c, "CREATE TABLE items (id int PRIMARY KEY)")
    run(c, "BEGIN; INSERT INTO items VALUES (1); ROLLBACK; INSERT INTO items VALUES (2)")
    run(c, "BEGIN; INSERT INTO items VALUES (3)")  # never committed
    run(c, "START TRANSACTION; INSERT INTO items VALUES (4); COMMIT")
    run(c, "BEGIN; INSERT INTO items VALUES (5); SELEC 1", 400)
    run(c, "INSERT INTO items VALUES (6); SELEC 1", 400)
    assert [r["id"] for r in page(c)] == [2, 4, 6]


def test_read_only(c: TestClient) -> None:
    run(
        c,
        "CREATE TABLE items (id int PRIMARY KEY); INSERT INTO items VALUES (1);"
        "CREATE PROCEDURE sneak() BEGIN COMMIT; INSERT INTO items VALUES (9); END;",
    )
    run(
        c,
        "DROP USER IF EXISTS mizzle_reader; CREATE USER mizzle_reader IDENTIFIED BY 'reader';"
        f"GRANT ALL ON {NAME}.* TO mizzle_reader",
    )
    url = re.sub(r"//[^@]*@(.*)/[^/]*$", rf"//mizzle_reader:reader@\1/{NAME}", URL)
    with client(url, read_only=True) as reader:
        assert page(reader) == [{"id": 1}]
        for method, body in (("POST", {"values": {}}), ("DELETE", {"keys": [{"id": 1}]})):
            assert reader.request(method, ROWS, json=body).status_code == 403
        for sql in (
            "SELECT 1; (SELECT 2) UNION (SELECT 3)",
            "/* why */ SHOW TABLES; DESC items; TABLE items; EXPLAIN SELECT 1",
        ):
            run(reader, sql)
        for sql in (
            "INSERT INTO items VALUES (2)",
            "SELECT 1; COMMIT; INSERT INTO items VALUES (3)",
            "CALL sneak()",
            "/*!80000 COMMIT */; DELETE FROM items",
            "SET SESSION TRANSACTION READ WRITE",
            "CREATE TABLE x (id int)",
            "SELECTED",
            # The quote is in a comment for some readers, and starts a string for MySQL.
            "SELECT /*!80000 '*/ ' */ ; COMMIT; INSERT INTO items VALUES (5); SELECT ' '",
            "SELECT 1 /*!80000 ; COMMIT; INSERT INTO items VALUES (6) */",
        ):
            run(reader, sql, 403)
        for sql in (
            "WITH x AS (SELECT 1) DELETE FROM items",
            "WITH x AS (SELECT 1) UPDATE items SET id = 4",
            "EXPLAIN ANALYZE DELETE items FROM items JOIN items AS b",
        ):
            run(reader, sql, 400)
    assert page(c) == [{"id": 1}]
    run(c, "GRANT FILE ON *.* TO mizzle_reader")
    with pytest.raises(MigrationError, match="the FILE privilege"), client(url, read_only=True):
        pass
    run(c, "DROP USER mizzle_reader")


def test_structure(c: TestClient) -> None:
    def change(status: int = 200, **op: object) -> str:
        texts: list[str] = []
        for action in ("preview", "apply"):
            answer = c.post("/api/ddl/" + action, json=op)
            assert answer.status_code == status or action == "preview", answer.text
            texts.append(answer.text)
        return texts[1]

    def created() -> str:
        rows = cast(list[list[str]], run(c, "SHOW CREATE TABLE items")["rows"])
        return rows[0][1]

    columns = [
        {"name": "id", "type": "INT unsigned AUTO_INCREMENT", "primary_key": True},
        {"name": "code", "type": "char(36)", "default": "UUID()"},
        {"name": "kind", "type": "enum('a', 'b')", "default": "'a'", "not_null": True},
    ]
    change(operation="create_table", name="items", columns=columns)
    ok(c.post(ROWS, json={"values": {"kind": "b"}}), 201)
    for name, column in {
        "title": {"type": "varchar( 20 )", "default": "''", "not_null": True},
        "price": {"type": "numeric(10, 2)", "default": "0"},
        "made": {"type": "timestamp(6)", "default": "now(6)", "not_null": True},
        "ok": {"type": "boolean", "default": "true"},
    }.items():
        change(operation="add_column", table="items", name=name, column={"name": name, **column})
    [row] = page(c)
    assert (row["title"], row["price"], row["ok"], len(str(row["code"]))) == ("", "0.00", True, 36)
    run(
        c,
        "ALTER TABLE items MODIFY title varchar(20) COLLATE utf8mb4_bin NOT NULL DEFAULT 'x'"
        " COMMENT 'a note'",
    )
    said = change(operation="alter_column", table="items", name="title", type="varchar(30)")
    assert '"data_loss":false' in said
    assert "`title` varchar(30) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin" in created()
    assert "DEFAULT 'x' COMMENT 'a note'" in created()
    said = change(operation="alter_column", table="items", name="title", type="varchar(9)")
    assert '"data_loss":true' in said
    change(operation="alter_column", table="items", name="title", not_null=False, default=None)
    assert "`title` varchar(9) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL" in created()
    assert "nothing to change" in change(
        400, operation="alter_column", table="items", name="title", type="varchar(9)"
    )
    for bad in (
        {"type": "int references x"},
        {"type": "int; drop table items"},
        {"type": "enum('a\\', 'b')"},
        {"type": "int", "default": "1, drop column id"},
        {"type": "int", "default": "sleep(5)"},
        {"type": "int", "default": "(uuid()"},
        {"type": "varchar(5)", "default": "'\\' x'"},
    ):
        change(400, operation="add_column", table="items", name="z", column={"name": "z", **bad})
    assert '"data_loss":true' in change(operation="drop_column", table="items", name="made")
    assert "made" not in created()
    change(operation="drop_table", name="items")
    assert c.get("/api/tables").json()["tables"] == []


def test_structure_keeps_what_mizzle_does_not_know(c: TestClient) -> None:
    run(c, "CREATE TABLE items (id int PRIMARY KEY, a int INVISIBLE, g point SRID 4326 NOT NULL)")
    change = {"operation": "alter_column", "table": "items"}
    for name, what in (("a", "INVISIBLE"), ("g", "SRID")):
        now = {"name": name, "not_null": name == "a"}
        refused = c.post("/api/ddl/apply", json={**change, **now})
        assert refused.status_code == 400, refused.text
        assert f"{what} of column items.{name}" in refused.text


def test_structure_changed_by_another(c: TestClient) -> None:
    run(c, "CREATE TABLE parents (id int PRIMARY KEY)")
    run(
        c, "CREATE TABLE items (id int PRIMARY KEY, p int, FOREIGN KEY (p) REFERENCES parents (id))"
    )
    drawn = c.get("/api/schema/relationships").json()["relationships"]
    assert [(r["from_table"], r["to_table"], r["to_schema"]) for r in drawn] == [
        ("items", "parents", "default")
    ]
    drop = {"operation": "drop_table", "name": "parents"}
    refused = c.post("/api/ddl/apply", json=drop)
    assert refused.status_code == 400 and "referenced by a foreign key" in refused.text
    outside = c.post("/api/ddl/apply", json={**drop, "schema": "mysql"})
    assert outside.status_code == 403


def test_a_stopped_export_gives_its_connection_back(c: TestClient) -> None:
    run(
        c,
        "CREATE TABLE items (id int PRIMARY KEY, v varchar(400)); SET SESSION "
        "cte_max_recursion_depth = 99999; INSERT INTO items WITH RECURSIVE r (n) AS "
        "(SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 9000) SELECT n, REPEAT('x', 400) FROM r",
    )
    app = c.app
    path = ROWS.removesuffix("/rows") + "/export"

    async def export() -> None:
        async def receive() -> dict[str, object]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: MutableMapping[str, object]) -> None:
            if message["type"] == "http.response.body":
                raise OSError("the browser has gone")

        headers = [(b"host", b"testserver"), (b"authorization", b"Bearer test-token")]
        scope = {
            **{"type": "http", "http_version": "1.1", "method": "GET", "scheme": "http"},
            **{"path": path, "raw_path": path.encode(), "root_path": "", "query_string": b""},
            **{"headers": headers, "client": None, "server": ("testserver", 80)},
        }
        with suppress(BaseException):
            await app(scope, receive, send)  # type: ignore[arg-type]

    assert c.portal is not None
    for _ in range(5):  # one more than the pool has
        c.portal.call(export)
    assert run(c, "SELECT 1 AS a")["rows"] == [[1]]


def test_read_only_takes_no_locks(c: TestClient) -> None:
    run(c, "CREATE TABLE items (id int PRIMARY KEY)")
    for text in (
        "SELECT * FROM items FOR SHARE",
        "SELECT * FROM items FOR /* x */ update",
        "SELECT * FROM items LOCK IN SHARE MODE",
        "SELECT * FROM (SELECT * FROM items FOR UPDATE) AS i",
        "SELECT * FROM items /*!80000 FOR SHARE */",
    ):
        assert "read-only Studio" in (refuse_writes([text]) or ""), text
    for text in ("SELECT 'a FOR SHARE /*! '", "SELECT `for`, `share` FROM items -- FOR UPDATE"):
        assert refuse_writes([text]) is None, text


def test_invisible_column_with_a_comment(c: TestClient) -> None:
    run(
        c,
        "CREATE TABLE items (id int PRIMARY KEY, a int INVISIBLE COMMENT 'x', "
        "b int COMMENT 'INVISIBLE */')",
    )
    change = {"operation": "alter_column", "table": "items", "type": "bigint"}
    refused = c.post("/api/ddl/apply", json={**change, "name": "a"})
    assert refused.status_code == 400 and "INVISIBLE of column items.a" in refused.text
    ok(c.post("/api/ddl/apply", json={**change, "name": "b"}))


def test_exports_keep_the_digits(c: TestClient) -> None:
    run(
        c,
        "CREATE TABLE items (id int PRIMARY KEY, f float, d decimal(6,2) zerofill);"
        "INSERT INTO items VALUES (1, 16777215, 1.5), (2, 0.1, 0)",
    )
    path = ROWS.removesuffix("/rows") + "/export"
    rows = ok(c.get(path, params={"format": "json"}))
    assert rows == [{"id": 1, "f": 16777215.0, "d": 1.5}, {"id": 2, "f": 0.1, "d": 0.0}]
    assert "16777215" in c.get(path, params={"format": "csv"}).text


def test_a_table_that_studio_cannot_read_is_left_out(c: TestClient) -> None:
    run(
        c,
        "CREATE TABLE items (id int PRIMARY KEY); "
        "CREATE TABLE odd (a varchar(500), PRIMARY KEY (a(10)))",
    )
    tables = cast(list[dict[str, object]], ok(c.get("/api/tables"))["tables"])
    assert [t["name"] for t in tables] == ["items"]
    assert page(c) == []


def test_the_name_of_the_database_as_schema(c: TestClient) -> None:
    run(c, "CREATE TABLE items (id int PRIMARY KEY)")
    app = create_app(
        dialect=MySQLDialect(),
        url=re.sub(r"/[^/]*$", f"/{NAME}", URL),
        schemas=[NAME],
        token="test-token",
        allowed_hosts={"testserver"},
    )
    with TestClient(app, headers={"Authorization": "Bearer test-token"}) as own:
        column = {"name": "q", "type": "int"}
        add = {"operation": "add_column", "table": "items", "name": "q", "column": column}
        ok(own.post("/api/ddl/preview", json=add))
        assert page(own) == []
