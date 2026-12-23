"""Names and settings of the server and the role: what a pulled schema says must not depend on
them, and names PostgreSQL gives by itself must not clash with the schema's."""

import shutil
from pathlib import Path

import pytest

from mizzle import Database
from mizzle.dialects.base import Connection
from mizzle.kit import migrate
from tests.integration.test_kit_cli import cli, kit_url
from tests.integration.test_kit_push_pull import assert_settled, home, pushed
from tests.integration.test_kit_settles import custom, declare_python, doctor, migrated
from tests.integration.test_kit_unmanaged import execute, fetch_one

__all__ = ["home", "kit_url"]  # fixtures

type Output = pytest.CaptureFixture[str]


async def configure(url: str, **settings: str) -> None:
    """Settings of the whole database, as an ALTER DATABASE or ALTER ROLE gives them."""
    name = url.rpartition("/")[2]
    await execute(
        url, "; ".join(f"ALTER DATABASE {name} SET {k} = {v}" for k, v in settings.items())
    )


async def emptied(url: str) -> None:
    await execute(
        url,
        "DO $$ DECLARE s name; BEGIN FOR s IN SELECT nspname FROM pg_namespace WHERE nspname "
        "!~ '^pg_|^information_schema$' LOOP EXECUTE format('DROP SCHEMA %I CASCADE', s); "
        "END LOOP; CREATE SCHEMA public; END $$",
    )


async def pulled(home: Path, capsys: Output) -> str:
    """The schema of the database as a module, which then is the project's schema."""
    assert await cli("pull", "--out", "pulled.py") == 0
    text = (home / "pulled.py").read_text()
    body = text.partition("from mizzle import")[2]
    assert body
    declare_python(home, text)
    capsys.readouterr()
    assert await cli("generate") == 0
    assert "No schema changes" in capsys.readouterr().out
    assert "drift:       none" in await doctor(capsys)
    await assert_settled(capsys)
    return text


# -- settings that change how expressions print --------------------------------------------------

_CONSTANTS = """CREATE TABLE t (id int PRIMARY KEY, d date DEFAULT '2020-02-01',
  ts timestamp DEFAULT '2020-02-01 10:00', tz timestamptz DEFAULT '2020-02-01 10:00+00',
  i interval DEFAULT INTERVAL '-1 day +2 hours', g float8 DEFAULT 0.30000000000000004,
  b bytea DEFAULT '\\x4100ff', CHECK (d >= DATE '2019-03-04'));
CREATE VIEW v AS SELECT id FROM t WHERE d > DATE '2020-05-06' AND i <> INTERVAL '-3 days 1 hour'"""

_PRINTED = """SELECT concat_ws(' ', (SELECT string_agg(pg_get_expr(adbin, adrelid), ' '
  ORDER BY adnum) FROM pg_attrdef WHERE adrelid = 't'::regclass),
  (SELECT pg_get_constraintdef(oid) FROM pg_constraint
  WHERE conname = 't_d_check'), pg_get_viewdef('v'::regclass))"""


async def test_pull_does_not_follow_the_sessions_formats(
    home: Path, kit_url: str, capsys: Output
) -> None:
    # Under DateStyle 'SQL, DMY' pull wrote '01/02/2020', another date on the next server.
    await execute(kit_url, _CONSTANTS)
    [want] = await fetch_one(kit_url, _PRINTED)
    await configure(
        kit_url,
        datestyle="'SQL, DMY'",
        intervalstyle="sql_standard",
        extra_float_digits="0",
        bytea_output="escape",
    )
    text = await pulled(home, capsys)
    assert "'2020-02-01'" in text and "0.30000000000000004" in text and "x4100ff" in text
    await emptied(kit_url)
    await execute(kit_url, f"ALTER DATABASE {kit_url.rpartition('/')[2]} RESET ALL")
    await migrated(capsys)
    assert (await fetch_one(kit_url, _PRINTED))[0] == want
    assert "drift:       none" in await doctor(capsys)


async def test_a_written_interval_means_what_the_session_reads(
    home: Path, kit_url: str, capsys: Output
) -> None:
    # '-1 2:00:00' is -1 day -2 hours under sql_standard and -1 day +2 hours under postgres.
    await configure(kit_url, intervalstyle="sql_standard", datestyle="'ISO, DMY'")
    declare_python(
        home,
        'class T(Table, name="t"):\n    id = integer().primary_key()\n'
        "    i = interval().default(sql(\"interval '-1 2:00:00'\"))\n"
        "    d = date().default(sql(\"date '01/02/2020'\"))\n",
    )
    await pushed(capsys)
    await assert_settled(capsys)
    # The same for the expression of a generated column that is set later.
    source = (
        'class T(Table, name="t"):\n    id = integer().primary_key()\n    i = interval()\n'
        "    g = interval().generated_always_as(sql(\"i + interval '-1 2:00:00'\"))\n"
    )
    declare_python(home, source.replace("-1 2", "-3 2"))
    await pushed(capsys, "--allow-data-loss")
    await execute(kit_url, "INSERT INTO t (id, i) VALUES (1, '0')")
    declare_python(home, source)
    await pushed(capsys, "--allow-data-loss")
    [hours] = await fetch_one(kit_url, "SELECT extract(epoch FROM g)::int / 3600 FROM t")
    assert hours == -26
    await assert_settled(capsys)


async def test_a_view_made_again_keeps_its_defaults_exactly(
    home: Path, kit_url: str, capsys: Output
) -> None:
    source = (
        'class T(Table, name="t"):\n    id = integer().primary_key()\n    f = double_precision()\n'
        '    g = double_precision().generated_always_as(sql("f + 1"))\n\n'
        '    @classmethod\n    def config(cls):\n        return [check("k", sql("K"))]\n\n\n'
        'class V(View, name="v"):\n    id = integer()\n    f = double_precision()\n\n'
        '    @classmethod\n    def query(cls, db):\n        return sql("SELECT id, f FROM t")\n'
    ).replace("K", "g <> '0.30000000000000004'::float8")
    declare_python(home, source)
    await pushed(capsys)
    await execute(kit_url, "ALTER VIEW v ALTER COLUMN f SET DEFAULT '0.30000000000000004'::float8")
    await configure(kit_url, extra_float_digits="0", datestyle="'German'")
    # Before PostgreSQL 17 the generated column, and its check, are made again too.
    changed = source.replace("f FROM t", "f FROM t WHERE id > 0").replace("f + 1", "f + 2")
    declare_python(home, changed)
    await pushed(capsys)
    await execute(kit_url, f"ALTER DATABASE {kit_url.rpartition('/')[2]} RESET ALL")
    [view, check] = await fetch_one(
        kit_url,
        "SELECT (SELECT pg_get_expr(adbin, adrelid) FROM pg_attrdef WHERE adrelid = "
        "'v'::regclass), (SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'k')",
    )
    assert "0.30000000000000004" in view and "0.30000000000000004" in check
    await assert_settled(capsys)


# -- the role's search_path ----------------------------------------------------------------------

_TWO_SCHEMAS = """CREATE SCHEMA app; CREATE TYPE app.mood AS ENUM ('a');
CREATE TYPE public.mood AS ENUM ('a', 'b'); CREATE TYPE app.size AS ENUM ('s');
CREATE FUNCTION app.f(int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1';
CREATE TABLE app.t (id int PRIMARY KEY, m app.mood DEFAULT 'a', n public.mood, z app.size);
CREATE TABLE public.t (id int PRIMARY KEY, m public.mood, k app.mood, z app.size[],
  s int DEFAULT app.f(1), CHECK (app.f(id) > 0));
CREATE INDEX ix ON public.t (app.f(id)) WHERE k = 'a'::app.mood;
ALTER TABLE public.t ENABLE ROW LEVEL SECURITY;
CREATE POLICY p ON public.t USING (app.f(id) > (SELECT count(*) FROM app.t));
CREATE VIEW public.v AS SELECT id FROM app.t; CREATE VIEW public.w AS SELECT id FROM public.t"""


@pytest.mark.parametrize("path", ["app, public", "app", "''", "public, app, pg_catalog"])
async def test_pull_keeps_the_schema_of_names_on_the_search_path(
    home: Path, kit_url: str, capsys: Output, path: str
) -> None:
    # With app on the path its names were pulled bare: another enum class, and a view that
    # read public.t when the history ran on an empty database.
    with (home / "mizzle.toml").open("a") as config:
        config.write('schema_filter = ["public", "app"]\n')
    await execute(kit_url, _TWO_SCHEMAS)
    await configure(kit_url, search_path=path)
    assert await cli("pull", "--out", "models.py") == 0
    text = (home / "models.py").read_text()
    assert "FROM app.t" in text and "FROM t" in text and "app.f(id)" in text
    assert "pg_enum(PublicMood, type_name='mood')" in text
    assert "pg_enum(Mood, type_name='mood', schema='app')" in text
    (home / "mizzle.toml").write_text(
        'schema = "models"\nout = "migrations"\nschema_filter = ["public", "app"]\n'
    )
    capsys.readouterr()
    assert await cli("generate") == 0
    assert "No schema changes" in capsys.readouterr().out
    for search_path in (path, '"$user", public'):  # the role's, then an ordinary one
        await configure(kit_url, search_path=search_path)
        await assert_settled(capsys)
        assert "drift:       none" in await doctor(capsys)
    await emptied(kit_url)
    await execute(
        kit_url,
        "CREATE SCHEMA app; "
        "CREATE FUNCTION app.f(int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1'",
    )
    await migrated(capsys)
    assert "drift:       none" in await doctor(capsys)
    assert (await fetch_one(kit_url, "SELECT pg_get_viewdef('v'::regclass) ~ 'app.t'"))[0]


async def test_a_schema_written_for_the_roles_path_settles(
    home: Path, kit_url: str, capsys: Output, monkeypatch: pytest.MonkeyPatch
) -> None:
    await execute(
        kit_url,
        "CREATE SCHEMA app; CREATE SCHEMA ext; CREATE EXTENSION citext SCHEMA ext; "
        "CREATE EXTENSION pg_trgm SCHEMA ext; CREATE TYPE app.size AS ENUM ('s'); "
        "CREATE FUNCTION app.f(int) RETURNS int IMMUTABLE LANGUAGE sql AS 'SELECT $1'",
    )
    await configure(kit_url, search_path='"$user", public, app, ext')
    declare_python(
        home,
        'class T(Table, name="t"):\n    id = integer().primary_key().default(sql("f(1)"))\n'
        '    z = custom("size").default(sql("\'s\'::size"))\n    c = custom("citext")\n'
        "    a = text()\n\n    @classmethod\n    def config(cls):\n        return [\n"
        '            check("k", sql("f(id) > 0")), index("i").on(sql("f(id)")),\n'
        '            index("g").using("gin", "gin_trgm_ops").on(cls.a),\n        ]\n',
    )
    await pushed(capsys)
    await assert_settled(capsys)
    # Without temporary tables only types are compared: they resolve through the path too.
    monkeypatch.setenv("DATABASE_URL", f"{kit_url}?default_transaction_read_only=on")
    assert await cli("push", "--dry-run") == 0
    assert "up to date" in capsys.readouterr().out
    # Names of an extension's own schema on the path stay as they were pulled before.
    assert await cli("pull", "--out", "pulled.py") == 0
    text = (home / "pulled.py").read_text()
    assert "custom('citext')" in text and "'gin_trgm_ops'" in text and "custom('app.size')" in text


# -- operator classes an older mizzle pulled without their schema --------------------------------


async def test_an_operator_class_gains_its_schema_without_a_rebuild(
    home: Path, capsys: Output
) -> None:
    source = (
        'class T(Table, name="t"):\n    a = text()\n    b = text()\n\n    @classmethod\n'
        "    def config(cls):\n        return [\n"
        '            index("i").using("gin", "OPS").on(cls.a),\n            index("j")'
        '.using("gist").on(sql("a GIST(siglen=\'32\'), lower(b) GIST DESC")),\n'
        '            index("k").on(sql("COLLATED"), sql("(a || s.f(b))")),\n        ]\n'
    )

    def named(ops: str, gist: str, collated: str = 'a COLLATE "s"."c"') -> str:
        text = source.replace("OPS", ops).replace("GIST", gist)
        return text.replace("COLLATED", collated.replace('"', '\\"'))

    declare_python(home, named("gin_trgm_ops", "gist_trgm_ops"))
    assert await cli("generate") == 0
    declare_python(home, named("ext.gin_trgm_ops", "ext.gist_trgm_ops"))
    capsys.readouterr()
    assert await cli("generate", "--sql") == 0
    assert "No schema changes" in capsys.readouterr().out
    for other in (
        named("ext.gin_other_ops", "ext.gist_trgm_ops"),
        named("ext.gin_trgm_ops", "ext.gist_other_ops"),
        named("ext.gin_trgm_ops", "ext.gist_trgm_ops", 'a COLLATE "c"'),
        named("ext.gin_trgm_ops", "ext.gist_trgm_ops").replace("s.f(b)", "f(b)"),
        named("ext.gin_trgm_ops", "ext.gist_trgm_ops").replace("32", "16"),
    ):
        declare_python(home, other)
        assert await cli("generate", "--sql") == 0
        assert "CREATE INDEX" in capsys.readouterr().out


# -- unique constraints on the same columns ------------------------------------------------------

_UNIQUES = """SELECT array_agg(conname::text ORDER BY conname) FROM pg_constraint
  WHERE contype = 'u' AND conrelid = 't'::regclass"""


async def test_a_unique_on_the_primary_key_is_no_difference(
    home: Path, kit_url: str, capsys: Output
) -> None:
    # generate dropped the pulled one, and CREATE TABLE on an empty database never made it.
    await execute(
        kit_url,
        "CREATE TABLE t (id int PRIMARY KEY, a int); ALTER TABLE t ADD UNIQUE (id), "
        "ADD UNIQUE (a), ADD CONSTRAINT z UNIQUE (a), ADD CONSTRAINT dq UNIQUE (id) DEFERRABLE",
    )
    every = ["dq", "t_a_key", "t_id_key", "z"]
    text = await pulled(home, capsys)
    await emptied(kit_url)
    await migrated(capsys)
    assert (await fetch_one(kit_url, _UNIQUES))[0] == every
    assert "drift:       none" in await doctor(capsys)
    # The key goes, its unique stays: it is there already.
    declare_python(home, text.replace(".primary_key().unique()", ".not_null().unique()"))
    await pushed(capsys, "--allow-data-loss")
    assert "t_id_key" in (await fetch_one(kit_url, _UNIQUES))[0]
    await assert_settled(capsys)


@pytest.mark.parametrize("command", ["generate", "push"])
@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        (["id a|unique(cls.a, name='uq')"], ["uq"]),  # its name on another column
        (["id a b|", "a id b|"], None),  # removed, then the key moves
        (["id a b|unique(cls.id, name='uq')", "a id b|unique(cls.id, name='uq')"], ["uq"]),
        (["id a|unique(cls.id, name='renamed')"], ["renamed"]),
    ],
)
async def test_a_unique_on_the_primary_key_is_not_forgotten(
    home: Path,
    kit_url: str,
    capsys: Output,
    command: str,
    steps: list[str],
    expected: list[str] | None,
) -> None:
    await execute(
        kit_url,
        "CREATE TABLE t (id int PRIMARY KEY, a int NOT NULL); "
        "ALTER TABLE t ADD CONSTRAINT uq UNIQUE (id)",
    )
    await pulled(home, capsys)
    await migrated(capsys)
    for step in steps:
        names, _, config = step.partition("|")
        first, second, *more = names.split()
        columns = [f"{first} = integer().primary_key()", f"{second} = integer().not_null()"]
        declare_python(
            home, table("t", *columns, *(f"{n} = integer()" for n in more), config=config)
        )
        if command == "generate":
            assert await cli("generate", "--allow-data-loss") == 0
            await migrated(capsys)
        else:
            await pushed(capsys, "--allow-data-loss")
    assert (await fetch_one(kit_url, _UNIQUES))[0] == expected
    await assert_settled(capsys)


async def test_a_unique_that_an_older_version_left_out_can_go(
    home: Path, kit_url: str, capsys: Output
) -> None:
    for config in (
        "unique(cls.a, name='x'), unique(cls.id, name='y')",
        "",
        "unique(cls.b, name='y')",
    ):
        a = "a = integer().unique()"
        declare_python(home, table("t", ID, a, "b = integer()", config=config))
        assert await cli("generate") == 0
        await migrated(capsys)
        if "'x'" in config:  # as CREATE TABLE of an older version
            await execute(kit_url, "ALTER TABLE t DROP CONSTRAINT x, DROP CONSTRAINT y")
    assert (await fetch_one(kit_url, _UNIQUES))[0] == ["t_a_key", "y"]
    await assert_settled(capsys)


async def test_an_older_history_with_a_repeated_unique(
    home: Path, kit_url: str, capsys: Output
) -> None:
    source = (
        'class T(Table, name="t"):\n    id = integer().primary_key().unique()\n    a = text()\n'
    )
    declare_python(home, source)
    assert await cli("generate") == 0
    await migrated(capsys)
    await execute(kit_url, "ALTER TABLE t DROP CONSTRAINT t_id_key")  # as an older version
    assert "drift:       none" in await doctor(capsys)
    await assert_settled(capsys)


async def test_the_second_of_two_uniques_is_made_and_dropped(
    home: Path, kit_url: str, capsys: Output
) -> None:
    source = (
        'class T(Table, name="t"):\n    id = integer().primary_key()\n    a = integer().unique()\n'
        "    b = integer()\n\n    @classmethod\n    def config(cls):\n        return [MORE]\n"
    )
    more = 'unique(cls.a, name="x"), unique(cls.a, cls.b, name="y"), unique(cls.b, cls.a, name="w")'
    declare_python(home, source.replace("MORE", more))
    assert await cli("generate") == 0
    await migrated(capsys)
    assert (await fetch_one(kit_url, _UNIQUES))[0] == ["t_a_key", "w", "x", "y"]
    await assert_settled(capsys)
    declare_python(home, source.replace("MORE", ""))
    assert await cli("generate") == 0
    await migrated(capsys)
    assert (await fetch_one(kit_url, _UNIQUES))[0] == ["t_a_key"]
    await assert_settled(capsys)


# -- names PostgreSQL gives by itself ------------------------------------------------------------


def table(name: str, *columns: str, config: str = "", schema: str | None = None) -> str:
    where = f", schema={schema!r}" if schema else ""
    body = "".join(f"    {c}\n" for c in columns)
    extra = (
        f"\n    @classmethod\n    def config(cls):\n        return [{config}]\n" if config else ""
    )
    return f"class {name.title().replace('_', '')}(Table, name={name!r}{where}):\n{body}{extra}\n\n"


ID = "id = integer().primary_key()"
SERIAL = "id = serial().primary_key()"
A = "a = integer()"


@pytest.mark.parametrize(
    "steps",
    [
        [table("u", SERIAL) + table("u_id_seq", "id = serial()") + table("u_id_seq_id_seq", ID)],
        [table("u", SERIAL) + table("w", ID, A, config='unique(cls.a, name="u_id_seq")')],
        [table("u", SERIAL) + table("u_id_seq", ID, schema="other")],
        [
            table("u", A, config='index("u_id_seq").on(cls.a)'),
            table("u", A, "id = serial()", config='index("u_id_seq").on(cls.a)'),
        ],
        [table("u_id_seq", ID), table("u_id_seq", ID) + table("u", SERIAL)],
        [table("u", SERIAL), table("u", SERIAL) + table("u_id_seq", SERIAL)],
        [table("u", SERIAL), table("u", SERIAL) + table("u_id_seq", ID) + table("u_id_seq1", ID)],
        [
            table("u", SERIAL, A, schema="s 1"),
            table("u", SERIAL, A, schema="s 1", config='index("u_id_seq").on(cls.a)'),
        ],
        [table("u", SERIAL, A, config='check("u_id_seq", gt(cls.a, 1))')],
    ],
    ids=[
        *("tables", "key", "schema", "index-first", "table-first"),
        *("later", "twice", "later-index", "check"),
    ],
)
async def test_a_sequence_takes_another_name(home: Path, capsys: Output, steps: list[str]) -> None:
    for source in steps:
        declare_python(home, source)
        assert await cli("generate", "--no-renames") == 0, capsys.readouterr()
        await migrated(capsys)
        await assert_settled(capsys)


@pytest.mark.parametrize(
    "source",
    [
        table("u", SERIAL, A, config='index("u_id_seq").on(cls.a)'),
        table("u", SERIAL, A, config='unique(cls.a, name="u_id_seq")'),
        table("u", "id = integer().generated_always_as_identity()")
        + table("w", A, config='index("u_id_seq").on(cls.a)'),
        table("u", SERIAL) + 'e = pg_enum(enum.Enum("E", {"A": "a"}), type_name="u_id_seq")\n',
        table("u", ID, A, config='check("x", gt(cls.a, 1)), unique(cls.a, name="x")'),
        table("u", ID, A, config='check("u_pkey", gt(cls.a, 1))'),
        table(
            "u",
            ID,
            A,
            config='check("x", gt(cls.a, 1)), foreign_key([cls.a], lambda: [U.id], name="x")',
        ),
    ],
)
async def test_two_things_that_need_one_name(home: Path, capsys: Output, source: str) -> None:
    # Each failed at migrate: "relation ... already exists", "constraint ... already exists".
    declare_python(home, "import enum\n\n\n" + source)
    assert await cli("generate") == 1
    assert "rename one" in capsys.readouterr().err
    assert await cli("push", "--force") == 1
    assert "rename one" in capsys.readouterr().err


_SET = "a = integer().not_null()"
_CHECK = 'check("t_a_not_null", is_not_null(cls.a))'
_FULL = "b = integer().not_null().default(1)"


@pytest.mark.parametrize(
    "steps",
    [
        [table("t", ID, _SET, config='unique(cls.a, name="t_a_not_null")')],
        [table("t", ID, _SET, config='foreign_key([cls.a], lambda: [T.id], name="t_a_not_null")')],
        [table("t", ID, _SET, config=_CHECK.replace("))", "), not_valid=True)"))],
        [table("t", ID, config='check("t_id_not_null", gt(cls.id, 0))')],
        [table("t", ID, A), table("t", ID, _SET, config=_CHECK)],
        [table("t", ID, _SET), table("t", ID, _SET, config=_CHECK), table("t", ID, _SET)],
        [table("t", ID), table("t", ID, _FULL, config='check("t_b_not_null", gt(cls.b, 0))')],
        [
            table("t", ID),
            table(
                "t",
                ID,
                "b = integer().generated_always_as_identity()",
                config='check("t_b_not_null", gt(cls.b, 0)), check("t_b_not_null1", gt(cls.b, 0))',
            ),
        ],
        [table("t", ID, A), table("t", ID, A, config=_CHECK), table("t", ID, _SET, config=_CHECK)],
        [table("t", ID), table("t", ID, config='check("t_id_not_null", gt(cls.id, 0))')],
        [table("t", _FULL), table("t", _FULL, config='primary_key(cls.b, name="t_b_not_null")')],
    ],
)
async def test_a_constraint_with_the_name_of_a_not_null(
    home: Path, kit_url: str, capsys: Output, steps: list[str]
) -> None:
    # PostgreSQL 18 names a column's NOT NULL t_a_not_null.
    for source in steps:
        declare_python(home, source)
        assert await cli("generate", "--allow-data-loss") == 0, capsys.readouterr()
        await migrated(capsys)
        await assert_settled(capsys)
    shutil.rmtree(home / "migrations")
    await emptied(kit_url)
    await pushed(capsys)
    await assert_settled(capsys)


async def test_a_temp_table_with_deferred_checks_and_an_on_connect_hook(
    home: Path, kit_url: str
) -> None:
    async def hook(conn: Connection) -> None:
        await conn.execute("SET lock_timeout = '5s'", [])

    declare_python(home, table("t", ID))
    assert await cli("generate") == 0
    await custom(
        home,
        "CREATE TEMP TABLE x (id int PRIMARY KEY, r int REFERENCES x DEFERRABLE INITIALLY "
        "DEFERRED);\nINSERT INTO x VALUES (1, 2), (2, 1);\nINSERT INTO t SELECT id FROM x;",
    )
    async with await Database.connect(kit_url, on_connect=hook) as db:
        assert len(await migrate(db, home / "migrations")) == 2


_DEFERRABLE = "primary_key(cls.id, deferrable=True)"
_REFERS = table("c", "x = integer()", config="foreign_key([cls.x], lambda: [T.id])")


@pytest.mark.parametrize("command", ["generate", "push"])
@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        # A foreign key cannot use the deferrable key: it needs the unique.
        (
            table("t", "id = integer().not_null()", config=_DEFERRABLE),
            table("t", "id = integer().not_null()", config=f"{_DEFERRABLE}, unique(cls.id)")
            + _REFERS,
            ["t_id_key"],
        ),
        (  # the column becomes the key, and its unique gets another name
            table("t", "id = integer().not_null()", config="unique(cls.id, name='u1')"),
            table("t", ID, config="unique(cls.id, name='u2')"),
            ["u2"],
        ),
        (  # the key column is made again
            table("t", ID, "a = integer()", config="unique(cls.id, name='u')"),
            table(
                "t",
                "id = integer().generated_always_as(sql('a + 1')).primary_key()",
                "a = integer()",
                config="unique(cls.id, name='u')",
            ),
            ["u"],
        ),
    ],
)
async def test_a_unique_that_the_key_needs_is_made(
    home: Path,
    kit_url: str,
    capsys: Output,
    command: str,
    before: str,
    after: str,
    expected: list[str],
) -> None:
    for source in (before, after):
        declare_python(home, source)
        if command == "generate":
            assert await cli("generate", "--allow-data-loss") == 0
            await migrated(capsys)
        else:
            await pushed(capsys, "--allow-data-loss")
    assert (await fetch_one(kit_url, _UNIQUES))[0] == expected
    await assert_settled(capsys)


async def test_pull_update_records_a_unique_on_the_primary_key(
    home: Path, kit_url: str, capsys: Output
) -> None:
    # It said "Up to date", and doctor then reported drift for good.
    await execute(kit_url, "CREATE TABLE t (id int PRIMARY KEY)")
    assert await cli("pull") == 0
    await migrated(capsys)
    await execute(kit_url, "ALTER TABLE t ADD CONSTRAINT u UNIQUE (id)")
    assert await cli("pull", "--update") == 0
    assert "Recorded" in capsys.readouterr().out
    await migrated(capsys)
    assert "drift:       none" in await doctor(capsys)


@pytest.mark.parametrize(
    ("column", "config", "expected"),
    [
        ("a = integer().unique()", "unique(cls.a, name='x2')", ["t_a_key", "x2"]),
        ("a = integer()", "unique(cls.a, name='x')", ["x"]),
    ],
)
async def test_the_second_unique_of_a_column_that_an_older_version_left_out(
    home: Path, kit_url: str, capsys: Output, column: str, config: str, expected: list[str]
) -> None:
    declare_python(home, table("t", ID, "a = integer().unique()", config="unique(cls.a, name='x')"))
    assert await cli("generate") == 0
    await migrated(capsys)
    await execute(kit_url, "ALTER TABLE t DROP CONSTRAINT x")  # as an older version made it
    declare_python(home, table("t", ID, column, config=config))
    assert await cli("generate") == 0
    await migrated(capsys)
    assert (await fetch_one(kit_url, _UNIQUES))[0] == expected
    assert "drift:       none" in await doctor(capsys)


async def test_a_baseline_whose_table_a_later_record_drops(
    home: Path, kit_url: str, capsys: Output
) -> None:
    # migrate said "the database has only part of it".
    await execute(kit_url, "CREATE TABLE a (id int PRIMARY KEY); CREATE TABLE b (id int)")
    assert await cli("pull") == 0
    await execute(kit_url, "DROP TABLE a; ALTER TABLE b ADD c int")
    assert await cli("pull", "--update") == 0
    await migrated(capsys)
    assert "drift:       none" in await doctor(capsys)
    await emptied(kit_url)
    await migrated(capsys)
    assert "drift:       none" in await doctor(capsys)
