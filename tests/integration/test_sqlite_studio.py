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
