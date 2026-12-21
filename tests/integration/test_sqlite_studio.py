"""Exercise Studio through its HTTP surface using an isolated SQLite file."""

import json
import sqlite3
from pathlib import Path

from starlette.testclient import TestClient

from mizzle.sqlite import SQLiteDialect
from mizzle.studio.server import create_app

ROWS = "/api/tables/main/items/rows"


def client(path: Path, readonly: bool = False) -> TestClient:
    app = create_app(
        dialect=SQLiteDialect(),
        url=f"sqlite:///{path}",
        schemas=["main"],
        token="test-token",
        allowed_hosts={"testserver"},
        read_only=readonly,
    )
    return TestClient(app, headers={"Authorization": "Bearer test-token"})


def test_sqlite_grid(tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    with client(path) as c:
        assert c.get("/api/meta").json()["dialect"] == "sqlite"
        result = c.post(
            "/api/sql",
            json={
                "sql": "CREATE TABLE items(id INTEGER PRIMARY KEY, title TEXT, data BLOB); "
                "SELECT 1 AS n, 2 AS n;"
            },
        )
        assert result.status_code == 200, result.text
        assert result.json()["results"][1]["columns"] == ["n", "n"]
        assert c.get("/api/tables").json()["tables"][0]["name"] == "items"
        assert c.post(ROWS, json={"values": {"title": "One", "data": r"\x41"}}).json()["row"] == {
            "title": "One",
            "id": 1,
            "data": r"\x41",
        }
        assert (
            c.patch(ROWS, json={"key": {"id": 1}, "values": {"title": "Edited"}}).json()["row"][
                "title"
            ]
            == "Edited"
        )
        filters = json.dumps([{"column": "title", "op": "like", "value": "Ed%"}])
        answer = c.get(ROWS, params={"filters": filters, "order": "id", "dir": "desc"}).json()
        assert answer["total"] == 1
        export = "/api/tables/main/items/export"
        assert c.get(export, params={"format": "json"}).json() == answer["rows"]
        assert "Edited" in c.get(export).text
        assert c.request("DELETE", ROWS, json={"keys": [{"id": 1}]}).json() == {"deleted": 1}
        assert c.get(ROWS).json()["total"] == 0


def test_sqlite_readonly(tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE items(id INTEGER PRIMARY KEY)")
    with client(path, True) as c:
        assert c.get(ROWS).status_code == 200
        assert c.post(ROWS, json={"values": {}}).status_code == 403
        assert c.post("/api/sql", json={"sql": "SELECT count(*) FROM items"}).json()["rows"] == [
            [0]
        ]
        assert (
            c.post("/api/sql", json={"sql": "INSERT INTO items DEFAULT VALUES"}).status_code >= 400
        )
        assert c.get(ROWS).json()["total"] == 0


def test_sqlite_structure(tmp_path: Path) -> None:
    with client(tmp_path / "studio.db") as c:

        def change(**op: object) -> None:
            for action in ("preview", "apply"):
                response = c.post("/api/ddl/" + action, json={"schema": "main", **op})
                assert response.status_code == 200, response.text
                assert response.json()["statements"]

        change(
            operation="create_table",
            name="items",
            columns=[{"name": "id", "type": "integer", "primary_key": True}],
        )
        change(
            operation="add_column",
            table="items",
            name="title",
            column={"name": "title", "type": "text"},
        )
        assert c.post(ROWS, json={"values": {"title": "X"}}).status_code == 201
        change(operation="alter_column", table="items", name="title", not_null=True)
        assert c.get(ROWS).json()["rows"] == [{"id": 1, "title": "X"}]
        change(operation="drop_column", table="items", name="title")
        change(operation="drop_table", name="items")


def test_readonly_missing_file(tmp_path: Path) -> None:
    import pytest

    from mizzle.core.errors import ConnectionError

    path = tmp_path / "not_created.db"
    with pytest.raises(ConnectionError), client(path, True):
        pass
    assert not path.exists()


def test_sqlite_main_metadata_and_rebuild_ignore_temp_table(tmp_path: Path) -> None:
    path = tmp_path / "shadow.db"
    with client(path) as c:
        response = c.post(
            "/api/sql",
            json={
                "sql": """
            CREATE TABLE items(id INTEGER PRIMARY KEY, title TEXT);
            INSERT INTO items VALUES(1,'main');
            CREATE TEMP TABLE items(id INTEGER PRIMARY KEY, other TEXT);
            INSERT INTO temp.items VALUES(2,'temp');
        """
            },
        )
        assert response.status_code == 200, response.text
        assert c.get(ROWS).json()["rows"] == [{"id": 1, "title": "main"}]
        changed = c.post(
            "/api/ddl/apply",
            json={
                "schema": "main",
                "table": "items",
                "operation": "alter_column",
                "name": "title",
                "not_null": True,
            },
        )
        assert changed.status_code == 200, changed.text
        assert c.post("/api/sql", json={"sql": "SELECT * FROM temp.items"}).json()["rows"] == [
            [2, "temp"]
        ]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT * FROM items").fetchall() == [(1, "main")]
        assert db.execute(
            "SELECT [notnull] FROM pragma_table_info('items') WHERE name='title'"
        ).fetchone() == (1,)


def test_sqlite_nullable_primary_key_mutations(tmp_path: Path) -> None:
    path = tmp_path / "nullable.db"
    with sqlite3.connect(path) as db:
        db.executescript(
            "CREATE TABLE items(id TEXT PRIMARY KEY, title TEXT); "
            "INSERT INTO items VALUES(NULL,'Ada');"
        )
    with client(path) as c:
        body = {"key": {"id": None}, "values": {"title": "New"}}
        assert c.patch(ROWS, json=body).status_code == 200
        assert c.get(ROWS).json()["rows"] == [{"id": None, "title": "New"}]
        assert c.post(ROWS, json={"values": {"title": "B"}}).status_code == 201
        assert c.request("DELETE", ROWS, json={"keys": [{"id": None}]}).status_code == 409
        assert c.get(ROWS).json()["total"] == 2


def test_sqlite_studio_rebuild_preserves_conflict_policy(tmp_path: Path) -> None:
    path = tmp_path / "conflict.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE items(id INTEGER PRIMARY KEY, title TEXT UNIQUE ON CONFLICT IGNORE);
        INSERT INTO items VALUES(1,'one');
        """)
    with client(path) as c:
        change = {
            "schema": "main",
            "table": "items",
            "operation": "alter_column",
            "name": "title",
            "not_null": True,
        }
        result = c.post("/api/ddl/apply", json=change)
        assert result.status_code == 400 and "conflict" in result.text.lower()
        assert c.get(ROWS).json()["total"] == 1
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO items VALUES(2, 'one')")
        assert db.execute("SELECT * FROM items").fetchall() == [(1, "one")]


def test_sqlite_studio_adds_timestamp_to_populated_table(tmp_path: Path) -> None:
    path = tmp_path / "default.db"
    with sqlite3.connect(path) as db:
        db.executescript("CREATE TABLE items(id INTEGER PRIMARY KEY); INSERT INTO items VALUES(5)")
    with client(path) as c:
        add = {
            "schema": "main",
            "table": "items",
            "operation": "add_column",
            "name": "created",
            "column": {
                "name": "created",
                "type": "timestamp",
                "default": "CURRENT_TIMESTAMP",
                "not_null": True,
            },
        }
        response = c.post("/api/ddl/apply", json=add)
        assert response.status_code == 200, response.text
        [row] = c.get(ROWS).json()["rows"]
        assert row["id"] == 5 and row["created"]


def test_sqlite_studio_cannot_leave_dangling_reference(tmp_path: Path) -> None:
    path = tmp_path / "parents.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE items(id INTEGER PRIMARY KEY);
            CREATE TABLE children(owner INTEGER REFERENCES items);
        """)
    with client(path) as c:
        drop = {"operation": "drop_table", "name": "items", "schema": "main"}
        assert c.post("/api/ddl/apply", json=drop).status_code == 400
        assert c.get(ROWS).status_code == 200


def test_sqlite_console_ignores_comment_tail(tmp_path: Path) -> None:
    with client(tmp_path / "comments.db") as c:
        response = c.post("/api/sql", json={"sql": "SELECT 123; -- a comment"})
        assert response.json()["rows"] == [[123]]


def test_sqlite_desc_integer_key_is_not_automatic(tmp_path: Path) -> None:
    path = tmp_path / "desc.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE items(id INTEGER PRIMARY KEY DESC, value TEXT)")
    with client(path) as c:
        key = c.get("/api/tables").json()["tables"][0]["columns"]["id"]
        assert not key.get("auto_id")
        assert not key["not_null"]


def test_sqlite_grid_distinguishes_text_and_blob_keys(tmp_path: Path) -> None:
    path = tmp_path / "keys.db"
    with sqlite3.connect(path) as db:
        db.executescript(r"""
            CREATE TABLE items(id BLOB PRIMARY KEY, title TEXT);
            INSERT INTO items VALUES ('\x41','text'),(X'41','blob');
        """)
    with client(path) as c:
        page = c.get(ROWS).json()
        keys = page.get("keys", [{"id": r["id"]} for r in page["rows"]])
        answer = c.patch(ROWS, json={"key": keys[0], "values": {"title": "edited"}})
        assert answer.status_code == 200, answer.text
        assert [r["title"] for r in c.get(ROWS).json()["rows"]] == ["edited", "blob"]
        assert c.request("DELETE", ROWS, json={"keys": keys[1:]}).json() == {"deleted": 1}
        assert [r["title"] for r in c.get(ROWS).json()["rows"]] == ["edited"]


def test_sqlite_grid_contains_escapes_wildcards(tmp_path: Path) -> None:
    path = tmp_path / "like.db"
    with sqlite3.connect(path) as db:
        db.executescript(r"""
            CREATE TABLE items(title TEXT);
            INSERT INTO items VALUES ('50%_off\today'), ('5012off\today');
        """)
    with client(path) as c:
        filters = json.dumps([{"column": "title", "op": "ilike", "value": r"%50\%\_off\\today%"}])
        assert c.get(ROWS, params={"filters": filters}).json()["rows"] == [
            {"title": r"50%_off\today"}
        ]


def test_sqlite_grid_keeps_key_storage_across_browser_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "numeric.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE items(id BLOB PRIMARY KEY, title TEXT);
            INSERT INTO items VALUES (9007199254740993,'int'), ('9007199254740993','text'),
                (1.25,'real'),('1.25','decimal');
        """)
    with client(path) as c:
        page = c.get(ROWS).json()
        keys = {r["title"]: k for r, k in zip(page["rows"], page["keys"], strict=True)}
        assert c.request("DELETE", ROWS, json={"keys": [keys["int"], keys["real"]]}).json() == {
            "deleted": 2
        }
        assert {r["title"] for r in c.get(ROWS).json()["rows"]} == {"text", "decimal"}


def test_sqlite_studio_rebuild_avoids_existing_index(tmp_path: Path) -> None:
    path = tmp_path / "occupied.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE items(id INTEGER PRIMARY KEY, title TEXT);
        CREATE TABLE other(code TEXT);
        CREATE INDEX __mizzle_new_ITEMS ON other(code);
        INSERT INTO items VALUES(1,'one');
        """)
    with client(path) as c:
        change = {
            "schema": "main",
            "table": "items",
            "operation": "alter_column",
            "name": "title",
            "not_null": True,
        }
        preview = c.post("/api/ddl/preview", json=change)
        assert preview.status_code == 200
        result = c.post("/api/ddl/apply", json=change)
        assert result.status_code == 200, result.text
        assert c.get(ROWS).json()["rows"] == [{"id": 1, "title": "one"}]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT name FROM pragma_index_list('other')").fetchall() == [
            ("__mizzle_new_ITEMS",)
        ]


def test_sqlite_studio_checks_defaults_before_applying(tmp_path: Path) -> None:
    path = tmp_path / "defaults.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, amount INTEGER)")
    with client(path) as c:
        for default in ("now()", "gen_random_uuid()", "nextval('seq')", str(2**63 + 1)):
            change = {
                "operation": "alter_column",
                "table": "items",
                "name": "amount",
                "default": default,
            }
            for action in ("preview", "apply"):
                response = c.post("/api/ddl/" + action, json=change)
                assert response.status_code == 400, response.text
                assert "default" in response.json()["error"].lower()
        assert c.post(ROWS, json={"values": {}}).json()["row"]["amount"] is None


def test_sqlite_studio_allows_binary_defaults(tmp_path: Path) -> None:
    with client(tmp_path / "blobs.db") as c:
        change = {
            "operation": "create_table",
            "name": "items",
            "columns": [{"name": "data", "type": "blob", "default": "X'00FF'"}],
        }
        result = c.post("/api/ddl/apply", json=change)
        assert result.status_code == 200, result.text
        assert c.post(ROWS, json={"values": {}}).json()["row"]["data"] == r"\x00ff"


def test_untyped_sqlite_cells_accept_text_without_relaxing_blob_checks(tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, value, data BLOB)")
        db.execute("INSERT INTO items VALUES(1,'original',x'41')")
    with client(path) as c:
        changed = c.patch(ROWS, json={"key": {"id": 1}, "values": {"value": "edited"}})
        assert changed.status_code == 200, changed.text
        refused = c.patch(ROWS, json={"key": {"id": 1}, "values": {"data": "invalid"}})
        assert refused.status_code == 400
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT value, data FROM items").fetchone() == ("edited", b"A")


def test_sqlite_grid_writes_cells_by_storage_class(tmp_path: Path) -> None:
    path = tmp_path / "blobs.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE items(id INTEGER PRIMARY KEY, a LONGBLOB, b BYTEA, c STRING, d BLOB);
            INSERT INTO items VALUES (1, X'CAFE', X'CAFE', X'CAFE', X'CAFE'),
                (2, X'CAFE', 'x', 'x', 'A');
        """)
    with client(path) as c:
        shown = c.get(ROWS).json()["rows"][0]
        for column in "abcd":  # the grid shows every blob as \x hex: saving it keeps the blob
            saved = c.patch(ROWS, json={"key": {"id": 1}, "values": {column: shown[column]}})
            assert saved.status_code == 200, saved.text
        # A text cell in a blob column takes text, and an = filter matches it.
        assert c.patch(ROWS, json={"key": {"id": 2}, "values": {"d": "B"}}).status_code == 200
        assert c.post(ROWS, json={"values": {"a": r"\xbeef"}}).status_code == 201
        filters = json.dumps([{"column": "d", "op": "eq", "value": "B"}])
        assert c.get(ROWS, params={"filters": filters}).json()["keys"] == [{"id": 2}]
        filters = json.dumps([{"column": "c", "op": "eq", "value": r"\xcafe"}])
        assert c.get(ROWS, params={"filters": filters}).json()["keys"] == [{"id": 1}]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT a, b, c, d FROM items").fetchall() == [
            (b"\xca\xfe", b"\xca\xfe", b"\xca\xfe", b"\xca\xfe"),
            (b"\xca\xfe", "x", "x", "B"),
            (b"\xbe\xef", None, None, None),
        ]


def test_sqlite_grid_like_keeps_case_and_contains_matches_blob_hex(tmp_path: Path) -> None:
    path = tmp_path / "like.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE items(id INTEGER PRIMARY KEY, title TEXT, data BLOB);
            INSERT INTO items VALUES (1, 'ABC', X'DEADBEEF'), (2, 'abc', 'dead'), (3, 'a*c', NULL);
        """)

    def ids(op: str, column: str, value: str) -> list[int]:
        filters = json.dumps([{"column": column, "op": op, "value": value}])
        return [r["id"] for r in c.get(ROWS, params={"filters": filters}).json()["rows"]]

    with client(path) as c:
        assert ids("like", "title", "abc") == [2]
        assert ids("like", "title", "a_c") == [2, 3]
        assert ids("like", "title", "a*c") == [3]
        assert ids("ilike", "title", "abc") == [1, 2]
        assert ids("ilike", "data", "%DEAD%") == [1, 2]
        assert ids("ilike", "data", r"%\\xde%") == [1]


def test_sqlite_studio_skips_virtual_tables(tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE items(id INTEGER PRIMARY KEY, title TEXT);
            CREATE VIRTUAL TABLE docs_fts USING fts5(body);
            CREATE VIRTUAL TABLE r USING rtree(id, minx, maxx);
        """)
    db.close()
    with client(path) as c:
        response = c.get("/api/tables")
        assert response.status_code == 200, response.text
        assert [t["name"] for t in response.json()["tables"]] == ["items"]
        assert c.get(ROWS).status_code == 200


def test_sqlite_studio_reference_to_missing_table_without_columns(tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE items(id INTEGER PRIMARY KEY, title TEXT);
            CREATE TABLE notes(id INTEGER PRIMARY KEY, legacy_id INTEGER REFERENCES legacy);
        """)
    db.close()
    with client(path) as c:
        response = c.get("/api/tables")
        assert response.status_code == 200, response.text
        assert c.get(ROWS).status_code == 200


def test_sqlite_studio_rebuild_keeps_views(tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE items(id INTEGER PRIMARY KEY, title TEXT);
            CREATE VIEW v_items AS SELECT id, title FROM items;
            INSERT INTO items VALUES (1, 'one');
        """)
    db.close()
    with client(path) as c:
        op = {
            "schema": "main",
            "table": "items",
            "operation": "alter_column",
            "name": "title",
            "not_null": True,
        }
        response = c.post("/api/ddl/apply", json=op)
        assert response.status_code == 200, response.text
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT * FROM v_items").fetchall() == [(1, "one")]
        assert db.execute("SELECT \"notnull\" FROM pragma_table_info('items')").fetchall() == [
            (1,),
            (1,),
        ]
    db.close()


def test_sqlite_grid_filters_numbers_in_untyped_and_blob_columns(tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    with sqlite3.connect(path) as db:
        db.executescript(
            "CREATE TABLE items(id INTEGER PRIMARY KEY, u, d BLOB);"
            "INSERT INTO items VALUES (1, 5, 5), (2, 10, 10), (3, 1.5, 1.5), (4, '5', '5');"
        )
    db.close()
    with client(path) as c:

        def ids(column: str, op: str, value: str) -> list[int]:
            filters = json.dumps([{"column": column, "op": op, "value": value}])
            rows = c.get(ROWS, params={"filters": filters, "order": "id"}).json()["rows"]
            return [row["id"] for row in rows]

        for column in ("u", "d"):
            assert ids(column, "eq", "5") == [1, 4]
            assert ids(column, "gt", "6") == [2]  # a text cell compares as text
            assert ids(column, "lt", "6") == [1, 3, 4]
            assert ids(column, "eq", "1.5") == [3]
            assert ids(column, "ne", "5") == [2, 3]
            assert ids(column, "eq", "x") == []


def test_sqlite_grid_saves_infinite_reals(tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    with sqlite3.connect(path) as db:
        db.executescript(
            "CREATE TABLE items(id INTEGER PRIMARY KEY, r REAL, n NUMERIC, t TEXT);"
            "INSERT INTO items VALUES (1, 9e999, 9e999, 'inf'), (2, -9e999, -9e999, '-inf');"
        )
    db.close()
    with client(path) as c:
        for row in c.get(ROWS, params={"order": "id"}).json()["rows"]:
            values = {k: row[k] for k in ("r", "n", "t")}
            assert (
                c.patch(ROWS, json={"key": {"id": row["id"]}, "values": values}).status_code == 200
            )
        assert (
            c.patch(ROWS, json={"key": {"id": 1}, "values": {"r": "-Infinity"}}).status_code == 200
        )
    with sqlite3.connect(path) as db:
        stored = db.execute("SELECT typeof(r), r, typeof(n), typeof(t) FROM items ORDER BY id")
        assert stored.fetchall() == [
            ("real", float("-inf"), "real", "text"),
            ("real", float("-inf"), "real", "text"),
        ]
    db.close()


def test_sqlite_studio_rebuild_keeps_views_and_triggers(tmp_path: Path) -> None:
    path = tmp_path / "dependents.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE items(id INTEGER PRIMARY KEY, title TEXT);
        CREATE TABLE log(id INTEGER PRIMARY KEY, msg TEXT NOT NULL);
        CREATE VIEW v AS SELECT id, title FROM items;
        CREATE TRIGGER ti AFTER INSERT ON log BEGIN UPDATE items SET title = new.msg; END;
        CREATE TRIGGER tu AFTER UPDATE OF msg ON log BEGIN DELETE FROM items; END;
        CREATE TRIGGER td AFTER DELETE ON log BEGIN INSERT INTO items(title) VALUES ('x'); END;
        CREATE TRIGGER tv INSTEAD OF UPDATE ON v BEGIN UPDATE items SET title = new.title; END;
        INSERT INTO items VALUES(1,'one');
        """)
    with client(path) as c:
        change = {
            "schema": "main",
            "table": "items",
            "operation": "alter_column",
            "name": "title",
            "not_null": True,
        }
        result = c.post("/api/ddl/apply", json=change)
        assert result.status_code == 200, result.text
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO log(msg) VALUES ('two')")
        db.execute("UPDATE v SET title = 'three'")
        assert db.execute("SELECT * FROM v").fetchall() == [(1, "three")]
