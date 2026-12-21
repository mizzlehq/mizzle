"""Re-created views, rebuilt columns and unmanaged references keep what they had (K7)."""

import asyncio
import enum
import uuid
from typing import cast, final, override

import asyncpg
import pytest

from mizzle import Constraint, Database, QueryBuilder, Table, View, check, index, policy, rls, sql
from mizzle.core.errors import DatabaseError
from mizzle.core.snapshot import Snapshot, empty_snapshot
from mizzle.core.sql.nodes import Node
from mizzle.core.steps import Statement
from mizzle.dialects.postgres.driver import PostgresDriver
from mizzle.kit.diff import diff
from mizzle.kit.snapshot import build_snapshot
from mizzle.pg import integer, pg_enum, serial, text, varchar
from tests.integration.test_kit_cli import kit_url
from tests.integration.test_kit_unmanaged import (
    Items,
    apply,
    dialect,
    execute,
    fetch_one,
    items_view,
    live,
    migrate,
)

__all__ = ["kit_url"]  # fixture


async def test_saved_migration_keeps_literal_in_transaction(kit_url: str) -> None:
    from mizzle.kit.journal import format_sql, parse_sql

    await execute(kit_url, "CREATE TABLE notes (body text)")
    statements = [
        Statement("INSERT INTO notes VALUES ($body$first\n-- mizzle:no-transaction\nlast$body$)"),
        Statement("SELECT 1 / 0"),
    ]
    with pytest.raises(DatabaseError, match="22012"):
        await apply(kit_url, parse_sql(format_sql(statements)))
    assert (await fetch_one(kit_url, "SELECT count(*) FROM notes"))[0] == 0


async def test_recreated_view_keeps_column_comments_defaults_and_grantors(
    kit_url: str, pg_url: str
) -> None:
    # K7-1: column comments and defaults went, and a grant made by a grantee with grant
    # option came back as the owner's, so revoking that grantee no longer cascaded.
    a, b = (f"mizzle_k7_{n}_{uuid.uuid4().hex[:6]}" for n in "ab")
    v1 = build_snapshot([Items, items_view("")], dialect)
    await migrate(kit_url, empty_snapshot("postgresql"), v1)
    await execute(pg_url, f"CREATE ROLE {a}; CREATE ROLE {b}")
    try:
        await execute(
            kit_url,
            "COMMENT ON COLUMN v_items.name IS 'the name'; "
            "ALTER VIEW v_items ALTER COLUMN name SET DEFAULT 'x'; "
            f"GRANT SELECT ON v_items TO {a} WITH GRANT OPTION; "
            f"GRANT UPDATE (name) ON v_items TO {a} WITH GRANT OPTION; "
            f"SET ROLE {a}; GRANT SELECT ON v_items TO {b}; GRANT UPDATE (name) ON v_items TO {b}",
        )
        await migrate(kit_url, v1, build_snapshot([Items, items_view(" WHERE id > 0")], dialect))
        row = await fetch_one(
            kit_url,
            "SELECT col_description('v_items'::regclass, 2) AS comment, "
            "(SELECT pg_get_expr(adbin, adrelid) FROM pg_attrdef "
            "WHERE adrelid = 'v_items'::regclass) AS default, "
            "(SELECT relacl::text FROM pg_class WHERE oid = 'v_items'::regclass) AS acl, "
            "(SELECT attacl::text FROM pg_attribute WHERE attrelid = 'v_items'::regclass "
            "AND attname = 'name') AS column_acl",
        )
        assert row["comment"] == "the name" and row["default"] == "'x'::text"
        assert f"{b}=r/{a}" in row["acl"] and f"{b}=w/{a}" in row["column_acl"]
    finally:
        await execute(kit_url, f"DROP OWNED BY {a}, {b}")
        await execute(pg_url, f"DROP ROLE {a}, {b}")


async def test_recreating_a_view_refuses_a_grantor_it_cannot_set_role_to(
    kit_url: str, pg_url: str
) -> None:
    # K8-4: the check asked for membership, but PostgreSQL 16+ allows SET ROLE only with
    # the SET option: it failed with "permission denied to set role" instead.
    row = await fetch_one(pg_url, "SELECT current_setting('server_version_num')::int AS v")
    if row["v"] < 160000:
        pytest.skip("membership without SET is PostgreSQL 16+")
    a, m = (f"mizzle_k8_{n}_{uuid.uuid4().hex[:6]}" for n in "am")
    v1 = build_snapshot([Items, items_view("")], dialect)
    await migrate(kit_url, empty_snapshot("postgresql"), v1)
    await execute(pg_url, f"CREATE ROLE {a}; CREATE ROLE {m} LOGIN PASSWORD 'pw'")
    try:
        await execute(
            kit_url,
            f"GRANT CREATE ON SCHEMA public TO {m}; ALTER TABLE items OWNER TO {m}; "
            f"ALTER VIEW v_items OWNER TO {m}; SET ROLE {m}; "
            f"GRANT SELECT ON v_items TO {a} WITH GRANT OPTION; RESET ROLE; "
            f"SET ROLE {a}; GRANT SELECT ON v_items TO PUBLIC; RESET ROLE; "
            f"GRANT {a} TO {m} WITH INHERIT FALSE, SET FALSE",
        )
        base, _, database = kit_url.rpartition("/")
        host = base.rpartition("@")[2]
        with pytest.raises(DatabaseError, match="needs a custom migration"):
            await migrate(
                f"postgresql://{m}:pw@{host}/{database}",
                v1,
                build_snapshot([Items, items_view(" WHERE id > 0")], dialect),
            )
    finally:
        await execute(kit_url, f"DROP OWNED BY {a}, {m}")
        await execute(pg_url, f"DROP ROLE {a}, {m}")


async def test_a_foreign_key_to_an_unmanaged_table_is_not_read(kit_url: str) -> None:
    # K7-2: the FK to an extension's table was read, pull wrote no code for it, and the
    # next generate dropped it.
    await execute(
        kit_url,
        "CREATE EXTENSION pg_trgm; CREATE TABLE ext_t (id int PRIMARY KEY); "
        "ALTER EXTENSION pg_trgm ADD TABLE ext_t; CREATE SCHEMA other; "
        "CREATE TABLE other.o (id int PRIMARY KEY); CREATE TABLE places (id int PRIMARY KEY, "
        "e int REFERENCES ext_t, o int REFERENCES other.o)",
    )
    snapshot = await live(kit_url, ["public", "other"])
    assert list(snapshot["tables"]["public.places"]["foreign_keys"]) == ["places_o_fkey"]
    driver = await PostgresDriver.connect(kit_url, pool_size=1)
    try:
        async with driver.acquire() as conn:
            skipped = await dialect.skipped_objects(conn, ["public", "other"])
    finally:
        await driver.close()
    assert "foreign key places_e_fkey on places (it references ext_t)" in skipped


@pytest.mark.parametrize("reader", [False, True])
async def test_a_policy_naming_its_own_table_is_normalized(kit_url: str, reader: bool) -> None:
    # K7-3: `refs.t` failed on the temporary table, so the text stayed as written and
    # differed from the database's forever. K8-1: it was then created on the real table,
    # which queued an ACCESS EXCLUSIVE lock behind an open reader (and blocked every read).
    @final
    class Totals(Table, name="totals"):
        id = serial().primary_key()
        total = integer()

    @final
    class Refs(Table, name="refs"):
        id = serial().primary_key()
        t = integer()

        @classmethod
        @override
        def config(cls) -> list[Constraint]:
            using = sql("exists (select 1 from totals i where i.total = refs.t)")
            return [rls(), policy("by_total", using=using)]

    v1 = build_snapshot([Totals, Refs], dialect)
    await migrate(kit_url, empty_snapshot("postgresql"), v1)
    other = await asyncpg.connect(kit_url)
    driver = await PostgresDriver.connect(kit_url, pool_size=1)
    try:
        if reader:
            await other.execute("BEGIN; SELECT * FROM refs")
        async with driver.acquire() as conn:
            normalized = await asyncio.wait_for(dialect.normalize_snapshot(conn, v1), 10)
    finally:
        await other.close()
        await driver.close()
    current = await live(kit_url)
    assert diff(current, normalized, compare_expressions=False, normalized=True) == []


def owned(with_policies: bool) -> Snapshot:
    @final
    class Owned(Table, name="owned", schema="app"):
        id = serial().primary_key()
        owner = text()
        x = integer()

        @classmethod
        @override
        def config(cls) -> list[Constraint]:
            if not with_policies:
                return []
            return [
                rls(),
                policy("own", using=sql("app.owned.owner = current_user")),
                policy("row", using=sql("app.mine(owned)")),
                check("pos", sql("owned.x > 0")),  # K9-5
                check("qualified", sql("app.owned.x < 10")),
            ]

    return build_snapshot([Owned], dialect)


@pytest.mark.parametrize("reader", [False, True])
async def test_a_policy_or_check_naming_its_table_by_schema_or_row_type_is_normalized(
    kit_url: str, reader: bool
) -> None:
    # K9-1: `app.owned.owner` and `mine(owned)` failed on both temporary tables, so the text
    # stayed as written and push altered the policy every time. They are made on the real
    # table only when its lock is free right now: with a reader in, never wait (K8-1).
    # K9-5: a CHECK naming its own table was dropped and added again every push.
    await execute(kit_url, "CREATE SCHEMA app")
    v0, v1 = owned(False), owned(True)
    await migrate(kit_url, empty_snapshot("postgresql"), v0)
    await execute(
        kit_url,
        "CREATE FUNCTION app.mine(app.owned) RETURNS boolean LANGUAGE sql "
        "AS 'SELECT $1.owner = current_user'",
    )
    await migrate(kit_url, v0, v1)
    other = await asyncpg.connect(kit_url)
    driver = await PostgresDriver.connect(kit_url, pool_size=1)
    try:
        if reader:
            await other.execute("BEGIN; SELECT * FROM app.owned")
        async with driver.acquire() as conn:
            started = asyncio.get_running_loop().time()
            normalized = await asyncio.wait_for(dialect.normalize_snapshot(conn, v1), 10)
            elapsed = asyncio.get_running_loop().time() - started
    finally:
        await other.close()
        await driver.close()
    current = await live(kit_url, ["app"])
    changes = diff(current, normalized, compare_expressions=False, normalized=True)
    if reader:  # kept as written, at once (lock_timeout is 2s)
        assert elapsed < 1.5 and changes
    else:
        assert changes == []


def calc(expression: str, with_view: bool = False) -> Snapshot:
    @final
    class Calc(Table, name="calc"):
        id = serial().primary_key()
        name = text()
        b = text().generated_always_as(sql(expression)).comment("computed")

    @final
    class VCalc(View, name="v_calc"):
        b = text()

        @classmethod
        @override
        def query(cls, db: QueryBuilder) -> Node:
            return sql("SELECT b FROM calc")

    return build_snapshot([Calc, VCalc] if with_view else [Calc], dialect)


async def comment_of_b(url: str) -> object:
    row = await fetch_one(
        url,
        "SELECT col_description('calc'::regclass, (SELECT attnum FROM pg_attribute "
        "WHERE attrelid = 'calc'::regclass AND attname = 'b')) AS c",
    )
    return row["c"]


async def test_making_a_column_generated_keeps_its_comment(kit_url: str) -> None:
    # K7-4: the rebuilt column lost its comment, and generate saw no change.
    @final
    class Plain(Table, name="calc"):
        id = serial().primary_key()
        name = text()
        b = text().comment("computed")

    v1 = build_snapshot([Plain], dialect)
    await migrate(kit_url, empty_snapshot("postgresql"), v1)
    await migrate(kit_url, v1, calc("lower(name)"))
    assert await comment_of_b(kit_url) == "computed"


async def test_a_new_expression_before_pg17_keeps_the_comment_and_managed_views(
    kit_url: str,
) -> None:
    # K7-4: the < 17 branch drops the column and adds it again without its comment.
    # K7-5: a managed view on the column was taken for an unmanaged one, so it failed.
    v1, v2 = calc("lower(name)", with_view=True), calc("upper(name)", with_view=True)
    await migrate(kit_url, empty_snapshot("postgresql"), v1)
    await execute(kit_url, "INSERT INTO calc (name) VALUES ('Ab')")
    old_branch = [
        Statement(s.sql.replace(">=) 170000", ">=) 9900000")) for s in dialect.render(diff(v1, v2))
    ]
    await apply(kit_url, old_branch)
    assert await comment_of_b(kit_url) == "computed"
    assert (await fetch_one(kit_url, "SELECT b FROM v_calc"))["b"] == "AB"


def mail(width: int) -> Snapshot:
    @final
    class Mail(Table, name="mail"):
        id = serial().primary_key()
        email = varchar(width)
        lower_email = text().generated_always_as(sql("lower(email)"))

        @classmethod
        @override
        def config(cls) -> list[Constraint]:
            return [index("mail_lower").on(cls.lower_email)]

    return build_snapshot([Mail], dialect)


async def test_a_type_change_under_a_generated_column(kit_url: str) -> None:
    # H11-1: PostgreSQL cannot change the type of a column a generated column uses, so
    # migrate failed. The generated column is dropped and added again after the change,
    # with its index; no data is lost (it is computed), so no --allow-data-loss either.
    v1, v2 = mail(20), mail(40)
    await migrate(kit_url, empty_snapshot("postgresql"), v1)
    await execute(kit_url, "INSERT INTO mail (email) VALUES ('A@X.io')")
    steps = diff(v1, v2)
    assert not any(s.data_loss for s in steps)
    await migrate(kit_url, v1, v2)
    row = await fetch_one(kit_url, "SELECT email, lower_email FROM mail")
    assert (row["email"], row["lower_email"]) == ("A@X.io", "a@x.io")
    assert await fetch_one(kit_url, "SELECT 1 AS i FROM pg_indexes WHERE indexname = 'mail_lower'")
    current = await live(kit_url, ["public"])
    assert diff(current, v2, compare_expressions=False) == []


def doubled(wide: bool) -> Snapshot:
    from mizzle.pg import bigint

    kind = bigint if wide else integer

    @final
    class Nums(Table, name="nums"):
        id = serial().primary_key()
        n = kind().not_null()
        doubled = kind().generated_always_as(sql("n * 2"))

    return build_snapshot([Nums], dialect)


async def test_a_source_and_its_generated_column_widened_together(kit_url: str) -> None:
    # B10: n and its generated doubled = n * 2 both go from integer to bigint. The
    # generated column was left out of the rebuild (its own type changed), so ALTER of n
    # failed: PostgreSQL does not change a column a generated column uses.
    v1, v2 = doubled(False), doubled(True)
    await migrate(kit_url, empty_snapshot("postgresql"), v1)
    await execute(kit_url, "INSERT INTO nums (n) VALUES (21)")
    await migrate(kit_url, v1, v2)
    row = await fetch_one(kit_url, "SELECT n, doubled FROM nums")
    assert (row["n"], row["doubled"]) == (21, 42)
    current = await live(kit_url, ["public"])
    assert diff(current, v2, compare_expressions=False) == []


def coded(fillfactor: int) -> Snapshot:
    from mizzle import unique_index

    @final
    class Codes(Table, name="codes"):
        id = serial().primary_key()
        code = integer().not_null()

        @classmethod
        @override
        def config(cls) -> list[Constraint]:
            return [unique_index("codes_code").on(cls.code).with_(fillfactor=fillfactor)]

    @final
    class Uses(Table, name="uses"):
        id = serial().primary_key()
        code = integer().references(lambda: Codes.code)

    return build_snapshot([Codes, Uses], dialect)


async def test_a_unique_index_a_foreign_key_uses_is_replaced(kit_url: str) -> None:
    # B11: a foreign key can be backed by a standalone unique index. Changing that index
    # (fillfactor 80 -> 90) drops and creates it, and DROP INDEX failed while the foreign
    # key used it. The foreign key is dropped first and added back after.
    v1, v2 = coded(80), coded(90)
    await migrate(kit_url, empty_snapshot("postgresql"), v1)
    await execute(kit_url, "INSERT INTO codes (code) VALUES (7)")
    await execute(kit_url, "INSERT INTO uses (code) VALUES (7)")
    await migrate(kit_url, v1, v2)
    current = await live(kit_url, ["public"])
    assert diff(current, v2, compare_expressions=False) == []


def collated(collation: str) -> Snapshot:
    @final
    class Words(Table, name="words"):
        id = serial().primary_key()
        word = text().collate(collation)

    @final
    class VWords(View, name="v_words"):
        word = text()

        @classmethod
        @override
        def query(cls, db: QueryBuilder) -> Node:
            return sql("SELECT word FROM words")

    return build_snapshot([Words, VWords], dialect)


async def test_a_collation_change_under_a_view(kit_url: str) -> None:
    # B12: ALTER COLUMN ... COLLATE is a type change to PostgreSQL, refused while a view
    # uses the column. The view was not dropped and created again around it.
    v1, v2 = collated("C"), collated("POSIX")
    await migrate(kit_url, empty_snapshot("postgresql"), v1)
    await execute(kit_url, "INSERT INTO words (word) VALUES ('b'), ('a')")
    await migrate(kit_url, v1, v2)
    row = await fetch_one(kit_url, "SELECT string_agg(word, ',' ORDER BY word) AS w FROM v_words")
    assert row["w"] == "a,b"
    current = await live(kit_url, ["public"])
    assert current["tables"]["public.words"]["columns"]["word"].get("collation") == "POSIX"
    assert "public.v_words" in current.get("views", {})


def kinds(values: tuple[str, ...]) -> Snapshot:
    kind_enum = cast(type[enum.StrEnum], enum.StrEnum("Kind", {v.upper(): v for v in values}))

    @final
    class Kinds(Table, name="kinds"):
        kind = pg_enum(kind_enum, type_name="kind").primary_key()
        is_a = integer().generated_always_as(sql("CASE WHEN kind = 'a' THEN 1 ELSE 0 END"))

    @final
    class Things(Table, name="things"):
        id = serial().primary_key()
        kind = pg_enum(kind_enum, type_name="kind").not_null().references(lambda: Kinds.kind)

    return build_snapshot([Kinds, Things], dialect)


async def test_an_enum_under_a_foreign_key_is_created_again(kit_url: str) -> None:
    # H14-1: converting a key column while a foreign key joined it to a column still of the
    # old type failed ("foreign key constraint cannot be implemented").
    v1, v2 = kinds(("a", "b", "c")), kinds(("b", "a"))
    await migrate(kit_url, empty_snapshot("postgresql"), v1)
    await execute(
        kit_url, "INSERT INTO kinds VALUES ('a'), ('b'); INSERT INTO things (kind) VALUES ('a')"
    )
    await migrate(kit_url, v1, v2)
    row = await fetch_one(
        kit_url, "SELECT kind::text AS k, is_a FROM kinds JOIN things USING (kind)"
    )
    assert (row["k"], row["is_a"]) == ("a", 1)
    current = await live(kit_url, ["public"])
    assert diff(current, v2, compare_expressions=False) == []


async def test_open_connections_survive_an_enum_created_again(kit_url: str) -> None:
    # H15-1: before PostgreSQL 17, every pooled connection kept plans for the old type and
    # failed each query on it ("cache lookup failed for type") until the app restarted.
    v1, v2 = kinds(("a", "b")), kinds(("b", "a"))
    await migrate(kit_url, empty_snapshot("postgresql"), v1)
    await execute(
        kit_url, "INSERT INTO kinds VALUES ('a'), ('b'); INSERT INTO things (kind) VALUES ('a')"
    )
    things = v1["tables"]["public.things"]
    assert things["columns"]["kind"]["type"] == "kind"
    async with await Database.connect(kit_url, pool_size=1) as db:
        query = sql("SELECT kind::text AS k FROM things WHERE kind = {}::kind", "a")
        assert await db.execute(query) == [{"k": "a"}]
        await migrate(kit_url, v1, v2)
        assert await db.execute(query) == [{"k": "a"}]
        async with db.transaction() as tx:  # a fresh transaction works as well
            assert await tx.execute(query) == [{"k": "a"}]


@pytest.mark.parametrize("name", ["text", "numeric", "integer", "MyStatus", "shop.MyStatus"])
async def test_migrate_enum_with_quoted_or_builtin_name(kit_url: str, name: str) -> None:
    from mizzle.kit.dsl import to_snapshot

    source = (
        f"enum {name} {{ cold, hot }}\ntable demo {{\n v {name}\n vs {name}[]\n n `integer`\n}}"
    )
    first = to_snapshot(source)
    more = to_snapshot(source.replace("cold, hot", "cold, hot, warm"))
    reordered = to_snapshot(source.replace("cold, hot", "hot, warm, cold"))
    await migrate(kit_url, empty_snapshot("postgresql"), first)
    await execute(kit_url, "INSERT INTO demo VALUES ('cold', '{hot,cold}', 1)")
    await migrate(kit_url, first, more)
    await execute(kit_url, "INSERT INTO demo VALUES ('warm', '{warm}', 2)")
    await migrate(kit_url, more, reordered)
    result = await fetch_one(
        kit_url, "SELECT v::text, vs::text, n FROM demo ORDER BY demo.v LIMIT 1"
    )
    assert tuple(result) == ("warm", "{warm}", 2)
    await migrate(kit_url, reordered, empty_snapshot("postgresql"))


@pytest.mark.parametrize("name", ["e" * 63, "界" * 21, "status"])
async def test_enum_replacement_name(kit_url: str, name: str) -> None:
    from mizzle.kit.dsl import to_snapshot

    src = f"enum `{name}` {{ a, b }}\nenum status__mizzle_old {{ c }}\ntable demo {{ v `{name}` }}"
    old = to_snapshot(src)
    await migrate(kit_url, empty_snapshot("postgresql"), old)
    await execute(kit_url, "INSERT INTO demo VALUES ('a')")
    await migrate(kit_url, old, to_snapshot(src.replace("a, b", "b, a")))
    assert (await fetch_one(kit_url, "SELECT v FROM demo"))[0] == "a"


@pytest.mark.parametrize("modifier", ["", "@materialized"])
async def test_view_of_replaced_enum(kit_url: str, modifier: str) -> None:
    from mizzle.kit.dsl import to_snapshot

    src = f"enum mood {{ a, b }}\nview v {modifier} {{ v mood }} as (SELECT 'a'::mood AS v)"
    old = to_snapshot(src)
    await migrate(kit_url, empty_snapshot("postgresql"), old)
    await migrate(kit_url, old, to_snapshot(src.replace("a, b", "b, a")))
    assert (await fetch_one(kit_url, "SELECT v FROM v"))[0] == "a"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("n int", "n bigint\n doubled bigint @generated(n * 2)"),
        ("n int\n doubled bigint @generated(n * 2)", "n bigint"),
        (
            'n text @collate("C")\n folded text @generated(lower(n))',
            'n text @collate("POSIX")\n folded text @generated(lower(n))',
        ),
    ],
)
async def test_generated_column_order(kit_url: str, before: str, after: str) -> None:
    from mizzle.kit.dsl import to_snapshot

    old, new = (to_snapshot(f"table demo {{\n {cols}\n}}") for cols in (before, after))
    await migrate(kit_url, empty_snapshot("postgresql"), old)
    await execute(kit_url, "INSERT INTO demo(n) VALUES ('5')")
    await migrate(kit_url, old, new)
    assert (await fetch_one(kit_url, "SELECT n::text FROM demo"))[0] == "5"


async def test_keep_stored_value_while_widening_source(kit_url: str) -> None:
    from mizzle.kit.dsl import to_snapshot

    old = to_snapshot("table demo {\n n int\n doubled bigint? @generated(n * 2)\n}")
    new = to_snapshot("table demo {\n n bigint\n doubled bigint?\n}")
    await migrate(kit_url, empty_snapshot("postgresql"), old)
    await execute(kit_url, "INSERT INTO demo(n) VALUES (5)")
    await migrate(kit_url, old, new)
    await execute(kit_url, "UPDATE demo SET n=8")
    assert (await fetch_one(kit_url, "SELECT doubled FROM demo"))[0] == 10
    assert not any(step.data_loss for step in diff(old, new))


async def test_rename_and_widen_generated_source(kit_url: str) -> None:
    from mizzle.kit.diff import StrictRenames
    from mizzle.kit.dsl import to_snapshot

    old = to_snapshot("table demo {\n n int\n doubled bigint @generated(n * 2)\n}")
    new = to_snapshot("table demo {\n amount bigint\n doubled bigint @generated(amount * 2)\n}")
    await migrate(kit_url, empty_snapshot("postgresql"), old)
    await execute(kit_url, "INSERT INTO demo(n) VALUES (5)")
    steps = diff(old, new, StrictRenames({"demo.n": "amount"}))
    await apply(kit_url, dialect.render(steps))
    await execute(kit_url, "UPDATE demo SET amount=9")
    assert (await fetch_one(kit_url, "SELECT doubled FROM demo"))[0] == 18


@pytest.mark.parametrize(
    "extra",
    [
        "label text @default('a'::mood::text)",
        "@@check(n > 0 OR 'a'::mood < 'b'::mood)",
        "ok bool @generated(n > 0 OR 'a'::mood < 'b'::mood)",
        "@@policy(visible) @for(select) @using(n > 0 OR 'a'::mood < 'b'::mood)",
        "@@index(n) @where(n > 0 OR 'a'::mood < 'b'::mood)",
    ],
    ids=["default", "check", "generated", "policy", "index"],
)
async def test_replaced_enum_in_expression(kit_url: str, extra: str) -> None:
    from mizzle.kit.dsl import to_snapshot

    src = f"enum mood {{ a, b }}\ntable demo {{\n n int\n {extra}\n}}"
    old, new = to_snapshot(src), to_snapshot(src.replace("a, b", "b, a"))
    await migrate(kit_url, empty_snapshot("postgresql"), old)
    await execute(kit_url, "INSERT INTO demo(n) VALUES (1)")
    await migrate(kit_url, old, new)
    # Recreating just the enum or deleting the dependent object leaves drift.
    actual = (await live(kit_url))["tables"]["public.demo"]
    expected = new["tables"]["public.demo"]
    for group in ("checks", "policies", "indexes", "columns"):
        assert actual.get(group, {}).keys() == expected.get(group, {}).keys()
    if "label" in expected["columns"]:
        assert (await fetch_one(kit_url, "INSERT INTO demo(n) VALUES (2) RETURNING label"))[
            0
        ] == "a"
    if "ok" in expected["columns"]:
        await execute(kit_url, "UPDATE demo SET n=0")
        assert (await fetch_one(kit_url, "SELECT ok FROM demo"))[0] is False


@pytest.mark.parametrize(
    "increment, start, existing, expected",
    [
        (-1, -1, -1, -2),
        (5, 1, 1, 6),
        (-4, -2, -7, -10),
        (5, 8, 7, 8),
        (5, 1, 2147483647, 2147483651),
        (-7, -3, None, -3),
        (3, 1, -(2**63), 1),
    ],
)
async def test_add_identity_respects_progression(
    kit_url: str, increment: int, start: int, existing: int | None, expected: int
) -> None:
    from mizzle.kit.dsl import to_snapshot

    old = to_snapshot("table jobs { id bigint @id }")
    new = to_snapshot(
        f"table jobs {{ id bigint @id @identity(start: {start}, increment: {increment}) }}"
    )
    await migrate(kit_url, empty_snapshot("postgresql"), old)
    if existing is not None:
        await execute(kit_url, f"INSERT INTO jobs VALUES ({existing})")
    await migrate(kit_url, old, new)
    assert (await fetch_one(kit_url, "INSERT INTO jobs DEFAULT VALUES RETURNING id"))[0] == expected


@pytest.mark.parametrize("expression", ["lower(mood)", "coalesce(label, 'mood')"])
async def test_enum_reorder_leaves_unrelated_generated_columns(
    kit_url: str, expression: str
) -> None:
    from mizzle.kit.dsl import to_snapshot

    src = f"""enum mood {{ a,b }}
    table tags {{
        mood text
        display text @generated({expression})
        label text
    }}"""
    old = to_snapshot(src)
    await migrate(kit_url, empty_snapshot("postgresql"), old)
    await execute(kit_url, "GRANT SELECT(display) ON tags TO PUBLIC")
    await migrate(kit_url, old, to_snapshot(src.replace("a,b", "b,a")))


@pytest.mark.parametrize(("name", "reference"), [('n"items', '"n""items"'), ("Äpfel", "Äpfel")])
async def test_generated_source_identifier(kit_url: str, name: str, reference: str) -> None:
    from mizzle.pg import bigint

    def snapshot(wide: bool) -> Snapshot:
        class Demo(Table, name="demo"):
            n = (bigint if wide else integer)(name)
            doubled = bigint().generated_always_as(sql(f"{reference} * 2"))

        return build_snapshot([Demo], dialect)

    old = snapshot(False)
    await migrate(kit_url, empty_snapshot("postgresql"), old)
    await migrate(kit_url, old, snapshot(True))


async def test_enum_array_dimensions_and_literal_brackets(kit_url: str) -> None:
    from mizzle.pg import array
    from tests.models import Role

    class Demo(Table, name="demo"):
        matrix = array(array(pg_enum(Role, type_name="mood")))
        scalar = pg_enum(Role, type_name="state[]")

    snapshot = build_snapshot([Demo], dialect)
    await migrate(kit_url, empty_snapshot("postgresql"), snapshot)
    await execute(kit_url, "INSERT INTO demo VALUES ('{{user,admin}}','user')")
    assert (await live(kit_url))["enums"] == snapshot["enums"]


@pytest.mark.parametrize("binary", [False, True])
async def test_json_array_decimal_default_and_write(kit_url: str, binary: bool) -> None:
    from decimal import Decimal

    from mizzle.pg import array, json, jsonb

    price = "1.00000000000000000001"
    docs = [{"price": Decimal(price)}]

    class Demo(Table, name="demo"):
        data = array(jsonb() if binary else json()).default(docs)

    snapshot = build_snapshot([Demo], dialect)
    await migrate(kit_url, empty_snapshot("postgresql"), snapshot)
    async with await Database.connect(kit_url) as db:
        await db.insert(Demo).values(data=docs)
        await db.execute(sql("INSERT INTO demo DEFAULT VALUES"))
        assert (
            await db.execute(sql("SELECT data[1]->>'price' AS p FROM demo")) == [{"p": price}] * 2
        )


async def test_cast_enum_dimensions(kit_url: str) -> None:
    from mizzle import cast as sql_cast
    from mizzle.pg import array
    from tests.models import Role

    class Demo(Table, name="demo"):
        matrix = array(array(pg_enum(Role, type_name="mood")))
        scalar = pg_enum(Role, type_name="state[]")

    await migrate(kit_url, empty_snapshot("postgresql"), build_snapshot([Demo], dialect))
    await execute(kit_url, "INSERT INTO demo VALUES ('{{user,admin}}','user')")
    async with await Database.connect(kit_url) as db:
        [(matrix, scalar)] = await db.select(
            sql_cast(Demo.matrix, Demo.matrix), sql_cast(Demo.scalar, Demo.scalar)
        ).from_(Demo)
        assert matrix == [[Role.USER, Role.ADMIN]]
        assert scalar is Role.USER


async def test_json_array_default_preserves_float(kit_url: str) -> None:
    from mizzle.pg import array, json

    class Demo(Table, name="demo"):
        data = array(json[float]()).default([1e20])

    await migrate(kit_url, empty_snapshot("postgresql"), build_snapshot([Demo], dialect))
    await execute(kit_url, "INSERT INTO demo DEFAULT VALUES")
    assert (await fetch_one(kit_url, "SELECT data[1]::text FROM demo"))[0] == "1e+20"


async def test_nested_jsonb_array_default_matches_catalog(kit_url: str) -> None:
    from mizzle.pg import array, jsonb

    class Demo(Table, name="demo"):
        data = array(array(jsonb[object]())).default([[{"b": 2, "a": "ü"}]])

    snapshot = build_snapshot([Demo], dialect)
    await migrate(kit_url, empty_snapshot("postgresql"), snapshot)
    assert diff(await live(kit_url), snapshot) == []


@pytest.mark.parametrize("name", ["json", "jsonb"])
async def test_enum_named_like_json_defaults(kit_url: str, name: str) -> None:
    from mizzle import cast as sql_cast
    from mizzle.pg import array
    from tests.models import Role

    class Demo(Table, name="demo"):
        scalar = pg_enum(Role, type_name=name).default(Role.USER)
        roles = array(pg_enum(Role, type_name=name)).default([Role.ADMIN])

    snapshot = build_snapshot([Demo], dialect)
    await migrate(kit_url, empty_snapshot("postgresql"), snapshot)
    row = await fetch_one(kit_url, "INSERT INTO demo DEFAULT VALUES RETURNING scalar, roles[1]")
    assert tuple(row) == ("user", "admin")

    async with await Database.connect(kit_url) as db:
        [(role,)] = await db.select(sql_cast(sql("'user'"), Demo.scalar)).from_(Demo)
        assert role is Role.USER


@pytest.mark.parametrize(
    ("expression", "expected"),
    [("'mood'::regtype::text", "mood"), ("mood E'a'::text", "a")],
)
async def test_enum_replacement_rebinds_typed_literals(
    kit_url: str, expression: str, expected: str
) -> None:
    from mizzle.kit.dsl import to_snapshot

    src = f"enum mood {{a,b}}\ntable tags {{ v text @default({expression}) }}"
    old = to_snapshot(src)
    await migrate(kit_url, empty_snapshot("postgresql"), old)
    await migrate(kit_url, old, to_snapshot(src.replace("a,b", "b,a")))
    assert (await fetch_one(kit_url, "INSERT INTO tags DEFAULT VALUES RETURNING v"))[0] == expected


async def migrated(
    kit_url: str, before: str, after: str, setup: str = "", renames: dict[str, str] | None = None
) -> None:
    """Migrate empty -> ``before``, run ``setup``, migrate to ``after``: no drift is left."""
    from mizzle.kit.diff import StrictRenames, no_renames
    from mizzle.kit.dsl import to_snapshot

    old, new = to_snapshot(before), to_snapshot(after)
    await migrate(kit_url, empty_snapshot("postgresql"), old)
    if setup:
        await execute(kit_url, setup)
    resolve = no_renames if renames is None else StrictRenames(renames)
    await apply(kit_url, dialect.render(diff(old, new, resolve)))
    assert diff(await live(kit_url), new, compare_expressions=False) == []


@pytest.mark.parametrize(
    ("before", "after", "value"),
    [("text", "uuid", "'6f1c1d9e-1b1a-4f6e-9a77-1d1c1e1f1a1b'"), ("integer", "bigint", "7")],
)
async def test_both_sides_of_a_foreign_key_change_type(
    kit_url: str, before: str, after: str, value: str
) -> None:
    # F01: parent.id and child.pid went text -> uuid together; ALTER of the first failed
    # ("foreign key constraint cannot be implemented"). The foreign key is dropped first and
    # added back after.
    src = "table parent {\n id T @id\n}\ntable child {\n id serial @id\n pid T -> parent.id\n}"
    await migrated(
        kit_url,
        src.replace(" T", f" {before}"),
        src.replace(" T", f" {after}"),
        f"INSERT INTO parent VALUES ({value}); INSERT INTO child (pid) VALUES ({value})",
    )
    assert (await fetch_one(kit_url, "SELECT pid::text FROM child"))[0] == value.strip("'")


async def test_a_column_dropped_with_its_generated_columns(kit_url: str) -> None:
    # F02: DROP COLUMN a ran before DROP COLUMN g and failed: g = a * 2 depends on it.
    await migrated(
        kit_url,
        "table t {\n id serial @id\n a integer\n g integer @generated(a * 2)\n}",
        "table t {\n id serial @id\n}",
        "INSERT INTO t (a) VALUES (1)",
    )


async def test_a_new_generated_column_declared_before_its_new_sources(kit_url: str) -> None:
    # F03: ADD COLUMN total AS (price * qty) ran before price and qty existed.
    await migrated(
        kit_url,
        "table t {\n id serial @id\n}",
        "table t {\n id serial @id\n total integer? @generated(price * qty)\n"
        " price integer?\n qty integer?\n}",
        "INSERT INTO t DEFAULT VALUES",
    )


@pytest.mark.parametrize("unlogged", [True, False])
async def test_tables_joined_by_a_foreign_key_change_logged_together(
    kit_url: str, unlogged: bool
) -> None:
    # F04: a logged table cannot reference an unlogged one, so SET UNLOGGED goes to the
    # referencing table first and SET LOGGED to the referenced one first. Declared in the
    # order that failed: users first going unlogged, posts first going logged.
    users = "table users OPT {\n id serial @id\n}\n"
    posts = "table posts OPT {\n id serial @id\n uid integer -> users.id\n}\n"
    src = users + posts if unlogged else posts + users
    await migrated(
        kit_url,
        src.replace("OPT", "" if unlogged else "@unlogged"),
        src.replace("OPT", "@unlogged" if unlogged else ""),
        "INSERT INTO users DEFAULT VALUES; INSERT INTO posts (uid) VALUES (1)",
    )


_STATUS_TABLE = (
    "table status {\n id serial @id\n label text\n}\n"
    "table tasks {\n id serial @id\n status_id integer -> status.id\n}"
)
_STATUS_ENUM = "enum status { open, closed }\ntable tasks {\n id serial @id\n status status?\n}"


@pytest.mark.parametrize(
    ("before", "after", "renames"),
    [
        (_STATUS_TABLE, _STATUS_ENUM, None),
        (_STATUS_ENUM, _STATUS_TABLE, None),
        (
            "table status {\n id serial @id\n}",
            "table status_legacy {\n id serial @id\n}\n" + _STATUS_ENUM,
            {"status": "status_legacy"},
        ),
        (
            "table orders_v2 {\n id serial @id\n}\n"
            "view orders { id integer } as (SELECT id FROM orders_v2)",
            "table orders {\n id serial @id\n}",
            {"orders_v2": "orders"},
        ),
        (
            "enum report { a }\ntable t {\n id serial @id\n r report?\n}",
            "table t {\n id serial @id\n}\nview report { id integer } as (SELECT 1 AS id)",
            None,
        ),
    ],
    ids=["table-to-enum", "enum-to-table", "rename-then-enum", "rename-over-view", "enum-to-view"],
)
async def test_a_name_moves_between_a_table_a_view_and_an_enum(
    kit_url: str, before: str, after: str, renames: dict[str, str] | None
) -> None:
    # F05: the object that took the name was created (or renamed to it) before the one that
    # held it was dropped: "type status already exists", "relation orders already exists".
    await migrated(kit_url, before, after, renames=renames)


async def test_an_identity_min_value_raised_above_its_current_value(kit_url: str) -> None:
    # F07: SET MINVALUE 50 SET START WITH 100 kept the sequence at 1, below the new minimum
    # ("RESTART value (1) cannot be less than MINVALUE (50)"). It restarts, past the rows.
    src = "table t {\n id integer @id @identity(by_default OPTS)\n v text?\n}"
    await migrated(
        kit_url,
        src.replace("OPTS", ""),
        src.replace("OPTS", ", start: 100, min_value: 50"),
        "INSERT INTO t (v) VALUES ('a'); INSERT INTO t (id) VALUES (120)",
    )
    assert (await fetch_one(kit_url, "INSERT INTO t DEFAULT VALUES RETURNING id"))[0] == 121


async def test_an_identity_whose_value_stays_inside_new_bounds_keeps_counting(
    kit_url: str,
) -> None:
    # F07 follow-up: narrowing the bounds restarted the sequence even when its value was
    # still inside them, so the ids of deleted rows (here 3..5) came back.
    src = "table t {\n id integer @id @identity(by_default OPTS)\n v text?\n}"
    await migrated(
        kit_url,
        src.replace("OPTS", ""),
        src.replace("OPTS", ", max_value: 1000"),
        "INSERT INTO t (v) SELECT 'x' FROM generate_series(1, 5); DELETE FROM t WHERE id > 2",
    )
    assert (await fetch_one(kit_url, "INSERT INTO t DEFAULT VALUES RETURNING id"))[0] == 6


async def test_a_renamed_not_valid_constraint_is_validated(kit_url: str) -> None:
    # F08: renaming the column renamed the foreign key and the check, and removing not_valid
    # with it emitted only RENAME CONSTRAINT: both stayed NOT VALID.
    src = (
        "table users {\n id serial @id\n}\ntable posts {\n id serial @id\n"
        ' C integer -> users.id NV\n @@check(C > 0) @name("posts_C_pos") NV\n}'
    )
    old = src.replace("C", "user_id")
    await migrated(
        kit_url,
        old.replace("NV", "@not_valid"),
        src.replace("C", "author_id").replace(" NV", ""),
        "INSERT INTO users DEFAULT VALUES; INSERT INTO posts (user_id) VALUES (1)",
        {"posts.user_id": "author_id"},
    )
    row = await fetch_one(
        kit_url,
        "SELECT bool_and(convalidated) FROM pg_constraint WHERE conrelid = 'posts'::regclass",
    )
    assert row[0] is True


@pytest.mark.parametrize(
    ("before", "after", "renames"),
    [
        ("enum aa { x, y }\nenum bb { p }", "enum aa { x }\nenum bb { p, q }", None),
        ("enum aa { a, b }", "enum aa { a, b2, c }", {"aa.b": "b2"}),
    ],
    ids=["replaced", "renamed-value"],
)
async def test_a_failed_migration_that_adds_an_enum_value_runs_again(
    kit_url: str, before: str, after: str, renames: dict[str, str] | None
) -> None:
    # G17: ADD VALUE runs outside the transaction, so the enum steps before it committed on
    # their own. When a later step failed, every run again failed on them ("type
    # aa__mizzle_old already exists", RENAME VALUE of a value that is gone). New values are
    # added first now, and the rest is one transaction.
    from mizzle.kit.diff import StrictRenames, no_renames
    from mizzle.kit.dsl import to_snapshot

    table = "\ntable t {\n id serial @id\n a aa?\n code text? U\n}"
    old = to_snapshot(before + table.replace(" U", ""))
    new = to_snapshot(after + table.replace(" U", " @unique"))
    await migrate(kit_url, empty_snapshot("postgresql"), old)
    await execute(kit_url, "INSERT INTO t (code) VALUES ('k'), ('k')")
    resolve = no_renames if renames is None else StrictRenames(renames)
    statements = dialect.render(diff(old, new, resolve))
    with pytest.raises(DatabaseError, match="could not create unique index"):
        await apply(kit_url, statements)
    await execute(kit_url, "DELETE FROM t WHERE id = 2")
    await apply(kit_url, statements)
    assert diff(await live(kit_url), new, compare_expressions=False) == []


@pytest.mark.parametrize("validated", [True, False], ids=["validated", "made-not-valid"])
async def test_a_foreign_key_whose_types_and_not_valid_change_together(
    kit_url: str, validated: bool
) -> None:
    # G36: the F01 match compared not_valid too, so removing (or adding) it with the type
    # change planned no drop and re-add: "foreign key constraint child_pid_fkey cannot be
    # implemented". Re-added in its new state; no VALIDATE of the dropped one.
    src = "table parent {\n id T @id\n}\ntable child {\n id serial @id\n pid T -> parent.id NV\n}"
    old, new = ("@not_valid", "") if validated else ("", "@not_valid")
    value = "'6f1c1d9e-1b1a-4f6e-9a77-1d1c1e1f1a1b'"
    await migrated(
        kit_url,
        src.replace(" T", " text").replace("NV", old),
        src.replace(" T", " uuid").replace("NV", new),
        f"INSERT INTO parent VALUES ({value}); INSERT INTO child (pid) VALUES ({value})",
    )
    row = await fetch_one(
        kit_url, "SELECT convalidated FROM pg_constraint WHERE conname = 'child_pid_fkey'"
    )
    assert row[0] is validated


async def test_a_foreign_key_whose_both_sides_change_collation(kit_url: str) -> None:
    # G39: only base-type changes counted as rebuilt for F01, so p.code and c.pc both made
    # nondeterministic failed: "foreign key constraint c_pc_fkey cannot be implemented".
    await execute(
        kit_url,
        "CREATE COLLATION ci (provider = icu, locale = 'und-u-ks-level2', deterministic = false)",
    )
    src = "table p {\n id serial @id\n code text @unique C\n}\ntable c {\n id serial @id\n"
    src += " pc text? -> p.code C\n}"
    await migrated(
        kit_url,
        src.replace(" C", ""),
        src.replace(" C", ' @collate("ci")'),
        "INSERT INTO p (code) VALUES ('a'); INSERT INTO c (pc) VALUES ('a')",
    )


async def test_an_identity_restarted_above_its_new_maximum(kit_url: str) -> None:
    # G37: pg_sequence_last_value() is NULL until nextval after setval(..., false) (or a
    # RESTART), so the bound check read the START value, kept the sequence, and failed:
    # "RESTART value (41) cannot be greater than MAXVALUE (30)". It restarts past the rows.
    src = "table t {\n id integer @id @identity(by_default OPTS)\n}"
    await migrated(
        kit_url,
        src.replace("OPTS", ""),
        src.replace("OPTS", ", max_value: 30"),
        "INSERT INTO t SELECT FROM generate_series(1, 25);"
        "SELECT setval(pg_get_serial_sequence('t', 'id'), 41, false)",
    )
    assert (await fetch_one(kit_url, "INSERT INTO t DEFAULT VALUES RETURNING id"))[0] == 26


async def test_an_identity_narrowed_with_its_bounds(kit_url: str) -> None:
    # G40: ALTER TYPE integer ran before the bounds were set, and the sequence kept
    # MAXVALUE 5000000000, out of range for integer (22023), even on an empty table.
    src = "table t {\n id TYPE @id @identity(by_default OPTS)\n v text?\n}"
    await migrated(
        kit_url,
        src.replace("TYPE", "bigint").replace("OPTS", ", max_value: 5000000000"),
        src.replace("TYPE", "integer").replace("OPTS", ""),
        "INSERT INTO t (v) VALUES ('x')",
    )
    row = await fetch_one(
        kit_url,
        "SELECT seqtypid::regtype::text, seqmax FROM pg_sequence"
        " WHERE seqrelid = 't_id_seq'::regclass",
    )
    assert tuple(row) == ("integer", 2147483647)
    assert (await fetch_one(kit_url, "INSERT INTO t DEFAULT VALUES RETURNING id"))[0] == 2


_T1 = "table t1 {\n id serial @id\n x integer?\n IX\n}\n"
_T2 = "table t2 {\n id serial @id\n y integer?\n IY\n}\n"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            _T1.replace("IX", '@@index(x) @name("ix_old")')
            + _T2.replace("IY", '@@index(y) @name("ix_new")'),
            _T1.replace("IX", '@@index(x) @name("ix_new")') + _T2.replace("IY", ""),
        ),
        (
            _T1.replace("IX", '@@index(x) @name("ix_a")')
            + _T2.replace("IY", '@@index(y) @name("ix_b")'),
            _T1.replace("IX", '@@index(x) @name("ix_b")'),
        ),
        (
            _T1.replace("IX", "") + _T2.replace("IY", '@@index(y) @name("ix_y")'),
            _T1.replace("IX", "")
            + 'view mv @materialized {\n x integer\n @@index(x) @name("ix_y")\n}'
            + " as (SELECT 1 AS x)",
        ),
        (
            _T1.replace("IX", "") + "table old_x {\n id serial @id\n}",
            _T1.replace("IX", '@@index(x) @name("old_x")'),
        ),
        (
            _T2.replace("IY", '@@index(y) @name("foo")'),
            "table foo {\n id serial @id\n}",
        ),
    ],
    ids=[
        "index-renamed-onto-dropped-index",
        "index-renamed-onto-dropped-tables-index",
        "dropped-tables-index-name-to-matview-index",
        "dropped-table-name-to-index",
        "dropped-tables-index-name-to-table",
    ],
)
async def test_a_relation_name_freed_by_a_drop_is_taken(
    kit_url: str, before: str, after: str
) -> None:
    # G38: tables, views, indexes and materialized views share one name space per schema.
    # A name was taken (by a rename, a table, an index) before the drop that frees it ran:
    # 'relation "ix_new" already exists'.
    await migrated(
        kit_url, before, after, "INSERT INTO t1 (x) VALUES (1)" if "t1" in before else ""
    )


async def test_a_role_owning_its_schema_migrates_without_create_on_the_database(
    kit_url: str, pg_url: str
) -> None:
    # G18 (F12 follow-up): CREATE SCHEMA IF NOT EXISTS checks CREATE on the database even
    # when the schema exists, so a role owning a schema a DBA made could not migrate.
    from mizzle.kit.dsl import to_snapshot

    user = f"kit_own_{uuid.uuid4().hex[:8]}"
    await execute(kit_url, f"CREATE ROLE {user} LOGIN PASSWORD 'pw'")
    try:
        await execute(kit_url, f"CREATE SCHEMA app AUTHORIZATION {user}")
        base, _, database = kit_url.rpartition("/")
        url = f"postgresql://{user}:pw@{base.rpartition('@')[2]}/{database}"
        new = to_snapshot("table app.posts {\n id serial @id\n}")
        await apply(url, dialect.render(diff(empty_snapshot("postgresql"), new)))
        assert (await fetch_one(kit_url, "SELECT to_regclass('app.posts')::text"))[0]
    finally:
        await execute(kit_url, f"DROP OWNED BY {user}")
        await execute(pg_url, f"DROP ROLE {user}")


async def test_a_dropped_tables_index_name_taken_while_its_sequence_is_used(
    kit_url: str,
) -> None:
    # H13: the new index took the name of a's index, so all of DROP TABLE a ran early,
    # while b.k still had nextval('a_id_seq') as default: "other objects depend on it".
    # Only the index is dropped early now.
    await migrated(
        kit_url,
        'table a {\n id serial @id\n n integer\n @@index(n) @name("ix")\n}\n'
        "table b {\n id serial @id\n k bigint @default(nextval('a_id_seq'))\n}",
        'table c {\n id serial @id\n n integer\n @@index(n) @name("ix")\n}\n'
        "table b {\n id serial @id\n k bigint @default(0)\n}",
        "INSERT INTO a (n) VALUES (1); INSERT INTO b DEFAULT VALUES",
    )
    assert (await fetch_one(kit_url, "SELECT k FROM b"))[0] == 2


_A = 'table a {\n id serial @id\n n integer\n @@index(n) @name("ix")\n}\n'
_V = "view a { id integer } as (SELECT 1 AS id)\n"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            _A + "table b {\n id serial @id\n n integer\n}",
            _V + 'table b {\n id serial @id\n n integer\n @@index(n) @name("ix")\n}',
        ),
        (
            _A + 'table b {\n id serial @id\n n integer\n @@index(n) @name("ix_b")\n}',
            _V + 'table b {\n id serial @id\n n integer\n @@index(n) @name("ix")\n}',
        ),
        ("table a {\n id serial @id\n}", _V + "table a_pkey {\n id serial @id\n}"),
    ],
    ids=["new-index", "renamed-index", "new-table-named-like-its-key"],
)
async def test_a_name_freed_by_a_table_a_view_replaces_is_taken(
    kit_url: str, before: str, after: str
) -> None:
    # H14: the table a view replaces was dropped after the creates and renames that took its
    # index's or key's name: 'relation "ix" already exists'.
    await migrated(kit_url, before, after)


@pytest.mark.parametrize("increment", [1, -1])
async def test_an_identity_narrowed_with_the_same_options(kit_url: str, increment: int) -> None:
    # H15: integer -> smallint with unchanged identity options ran a bare ALTER TYPE while
    # the sequence stood at 40000: "RESTART value (40000) cannot be greater than MAXVALUE".
    opts = "by_default" if increment == 1 else "by_default, increment: -1"
    src = f"table t {{\n id TYPE @id @identity({opts})\n v text?\n}}"
    await migrated(
        kit_url,
        src.replace("TYPE", "integer"),
        src.replace("TYPE", "smallint"),
        "INSERT INTO t (v) VALUES ('x');"
        f"SELECT setval(pg_get_serial_sequence('t', 'id'), {40000 * increment})",
    )
    row = await fetch_one(kit_url, "INSERT INTO t (v) VALUES ('y') RETURNING id")
    assert row[0] == 2 * increment


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            '@@unique(code) @name("u_old")\n @@check(a > 0) @name("x")',
            '@@unique(code) @name("x")',
        ),
        (
            '@@foreign_key(pid) -> p(id) @name("x")\n @@check(a > 0) @name("c_old")',
            '@@check(a > 0) @name("x")',
        ),
    ],
    ids=["unique-onto-dropped-check", "check-onto-dropped-foreign-key"],
)
async def test_a_constraint_renamed_onto_a_dropped_constraints_name(
    kit_url: str, before: str, after: str
) -> None:
    # H16: RENAME CONSTRAINT ran before the drop of the check or foreign key whose name it
    # took: 'constraint "x" for relation "t" already exists'.
    src = "table p {\n id serial @id\n}\ntable t {\n id serial @id\n a integer\n code text\n"
    src += " pid integer\n BODY\n}"
    await migrated(kit_url, src.replace("BODY", before), src.replace("BODY", after))


_X = 'table x {\n id serial @id\n n integer\n @@index(n) @name("IX")\n}\n'
_Y = 'table y {\n id serial @id\n n integer\n @@index(n) @name("IY")\n}\n'


@pytest.mark.parametrize(
    ("before", "after", "renames"),
    [
        (
            _X.replace("IX", "ix1") + _Y.replace("IY", "ix2"),
            _X.replace("IX", "ix2") + _Y.replace("IY", "ix3"),
            None,
        ),
        (
            _X.replace("IX", "ix1") + _Y.replace("IY", "ix2"),
            _X.replace("IX", "ix2") + _Y.replace("IY", "ix1"),
            None,
        ),
        (
            "table t {\n id serial @id\n}\n" + _X.replace("IX", "archive"),
            "table archive {\n id serial @id\n}\n" + _X.replace("IX", "x_n_idx"),
            {"t": "archive"},
        ),
        (
            _X.replace("IX", "ix1")
            + _Y.replace("IY", "ix2")
            + 'table z {\n id serial @id\n n integer\n @@index(n) @name("ix3")\n}\n',
            _X.replace("IX", "ix2") + _Y.replace("IY", "ix3"),
            None,
        ),
    ],
    ids=["chain", "swap", "table-onto-index-renamed-away", "chain-onto-a-dropped-name"],
)
async def test_renames_onto_names_other_renames_vacate(
    kit_url: str, before: str, after: str, renames: dict[str, str] | None
) -> None:
    # H17: renames ran in table order, so one took a name before the rename that vacates
    # it: 'relation "ix2" already exists'. A swap goes through a temporary name.
    await migrated(kit_url, before, after, renames=renames)


_MV = "table t {\n id serial @id\n name text\n}\nview mv @materialized {\n id integer\n name text\n"


@pytest.mark.parametrize(
    "source",
    [
        'table t {\n id serial @id\n code text @collate("C")\n'
        ' @@index(lower(code)) @name("t_lower_code")\n}',
        'table t {\n id serial @id\n code text @collate("dotted.c")\n'
        ' @@index(lower(code)) @name("t_lower_code")\n}',
        _MV + ' @@index(id) @where(id > 0) @name("mv_where")\n} as (SELECT id, name FROM t)',
        _MV + " @@index((name || 'x')) @name(\"mv_expr\")\n} as (SELECT id, name FROM t)",
        _MV + ' @@index(id DESC) @ops(int4_ops) @name("mv_ops")\n} as (SELECT id, name FROM t)',
        'table t {\n id serial @id\n code text @collate("C")\n}\n'
        'view mv @materialized {\n code text\n @@index(lower(code)) @name("mv_lower")\n}'
        " as (SELECT code FROM t)",
    ],
    ids=[
        "collated-expression",
        "collation-with-a-dot",
        "matview-where",
        "matview-expression",
        "matview-default-opclass",
        "matview-collated-expression",
    ],
)
async def test_indexes_the_database_reprints_show_no_drift(kit_url: str, source: str) -> None:
    # M1: the temporary table lost the column's collation, so an expression key printed
    # without the COLLATE the real index has. M2: materialized-view indexes were neither
    # normalized nor compared as table indexes are. Push and doctor saw drift forever.
    from mizzle.kit.dsl import to_snapshot

    # A dot is part of a collation's name (en_US.utf8), never a schema separator.
    await execute(kit_url, 'CREATE COLLATION IF NOT EXISTS "dotted.c" FROM "C"')
    desired = to_snapshot(source)
    await migrate(kit_url, empty_snapshot("postgresql"), desired)
    driver = await PostgresDriver.connect(kit_url, pool_size=1)
    try:
        async with driver.acquire() as conn:
            normalized = await dialect.normalize_snapshot(conn, desired)
    finally:
        await driver.close()
    current = await live(kit_url)
    changes = diff(current, normalized, compare_expressions=False, normalized=True)
    assert [s.describe() for s in changes] == []
