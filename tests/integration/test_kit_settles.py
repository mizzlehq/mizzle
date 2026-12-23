"""What a schema declares and what PostgreSQL makes of it compare equal, so push, pull and
doctor settle after one run, and a real change still shows."""

import asyncio
import uuid
from pathlib import Path

import asyncpg
import pytest

from tests.integration.test_kit_cli import cli, kit_url
from tests.integration.test_kit_push_pull import assert_settled, declare, home, pushed
from tests.integration.test_kit_unmanaged import execute, fetch_one

__all__ = ["home", "kit_url"]  # fixtures

type Output = pytest.CaptureFixture[str]

BREAKPOINT = "\n-- mizzle:breakpoint\n"


def declare_python(home: Path, source: str) -> None:
    module = f"declared_{uuid.uuid4().hex[:8]}"
    (home / f"{module}.py").write_text(
        "from mizzle import *\nfrom mizzle.pg import *\n\n\n" + source
    )
    (home / "mizzle.toml").write_text(f'schema = "{module}"\nout = "migrations"\n')


async def doctor(capsys: Output) -> str:
    capsys.readouterr()
    await cli("doctor")
    done = capsys.readouterr()
    return done.out + done.err


async def migrated(capsys: Output, *args: str) -> str:
    capsys.readouterr()
    code = await cli("migrate", *args)
    done = capsys.readouterr()
    assert code == 0, done
    return done.out + done.err


async def custom(home: Path, sql: str | bytes, *args: str) -> Path:
    assert await cli("generate", "--custom", "--name", "c", *args) == 0
    [*_, folder] = sorted((home / "migrations").glob("0*"))
    path = folder / "migration.sql"
    path.write_bytes(sql.encode() if isinstance(sql, str) else sql)
    return path


# -- index keys (KIT-1, KIT-4) -----------------------------------------------------------------

_INDEXED = """class T(Table, name="t"):
    id = integer().primary_key()
    a = text()
    b = integer()

    @classmethod
    def config(cls):
        return [index("i").on({})]
"""


@pytest.mark.parametrize(
    ("keys", "definition", "changed"),
    [
        ("asc(cls.a)", "(a)", "desc(cls.a)"),
        ('sql("{}", cls.a)', "(a)", 'sql("{}", cls.b)'),
        ("asc(cls.a), cls.b", "(a, b)", "cls.b, asc(cls.a)"),
        ('sql("a ASC NULLS LAST")', "(a)", 'sql("a ASC NULLS FIRST")'),
        ('sql("(a)")', "(a)", 'sql("(b)")'),
        ('sql("a text_ops")', "(a)", 'sql("a text_pattern_ops")'),
        ("sql('a COLLATE \"default\"')", "(a)", "sql('a COLLATE \"C\"')"),
        ('sql("lower(t.a)")', "(lower(a))", 'sql("upper(t.a)")'),
        ('sql("lower(public.t.a)")', "(lower(a))", 'sql("upper(public.t.a)")'),
        ("sql('(\\'public.t.a\\' || \"public\" . T.a)')", "((('public.t.a'::text || a)))", "cls.b"),
        ('cls.a).where(sql("public.t.b > 0")', "(a) WHERE (b > 0)", 'cls.a).where(sql("t.b > 1")'),
        ('cls.a).where(sql("t.b > 0")', "(a) WHERE (b > 0)", 'cls.a).where(sql("t.b > 1")'),
    ],
)
async def test_index_keys_settle(
    home: Path, kit_url: str, capsys: Output, keys: str, definition: str, changed: str
) -> None:
    # Keys written as expressions that are plain columns were stored as columns, so push
    # dropped and built the index again on every run; so did a key naming its table.
    declare_python(home, _INDEXED.format(keys))
    await pushed(capsys)
    await assert_settled(capsys)
    [built] = await fetch_one(kit_url, "SELECT pg_get_indexdef('i'::regclass)")
    assert built.endswith(f"USING btree {definition}")
    assert await cli("generate") == 0
    assert "drift:       none" in await doctor(capsys)
    declare_python(home, _INDEXED.format(changed))
    assert 'DROP INDEX "i"' in await pushed(capsys)
    await assert_settled(capsys)


async def test_a_generated_column_that_names_its_table_settles(home: Path, capsys: Output) -> None:
    source = "table `T 1` {\n id integer @id\n n integer\n g integer? @generated(EXPR)\n}"
    declare(home, source.replace("EXPR", '"T 1".n * 2'))
    await pushed(capsys)
    await assert_settled(capsys)
    declare(home, source.replace("EXPR", '"T 1".n * 3'))
    assert "* 3" in await pushed(capsys)
    await assert_settled(capsys)


@pytest.mark.parametrize("schema", ["", "public."])
async def test_a_table_named_like_a_type_settles(home: Path, capsys: Output, schema: str) -> None:
    # A temporary table of that name hides the type, so the cast failed there.
    t = f"{schema}date"
    declare(
        home,
        f"""table date {{
  id integer @id
  a text?
  g integer? @generated(extract(year from ({t}.id + '2020-01-01'::date))::integer)
  @@check({t}.id + '2020-01-01'::date > '2000-01-01'::date) @name("k")
  @@index(({t}.id + '2020-01-01'::date)) @name("i")
  @@index(id) @where({t}.id + '2020-01-01'::date > '2000-01-01'::date) @name("w")
}}""",
    )
    await pushed(capsys)
    await assert_settled(capsys)


# -- varchar IN (...) (KIT-2) ------------------------------------------------------------------

_IN = """table t {
  id integer @id
  c varchar(10)
  d varchar(10)?
  g boolean? @generated(c in ('a', 'b,]'))
  @@check(c in ('a', 'b,]')) @name("k")
  @@check(coalesce(d not in ('a', 'b,]'), true)) @name("n")
  @@index(id) @where(c in ('a', 'b,]')) @name("w")
  @@index((case when c in ('a', 'b,]') then 1 else 2 end)) @name("e")
  @@rls
  @@policy(p) @using(c in ('a', 'b,]')) @with_check(c in ('a', 'b,]'))
}
view v {
  id integer
} as (select id from t where c in ('a', 'b,]'))
view mv @materialized {
  id integer
  c varchar(10)
  @@index(id) @where(c in ('a', 'b,]')) @name("mw")
} as (select id, c from t where c in ('a', 'b,]'))
"""


async def restored(url: str) -> None:
    """What a dump and restore does: every expression is made again from its printed text."""
    await execute(
        url,
        """DO $$ DECLARE r record; v text; m text; p record; e text; BEGIN
        v := pg_get_viewdef('v'::regclass); m := pg_get_viewdef('mv'::regclass);
        DROP VIEW v; DROP MATERIALIZED VIEW mv;
        FOR r IN SELECT conname, pg_get_constraintdef(oid) AS d FROM pg_constraint
                 WHERE contype = 'c' AND conrelid = 't'::regclass LOOP
          EXECUTE format('ALTER TABLE t DROP CONSTRAINT %I', r.conname);
          EXECUTE format('ALTER TABLE t ADD CONSTRAINT %I %s', r.conname, r.d);
        END LOOP;
        FOR r IN SELECT indexrelid::regclass AS i, pg_get_indexdef(indexrelid) AS d FROM pg_index
                 WHERE indrelid = 't'::regclass AND NOT indisprimary LOOP
          EXECUTE format('DROP INDEX %s', r.i);
          EXECUTE r.d;
        END LOOP;
        SELECT * INTO p FROM pg_policies WHERE policyname = 'p';
        DROP POLICY p ON t;
        EXECUTE format('CREATE POLICY p ON t USING (%s) WITH CHECK (%s)', p.qual, p.with_check);
        SELECT pg_get_expr(adbin, adrelid) INTO e FROM pg_attrdef WHERE adrelid = 't'::regclass;
        ALTER TABLE t DROP COLUMN g;
        EXECUTE format('ALTER TABLE t ADD COLUMN g boolean GENERATED ALWAYS AS (%s) STORED', e);
        EXECUTE 'CREATE VIEW v AS ' || v;
        EXECUTE 'CREATE MATERIALIZED VIEW mv AS ' || m;
        CREATE INDEX mw ON mv (id) WHERE c IN ('a', 'b,]');
        END $$""",
    )


@pytest.mark.parametrize("temp", [True, False], ids=["temp", "no-temp"])
async def test_varchar_in_a_list_settles(
    home: Path,
    kit_url: str,
    pg_url: str,
    capsys: Output,
    monkeypatch: pytest.MonkeyPatch,
    temp: bool,
) -> None:
    # c IN ('a', 'b') on a varchar prints in one form, and that text, run again (by a restore
    # or a pulled schema), in another one: doctor saw drift, push made it all again.
    declare(home, _IN)
    assert await cli("generate") == 0
    await migrated(capsys)
    role = f"mizzle_in_{uuid.uuid4().hex[:6]}"
    if not temp:
        base, _, database = kit_url.rpartition("/")
        await execute(
            kit_url,
            f"CREATE ROLE {role} LOGIN SUPERUSER PASSWORD 'pw'; "
            f"ALTER ROLE {role} SET default_transaction_read_only = on",
        )
        monkeypatch.setenv(
            "DATABASE_URL", f"postgresql://{role}:pw@{base.rpartition('@')[2]}/{database}"
        )
    try:
        if temp:  # without it, declared text is not compared: only the pulled one below is
            assert "drift:       none" in await doctor(capsys)
        await restored(kit_url)
        assert "drift:       none" in await doctor(capsys)
        await assert_settled(capsys)
    finally:
        if not temp:
            monkeypatch.setenv("DATABASE_URL", kit_url)
            await execute(pg_url, f"DROP ROLE {role}")
    declare(home, _IN.replace("d not in ('a', 'b,]')", "d not in ('a', 'b')"))
    done = await pushed(capsys)
    assert 'DROP CONSTRAINT "n"' in done and 'DROP CONSTRAINT "k"' not in done
    await assert_settled(capsys)


async def test_a_pulled_varchar_list_settles_and_is_a_baseline(
    home: Path, kit_url: str, capsys: Output
) -> None:
    # pull --update recorded a migration on every run, and migrate refused the squashed
    # baseline of a pulled history on the very database it came from.
    await execute(
        kit_url,
        "CREATE TABLE t (id int PRIMARY KEY, c varchar(10) CHECK (c IN ('a', 'b')));"
        "CREATE VIEW v AS SELECT id FROM t WHERE c NOT IN ('a', 'b')",
    )
    assert await cli("pull", "--update") == 0
    for _ in range(2):
        capsys.readouterr()
        assert await cli("pull", "--update") == 0
        assert "Up to date" in capsys.readouterr().out
    await migrated(capsys)
    await assert_settled(capsys)
    assert "drift:       none" in await doctor(capsys)

    # The pulled schema, now declared as an app does, squashed onto the same database.
    await execute(kit_url, "ALTER TABLE t ADD z integer")
    assert await cli("pull", "--update") == 0
    await migrated(capsys)
    assert await cli("squash") == 0
    await execute(kit_url, "DROP TABLE __mizzle_migrations")
    await migrated(capsys)
    assert "drift:       none" in await doctor(capsys)


async def pulled_and_rebuilt(home: Path, kit_url: str, capsys: Output, ddl: str) -> str:
    """The baseline pull writes for ``ddl``, once it settled and built an empty database."""
    declare(home, "")
    await execute(kit_url, ddl)
    capsys.readouterr()
    assert await cli("pull", "--update") == 0
    for _ in range(2):
        capsys.readouterr()
        assert await cli("pull", "--update") == 0
        assert "Up to date" in capsys.readouterr().out
    await migrated(capsys)
    await assert_settled(capsys)
    await execute(kit_url, "DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    await migrated(capsys)
    await assert_settled(capsys)
    assert "drift:       none" in await doctor(capsys)
    return (home / "migrations" / "0001_pull" / "migration.sql").read_text()


async def test_a_list_of_arrays_keeps_its_meaning(home: Path, kit_url: str, capsys: Output) -> None:
    # The cast of an array of arrays was written as one of texts: the view returned other
    # rows, and the index and the generated column could not be made.
    hit = "'a'::text = ANY (ARRAY[tags, other])"
    await pulled_and_rebuilt(
        home,
        kit_url,
        capsys,
        "CREATE TABLE t (id int PRIMARY KEY, tags varchar(9)[], other varchar(9)[],"
        f" g boolean GENERATED ALWAYS AS ({hit}) STORED, CONSTRAINT k CHECK ({hit}));"
        f"CREATE INDEX i ON t (id) WHERE {hit}; CREATE INDEX e ON t (({hit}));"
        f"CREATE VIEW v AS SELECT id FROM t WHERE {hit};"
        f"CREATE POLICY p ON t USING ({hit});",
    )
    await execute(kit_url, "INSERT INTO t VALUES (1, '{a}', '{b}')")
    assert await fetch_one(kit_url, "SELECT v.id, g FROM v JOIN t ON true") == (1, True)


async def test_a_list_of_columns_settles(home: Path, kit_url: str, capsys: Output) -> None:
    # Nothing in the text says these are no arrays: PostgreSQL has to.
    sql = await pulled_and_rebuilt(
        home,
        kit_url,
        capsys,
        "CREATE TABLE t (id int PRIMARY KEY, a varchar(9), b varchar(9), c varchar(9),"
        " CONSTRAINT k CHECK (a = ANY (ARRAY[b, c])),"
        " CONSTRAINT m CHECK (a = ANY (ARRAY[b, 'x'])));"
        "CREATE VIEW v AS SELECT x.id FROM t x WHERE x.a <> ALL (ARRAY[x.b, x.c]);"
        "CREATE MATERIALIZED VIEW mv AS SELECT id, a, b FROM t WHERE a IN ('p', 'q');"
        "CREATE INDEX mi ON mv (id) WHERE a = ANY (ARRAY[b, a])",
    )
    assert "ARRAY[(b)::text, (c)::text]" in sql


# -- bpchar (KIT-6) ----------------------------------------------------------------------------


async def test_bpchar_without_a_length_keeps_its_text(
    home: Path, kit_url: str, capsys: Output
) -> None:
    # It read as character(1): push planned a conversion that cut the text, and
    # custom("bpchar") made a character(1) column.
    await execute(
        kit_url,
        "CREATE TABLE t (id int PRIMARY KEY, a bpchar DEFAULT 'xy', b bpchar[], c char, "
        "d bpchar(5), e char[]); INSERT INTO t VALUES (1, 'hello', '{hello}', 'h', 'hello')",
    )
    source = """class T(Table, name="t"):
    id = integer().primary_key()
    a = custom("bpchar").default(sql("'xy'"))
    b = custom("bpchar[]")
    c = char()
    d = custom("bpchar(5)")
    e = array(char())
"""
    declare_python(home, source)
    await assert_settled(capsys)
    assert await cli("pull", "--out", "pulled.py") == 0
    assert "custom('bpchar')" in (home / "pulled.py").read_text()
    assert await cli("generate") == 0
    [made] = (home / "migrations").glob("0001_*/migration.sql")
    text = made.read_text()
    assert '"a" bpchar' in text and '"b" bpchar[]' in text and '"c" character' in text
    await execute(kit_url, "DROP TABLE t")
    await migrated(capsys)
    await execute(kit_url, "INSERT INTO t VALUES (1, 'hello', '{hello}', 'h', 'hello')")
    assert "drift:       none" in await doctor(capsys)
    declare_python(home, source.replace('a = custom("bpchar")', "a = char()"))
    assert '"a" SET DATA TYPE character' in await pushed(capsys)


# -- view order (KIT-3) ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "read",
    ["from per_order", "from (select * from public.per_order) x", "from t join per_order on true"],
)
async def test_views_named_like_columns_are_made_in_order(
    home: Path, capsys: Output, read: str
) -> None:
    # per_order has a column named as the view that reads it: a cycle by name, and the
    # views were made in the order declared.
    declare(
        home,
        "table t {\n id integer @id\n amount integer\n}\n"
        f"view totals {{\n n bigint\n}} as (select sum(totals) as n {read})\n"
        "view per_order {\n id integer\n totals integer\n}"
        " as (select id, amount as totals from t)\n",
    )
    assert await cli("generate") == 0
    await migrated(capsys)
    assert "drift:       none" in await doctor(capsys)


# -- empty chunks and byte order marks (KIT-5, KIT-8) ------------------------------------------


async def test_a_with_name_does_not_hide_the_view_it_reads(home: Path, capsys: Output) -> None:
    declare(
        home,
        "table t {\n id integer @id\n}\n"
        "view b {\n id integer\n} as (with z as (select id from z) select id from z)\n"
        "view z {\n id integer\n b integer\n} as (select id, id as b from t)",
    )
    assert await cli("generate") == 0
    await migrated(capsys)
    await assert_settled(capsys)


@pytest.mark.parametrize(
    "sql",
    [
        "/* only a comment */",
        ";",
        "/* CREATE TABLE x (a int);\n-- mizzle:breakpoint\nCREATE TABLE y (a int); */",
        f"SELECT 1;{BREAKPOINT}/* done */",
        f"SELECT 1;{BREAKPOINT};{BREAKPOINT}SELECT 2;",
        "-- mizzle:no-transaction\n/* nothing */ ;",
    ],
)
async def test_a_chunk_with_nothing_to_run_is_skipped(
    home: Path, kit_url: str, capsys: Output, sql: str
) -> None:
    # The driver crashed on it: AttributeError: 'NoneType' object has no attribute 'decode'.
    await custom(home, sql)
    assert "Applied 1 migration(s)." in await migrated(capsys)
    assert "Database is up to date." in await migrated(capsys)
    (home / "seeds").mkdir()
    (home / "seeds" / "1.sql").write_text(sql)
    assert await cli("seed") == 0


async def test_an_unterminated_comment_is_still_an_error(home: Path, capsys: Output) -> None:
    await custom(home, "/* CREATE TABLE x (a int);")
    assert await cli("migrate") == 1
    assert "unterminated" in capsys.readouterr().err


async def test_a_byte_order_mark_is_not_sql(home: Path, kit_url: str, capsys: Output) -> None:
    bom = b"\xef\xbb\xbf"
    declare(home, "table t {\n id serial @id\n a text\n}")
    assert await cli("generate") == 0
    await migrated(capsys)
    # Line 1: the directive counts, or CONCURRENTLY fails in a transaction.
    sql = b"-- mizzle:no-transaction\r\nCREATE INDEX CONCURRENTLY i ON t (a);"
    path = await custom(home, bom + sql)
    await migrated(capsys)
    path.write_bytes(sql)  # an editor took it off: the same migration
    assert "Database is up to date." in await migrated(capsys)
    path.write_bytes(sql + b" ")
    assert await cli("migrate") == 1
    path.write_bytes(sql)
    (home / "seeds").mkdir()
    (home / "seeds" / "1.sql").write_bytes(bom + "INSERT INTO t (a) VALUES ('é');".encode())
    assert await cli("seed") == 0
    assert (await fetch_one(kit_url, "SELECT a FROM t"))[0] == "é"


# -- what pull cannot model (KIT-7) ------------------------------------------------------------


async def test_pull_warns_about_what_it_leaves_out(
    home: Path, kit_url: str, capsys: Output, caplog: pytest.LogCaptureFixture
) -> None:
    await execute(
        kit_url,
        """CREATE TABLE inc (id int, a int, b int, CONSTRAINT inc_pk PRIMARY KEY (id) INCLUDE (a),
             CONSTRAINT inc_uq UNIQUE (b) INCLUDE (a));
        CREATE TABLE ser (id serial PRIMARY KEY, s serial, big serial);
        ALTER TABLE ser ALTER s DROP NOT NULL;
        ALTER SEQUENCE ser_big_seq INCREMENT 5;
        CREATE VIEW v AS SELECT id FROM ser;
        COMMENT ON VIEW v IS 'x'; COMMENT ON COLUMN v.id IS 'y';
        CREATE MATERIALIZED VIEW mv WITH (fillfactor = 80) AS SELECT id FROM ser""",
    )
    assert await cli("pull", "--out", "pulled.py") == 0
    err = capsys.readouterr().err + caplog.text
    for warning in (
        "primary key inc_pk uses INCLUDE",
        "unique constraint inc_uq uses INCLUDE",
        "column ser.big uses a sequence with options of its own",
        "sequence ser_s_seq",
        "view v uses a comment",
        "column v.id uses a comment on a view",
        "materialized view mv uses WITH (fillfactor=80)",
    ):
        assert warning in err, err
    assert "column ser.id" not in err
    assert (
        "s = integer().default(sql(\"nextval('ser_s_seq'::regclass)\"))"
        in (home / "pulled.py").read_text()
    )
    await execute(kit_url, "INSERT INTO ser (s) VALUES (NULL)")  # push must not refuse it
    (home / "mizzle.toml").write_text('schema = "pulled"\nout = "migrations"\n')
    await assert_settled(capsys)


async def test_pull_warns_about_temporal_keys_and_unchecked_not_null(
    home: Path, kit_url: str, capsys: Output, caplog: pytest.LogCaptureFixture
) -> None:
    if (await fetch_one(kit_url, "SELECT current_setting('server_version_num')::int"))[0] < 180000:
        pytest.skip("PostgreSQL 18")
    await execute(
        kit_url,
        """CREATE TABLE p (id int4range, during tstzrange,
             CONSTRAINT p_pk PRIMARY KEY (id, during WITHOUT OVERLAPS));
        CREATE TABLE c (id int PRIMARY KEY, a int, r int4range, during tstzrange,
             CONSTRAINT c_fk FOREIGN KEY (r, PERIOD during) REFERENCES p (id, PERIOD during));
        INSERT INTO c VALUES (1);
        ALTER TABLE c ADD CONSTRAINT nn NOT NULL a NOT VALID""",
    )
    assert await cli("pull", "--out", "pulled.py") == 0
    err = capsys.readouterr().err + caplog.text
    for warning in (
        "primary key p_pk uses WITHOUT OVERLAPS",
        "foreign key c_fk uses PERIOD",
        "column c.a uses NOT NULL ... NOT VALID",
    ):
        assert warning in err, err


async def test_pull_warns_about_a_partitioned_table(
    home: Path, kit_url: str, capsys: Output
) -> None:
    declare(home, "")
    await execute(
        kit_url,
        "CREATE TABLE ev (id int, at date) PARTITION BY RANGE (at);"
        "CREATE TABLE sub (id int, at date) PARTITION BY RANGE (at);"
        "CREATE TABLE sub1 PARTITION OF sub DEFAULT PARTITION BY RANGE (at);",
    )
    capsys.readouterr()
    assert await cli("pull", "--out", "pulled.py") == 0
    err = capsys.readouterr().err
    assert "the PARTITION BY of table ev " in err and "the PARTITION BY of table sub " in err
    assert "partition sub1 of sub" in err and "PARTITION BY of table sub1" not in err


# -- operator classes outside the search path --------------------------------------------------


@pytest.mark.parametrize("schema", ["ext", '"My ext"'])
async def test_an_operator_class_keeps_its_schema(
    home: Path, kit_url: str, capsys: Output, schema: str
) -> None:
    # pull wrote gin_trgm_ops alone, and the migration failed: no such operator class.
    ddl = f"CREATE SCHEMA {schema}; CREATE EXTENSION pg_trgm SCHEMA {schema};"
    declare(home, "")
    await execute(
        kit_url,
        f"{ddl} CREATE TABLE t (id int PRIMARY KEY, a text, b text);"
        f"CREATE INDEX i ON t USING gin (a {schema}.gin_trgm_ops);"
        f"CREATE INDEX j ON t USING gist (lower(a) {schema}.gist_trgm_ops (siglen = 32), b"
        f" {schema}.gist_trgm_ops);",
    )
    definitions = "SELECT array_agg(indexdef ORDER BY 1) FROM pg_indexes WHERE tablename = 't'"
    before = await fetch_one(kit_url, definitions)
    assert await cli("pull", "--update") == 0
    await migrated(capsys)
    await assert_settled(capsys)
    assert await cli("pull", "--out", "again.mizzle") == 0  # the reader takes what it writes
    declare(home, (home / "again.mizzle").read_text())
    capsys.readouterr()
    assert await cli("generate") == 0
    assert "No schema changes" in capsys.readouterr().out
    await assert_settled(capsys)
    await execute(kit_url, "DROP TABLE t, __mizzle_migrations")
    await migrated(capsys)
    assert await fetch_one(kit_url, definitions) == before


async def test_an_old_snapshot_without_the_schema_has_no_drift(
    home: Path, kit_url: str, capsys: Output
) -> None:
    index = '@@index(a) @using(gin) @ops({}gin_trgm_ops) @name("i")'
    index += '\n @@index(lower(a)) @using(gin) @ops({}gin_trgm_ops) @name("j")'
    source = "table t {{\n id integer @id\n a text\n " + index + "\n}}"
    await execute(kit_url, "CREATE SCHEMA ext; CREATE EXTENSION pg_trgm SCHEMA ext")
    declare(home, source.format("ext.", "ext."))
    assert await cli("generate") == 0
    await migrated(capsys)
    [path] = (home / "migrations").glob("0*/snapshot.json")
    path.write_text(path.read_text().replace("ext.gin", "gin"))
    declare(home, source.format("", ""))
    await assert_settled(capsys)
    assert "drift:       none" in await doctor(capsys)
    assert await cli("pull", "--update") == 0
    assert "Up to date" in capsys.readouterr().out


# -- INVALID indexes (A3) ----------------------------------------------------------------------

_T = "table t {\n id serial @id\n a text\nMORE}\n"
_UNIQUE = _T.replace("MORE", ' @@index(a) @unique @name("i")\n')


@pytest.fixture
async def failed_index(home: Path, kit_url: str) -> None:
    declare(home, _T.replace("MORE", ""))
    assert await cli("generate") == 0 and await cli("migrate") == 0
    await execute(kit_url, "INSERT INTO t (a) VALUES ('x'), ('x')")
    with pytest.raises(asyncpg.UniqueViolationError):
        await execute(kit_url, "CREATE UNIQUE INDEX CONCURRENTLY i ON t (a)")
    declare(home, _UNIQUE)


@pytest.mark.usefixtures("failed_index")
async def test_an_invalid_index_does_not_count_as_there(
    home: Path, kit_url: str, capsys: Output, caplog: pytest.LogCaptureFixture
) -> None:
    # A failed CREATE UNIQUE INDEX CONCURRENTLY leaves an index that checks nothing: the
    # retry with IF NOT EXISTS was recorded as applied, and doctor and push said all is well.
    path = await custom(
        home,
        "-- mizzle:no-transaction\nCREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS i ON t (a);",
        "--record-schema",
    )
    capsys.readouterr()
    assert await cli("migrate") == 1
    assert "index public.i on public.t is INVALID" in capsys.readouterr().err
    assert await cli("status") == 0
    assert "1 pending" in capsys.readouterr().out
    assert "create index i" in await doctor(capsys)
    assert "index i on t is INVALID" in caplog.text
    caplog.clear()
    assert await cli("pull", "--out", "pulled.py") == 0
    assert "index i on t is INVALID" in caplog.text
    assert "unique_index('i')" in (home / "pulled.py").read_text()

    await execute(kit_url, "DELETE FROM t")
    done = await pushed(capsys)
    assert done.index('DROP INDEX "i"') < done.index('CREATE UNIQUE INDEX "i"')
    await assert_settled(capsys)
    assert path.exists() and "Applied 1" in await migrated(capsys)


@pytest.mark.usefixtures("failed_index")
async def test_other_migrations_run_beside_an_invalid_index(home: Path, capsys: Output) -> None:
    await custom(home, "ALTER TABLE t ADD COLUMN b integer; -- the index i is another matter")
    assert "Applied 1 migration(s)." in await migrated(capsys)


@pytest.mark.parametrize(
    ("sql", "refused"),
    [
        ("CREATE INDEX i ON public.u (a)", False),
        ("CREATE INDEX i ON u (a); COMMENT ON TABLE tenant.u IS 'x'", False),
        ("CREATE INDEX IF NOT EXISTS i ON tenant.u (a)", True),
        ('CREATE INDEX IF NOT EXISTS "i" ON ONLY "tenant" . "u" (a)', True),
        ("SET search_path = tenant; CREATE INDEX IF NOT EXISTS i ON u (a)", True),
        ("SET search_path = tenant; CREATE INDEX IF NOT EXISTS i ON u (a); RESET ALL", True),
        (
            "-- mizzle:no-transaction\nSET search_path = tenant\n-- mizzle:breakpoint\n"
            "-- mizzle:no-transaction\nCREATE INDEX CONCURRENTLY IF NOT EXISTS i ON u (a)",
            True,
        ),
    ],
)
async def test_an_invalid_index_of_another_schema(
    home: Path, kit_url: str, capsys: Output, sql: str, refused: bool
) -> None:
    declare(home, "table t {\n id integer @id\n}")
    assert await cli("generate") == 0
    await execute(
        kit_url,
        "CREATE TABLE u (a int); CREATE SCHEMA tenant; CREATE TABLE tenant.u (a int);"
        "INSERT INTO tenant.u VALUES (1), (1)",
    )
    with pytest.raises(asyncpg.UniqueViolationError):
        await execute(kit_url, "CREATE UNIQUE INDEX CONCURRENTLY i ON tenant.u (a)")
    await custom(home, sql)
    capsys.readouterr()
    assert await cli("migrate") == int(refused)
    assert ("index tenant.i on tenant.u is INVALID" in capsys.readouterr().err) == refused


@pytest.mark.usefixtures("failed_index")
@pytest.mark.parametrize("name", ["x" * 70, '"' + "é" * 40 + '"', "a" + "é" * 40])
async def test_an_invalid_index_with_a_long_name(
    home: Path, kit_url: str, capsys: Output, name: str
) -> None:
    with pytest.raises(asyncpg.UniqueViolationError):
        await execute(kit_url, f"CREATE UNIQUE INDEX CONCURRENTLY {name} ON t (a)")
    await custom(
        home,
        f"-- mizzle:no-transaction\nCREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {name} ON t (a)",
    )
    capsys.readouterr()
    assert await cli("migrate") == 1
    assert "is INVALID" in capsys.readouterr().err


@pytest.mark.usefixtures("failed_index")
async def test_a_broken_index_is_not_being_built_while_vacuum_runs(
    kit_url: str, capsys: Output, caplog: pytest.LogCaptureFixture
) -> None:
    # VACUUM holds the lock that CREATE INDEX CONCURRENTLY holds, so push left the index.
    await execute(kit_url, "INSERT INTO t SELECT i, i FROM generate_series(10, 50000) i")
    vacuum = await asyncpg.connect(kit_url)
    try:
        await vacuum.execute("SET vacuum_cost_delay = 100; SET vacuum_cost_limit = 1")
        running = asyncio.create_task(vacuum.execute("VACUUM t"))
        count = "SELECT count(*) FROM pg_stat_progress_vacuum WHERE relid = 't'::regclass"
        for _ in range(100):
            if (await fetch_one(kit_url, count))[0]:
                break
            await asyncio.sleep(0.05)
        assert "drop index i" in await doctor(capsys)
        assert "CREATE INDEX CONCURRENTLY failed" in caplog.text
        assert (await fetch_one(kit_url, count))[0] == 1
    finally:
        vacuum.terminate()
    with pytest.raises((asyncpg.PostgresError, asyncpg.InterfaceError, OSError)):
        await running


async def test_an_index_being_built_is_left_alone(home: Path, kit_url: str, capsys: Output) -> None:
    declare(home, _T.replace("MORE", ""))
    await pushed(capsys)
    blocker, builder = await asyncpg.connect(kit_url), await asyncpg.connect(kit_url)
    # A push that waits for the builder fails, instead of hanging here.
    await blocker.execute(f"ALTER DATABASE {kit_url.rpartition('/')[2]} SET lock_timeout = '3s'")
    try:
        transaction = blocker.transaction()
        await transaction.start()
        await blocker.execute("INSERT INTO t (a) VALUES ('x')")
        build = asyncio.create_task(builder.execute("CREATE UNIQUE INDEX CONCURRENTLY i ON t (a)"))
        for _ in range(100):
            if (await fetch_one(kit_url, "SELECT to_regclass('i') IS NOT NULL"))[0]:
                break
            await asyncio.sleep(0.05)
        declare(home, _UNIQUE)
        await assert_settled(capsys)
        declare(home, _T.replace("MORE", ""))
        await assert_settled(capsys)
        declare(home, _UNIQUE.replace(" @unique", ""))
        assert await cli("push", "--force") == 1
        assert "being built by another session" in capsys.readouterr().err
        await transaction.rollback()
        await build
        declare(home, _UNIQUE)
        await assert_settled(capsys)
    finally:
        await blocker.close()
        await builder.close()


# -- session settings (A7) ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "leak",
    [
        "SET session_replication_role = replica",
        "SET default_transaction_read_only = on",
        "SET ROLE mizzle_leak",
        "SET SESSION AUTHORIZATION mizzle_leak",
        "SET search_path = nowhere",
        "-- mizzle:no-transaction\nSET default_transaction_read_only = on",
    ],
)
async def test_a_migration_leaves_no_session_settings(
    home: Path, kit_url: str, capsys: Output, leak: str
) -> None:
    # One migration's SET reached the next in the same run, but not in two runs: rows no
    # foreign key had checked, tables of another owner.
    declare(home, "table t {\n id integer @id\n r integer? -> t.id\n}")
    assert await cli("generate") == 0
    await custom(home, leak)
    await custom(home, "CREATE TABLE made (id int)")
    await execute(
        kit_url,
        "DO $$ BEGIN CREATE ROLE mizzle_leak; EXCEPTION WHEN duplicate_object THEN END $$;"
        "GRANT CREATE ON SCHEMA public TO mizzle_leak",
    )
    try:
        await migrated(capsys)
        [owner] = await fetch_one(
            kit_url, "SELECT relowner::regrole::text FROM pg_class WHERE oid = 'made'::regclass"
        )
        assert owner != "mizzle_leak"
        await custom(home, leak)
        await custom(home, "INSERT INTO t VALUES (1, 999)")
        assert await cli("migrate") == 1
        assert "violates foreign key" in capsys.readouterr().err
    finally:
        await execute(kit_url, "DROP OWNED BY mizzle_leak; DROP ROLE mizzle_leak")


async def test_the_session_keeps_its_own_settings_and_the_lock(kit_url: str) -> None:
    from mizzle.core.steps import Statement
    from mizzle.dialects.postgres.driver import PostgresDriver
    from mizzle.kit.migrate import apply_statements

    driver = await PostgresDriver.connect(
        kit_url, pool_size=1, server_settings={"application_name": "own", "work_mem": "5MB"}
    )
    try:
        async with driver.acquire() as conn:
            await conn.execute("SET statement_timeout = '7s'", [])
            await conn.execute("SELECT pg_advisory_lock(42)", [])
            await apply_statements(
                conn, [Statement("SET statement_timeout = 0"), Statement("SET work_mem = '9MB'")]
            )
            [row] = await conn.fetch(
                "SELECT current_setting('statement_timeout'), current_setting('work_mem'), "
                "current_setting('application_name'), (SELECT count(*) FROM pg_locks "
                "WHERE locktype = 'advisory' AND pid = pg_backend_pid())",
                [],
            )
            assert list(row) == ["7s", "5MB", "own", 1]
    finally:
        await driver.close()


async def test_each_migration_starts_with_the_settings_of_on_connect(
    home: Path, kit_url: str, capsys: Output
) -> None:
    # RESET ALL also undoes a custom setting, and PostgreSQL does not list those.
    from mizzle import Database
    from mizzle.dialects.base import Connection
    from mizzle.kit import migrate

    declare(home, "table t {\n id integer @id\n}")
    assert await cli("generate") == 0
    record = "INSERT INTO seen VALUES (current_setting('app.actor'), current_setting('work_mem'));"
    await custom(home, "CREATE TABLE seen (actor text, mem text);" + record)
    await custom(home, record + "SET app.actor = 'eve'; SET work_mem = '9MB'")
    await custom(home, "-- mizzle:no-transaction\nSET app.actor = 'eve'")
    await custom(home, record)

    async def hook(conn: Connection) -> None:
        await conn.execute("SELECT set_config('app.actor', 'bob', false)", [])
        await conn.execute("SET work_mem = '7MB'", [])
        await conn.execute("CREATE TEMP TABLE mine (id int)", [])

    async with await Database.connect(kit_url, schema=[], on_connect=hook) as db:
        assert len(await migrate(db, str(home / "migrations"))) == 5
    assert await fetch_one(kit_url, "SELECT array_agg(actor || mem) FROM seen") == (["bob7MB"] * 3,)
    capsys.readouterr()


async def test_seed_files_share_one_session(home: Path, kit_url: str, capsys: Output) -> None:
    declare(home, "")
    await execute(kit_url, "CREATE SCHEMA app; CREATE TABLE app.s (v text)")
    (home / "seeds").mkdir()
    (home / "seeds" / "00.sql").write_text("SET search_path = app; SET app.who = 'x'")
    (home / "seeds" / "01.sql").write_text(
        "-- mizzle:no-transaction\nINSERT INTO s VALUES (current_setting('app.who'))"
    )
    (home / "seeds" / "02.sql").write_text("INSERT INTO s VALUES (current_setting('app.who'))")
    assert await cli("seed") == 0, capsys.readouterr()
    assert await fetch_one(kit_url, "SELECT array_agg(v) FROM app.s") == (["x", "x"],)


# -- reset with deferred constraints -----------------------------------------------------------

_CIRCLE = """table t {
 id integer @id
 a integer? -> t.id @deferrable @initially_deferred
 n integer? -> t.id @deferrable
MORE}
"""


async def test_reset_with_deferred_constraints(home: Path, kit_url: str, capsys: Output) -> None:
    # In reset's one transaction the rows still waited for their check: ALTER TABLE failed.
    declare(home, _CIRCLE.replace("MORE", ""))
    assert await cli("generate") == 0
    circle = "INSERT INTO t (id, a) VALUES (1, 2); INSERT INTO t (id, a) VALUES (2, 1);"
    await custom(home, circle)
    declare(home, _CIRCLE.replace("MORE", " b text?\n"))
    assert await cli("generate") == 0
    # t_a_fkey waits again, t_n_fkey does not, and a new constraint has its own mode.
    await custom(
        home,
        "INSERT INTO t (id, a) VALUES (3, 4); INSERT INTO t (id, a) VALUES (4, 3);"
        "DO $$ BEGIN INSERT INTO t (id, n) VALUES (5, 6); RAISE 'not checked at once';"
        " EXCEPTION WHEN foreign_key_violation THEN END $$;"
        "CREATE TABLE IF NOT EXISTS late (id int PRIMARY KEY,"
        " r int REFERENCES late DEFERRABLE INITIALLY DEFERRED);"
        "DELETE FROM late; INSERT INTO late VALUES (1, 2); INSERT INTO late VALUES (2, 1);",
    )
    await migrated(capsys)
    database = kit_url.rpartition("/")[2]
    assert await cli("reset", "--force", "--database", database) == 0, capsys.readouterr()
    assert await fetch_one(kit_url, "SELECT count(*) FROM t") == (4,)

    # A row that breaks a deferred constraint still fails, and changes nothing.
    await custom(home, "INSERT INTO t (id, a) SELECT 9, 99 WHERE current_setting('x.y', true) = ''")
    await custom(home, "SELECT 1")
    await migrated(capsys)
    await execute(kit_url, f"ALTER DATABASE {database} SET x.y = ''")
    assert await cli("reset", "--force", "--database", database) == 1
    assert "database is unchanged" in capsys.readouterr().err
    assert await fetch_one(kit_url, "SELECT count(*) FROM t") == (4,)


async def test_constraints_of_one_name_are_checked(kit_url: str) -> None:
    from mizzle.dialects.postgres.driver import PostgresDriver
    from mizzle.kit.migrate import check_constraints_now

    driver = await PostgresDriver.connect(kit_url, pool_size=1)
    try:
        async with driver.acquire() as conn, conn.transaction():
            await check_constraints_now(conn)  # none to check
            await conn.execute(
                'CREATE SCHEMA "S.x"; CREATE TABLE "S.x".a (id int PRIMARY KEY, r int, CONSTRAINT'
                ' "c d" FOREIGN KEY (r) REFERENCES "S.x".a DEFERRABLE INITIALLY DEFERRED);'
                'CREATE TABLE "S.x".b (r int, CONSTRAINT "c d" CHECK (r > 0));'
                'INSERT INTO "S.x".a VALUES (1, 2), (2, 1);',
                [],
            )
            await check_constraints_now(conn)
            await conn.execute('ALTER TABLE "S.x".a ADD COLUMN z int', [])
    finally:
        await driver.close()


# -- comments, quoted names (A8, A9) -----------------------------------------------------------


async def test_an_empty_comment_is_no_comment(home: Path, kit_url: str, capsys: Output) -> None:
    source = """class T(Table, name="t"):
    id = integer().primary_key()
    a = text().comment("{}")
"""
    declare_python(home, source.replace("{}", ""))
    await pushed(capsys)
    await assert_settled(capsys)
    declare_python(home, source.replace("{}", "x"))
    assert "COMMENT ON COLUMN" in await pushed(capsys)
    declare_python(home, source.replace("{}", ""))
    assert "COMMENT ON COLUMN" in await pushed(capsys)
    assert (await fetch_one(kit_url, "SELECT col_description('t'::regclass, 2)"))[0] is None
    await assert_settled(capsys)


async def test_quote_all_identifiers_changes_nothing(
    home: Path, kit_url: str, capsys: Output
) -> None:
    # nextval('"t_id_seq"') was not taken for a serial column.
    declare(home, _UNIQUE + "view v {\n id integer\n} as (select id from t where a <> '')\n")
    assert await cli("generate") == 0
    await migrated(capsys)
    await execute(
        kit_url,
        "DO $$ BEGIN EXECUTE format('ALTER DATABASE %I SET quote_all_identifiers = on', "
        "current_database()); END $$",
    )
    assert "drift:       none" in await doctor(capsys)
    await assert_settled(capsys)


# -- what a failed migration prints -------------------------------------------------------------


async def test_a_lost_connection_prints_its_error_only(
    home: Path, capsys: Output, caplog: pytest.LogCaptureFixture
) -> None:
    await custom(home, "SELECT pg_terminate_backend(pg_backend_pid())")
    assert await cli("migrate") == 1
    assert "could not release the migration lock" in caplog.text
    assert "Traceback" not in caplog.text  # printed before the error that matters
    assert "terminating connection" in capsys.readouterr().err


async def test_a_big_failing_statement_is_shortened(home: Path, capsys: Output) -> None:
    await custom(home, f"SELECT 1/0, '{'x' * 100_000}' AS the_end")
    assert await cli("migrate") == 1
    err = capsys.readouterr().err
    assert len(err) < 6000 and "characters left out" in err and "the_end" in err


# -- changes several objects depend on ---------------------------------------------------------


def t(columns: str, more: str = "") -> str:
    return f"table t {{\n id integer @id\n {columns}\n}}\n{more}"


def enum_users(labels: str) -> str:
    return f"enum e {{ {labels} }}\n" + t(
        "c e @default(a)\n @@check(c <> 'a' or id > 0) @name(\"k\")\n"
        " @@index(id) @where(c = 'a') @name(\"i\")\n @@unique(c, id)"
    )


def view_chain(kind: str) -> str:
    return t(
        f"c {kind}",
        f"view m @materialized {{\n c {kind}\n @@index(c) @unique\n}} as (select c from t)\n"
        f"view b {{\n c {kind}\n}} as (select c from m)\n"
        f"view aa {{\n c {kind}\n}} as (select c from b)",
    )


def column_users(name: str) -> str:
    return t(
        f"{name} integer\n g integer? @generated({name} + 1)\n"
        f' @@index({name}) @where({name} > 0) @name("i")\n @@check({name} > 0) @name("k")\n'
        f" @@rls\n @@policy(p) @using({name} > 0)",
        f"view v {{\n c integer\n}} as (select {name} as c from t)",
    )


def three_schemas(changed: str) -> str:
    return "".join(
        f"table {schema}t {{\n id integer @id\n n integer\n @@index(n) @where(n > {limit})"
        f' @name("i")\n @@check(n > {limit}) @name("c")\n}}\n'
        for schema, limit in (("a.", "0"), ("b.", changed), ("", "0"))
    )


def two_indexes(first: str, second: str) -> str:
    return t(f'a integer\n b integer\n @@index(a) @name("{first}")\n @@index(b) @name("{second}")')


_LONG = "a_name_as_long_as_postgresql_allows_a_name_to_be_here"  # 53 bytes


def long_names(kind: str) -> str:
    return "".join(
        f'table `{name}` {{\n id serial @id\n `{name}` {kind}\n @@index(`{name}`) @name("i{n}")\n'
        f' @@unique(`{name}`) @name("{name[:-1]}u")\n}}\n'
        for n, name in enumerate(
            (f"{_LONG}4567", f"{_LONG}45678901", f"{_LONG}456789012x", f"{_LONG}éééé", "界" * 21)
        )
    )


_ARRAYS = t("c e[] @default('{a,b}')\n d e[][] @default('{{a},{b}}')")


@pytest.mark.parametrize(
    ("before", "after", "seed", "rename", "query", "want"),
    [
        pytest.param(
            "enum e { a, b, c }\n" + _ARRAYS,
            "enum e { c, b, a }\n" + _ARRAYS,
            "INSERT INTO t (id) VALUES (1)",
            None,
            "SELECT concat(c, d, c[1] > c[2]) FROM t",
            "{a,b}{{a},{b}}t",
            id="reorder-enum-of-arrays",
        ),
        pytest.param(
            enum_users("a, b, c"),
            enum_users("a, b"),
            "INSERT INTO t (id) VALUES (1)",
            None,
            "SELECT concat(c, enum_range(c)) FROM t",
            "a{a,b}",
            id="remove-enum-value",
        ),
        pytest.param(
            view_chain("integer"),
            view_chain("bigint"),
            "INSERT INTO t VALUES (1, 5); REFRESH MATERIALIZED VIEW m",
            None,
            "SELECT concat(pg_typeof(c), c) FROM aa",
            "bigint5",
            id="type-under-view-chain",
        ),
        pytest.param(
            column_users("c"),
            column_users("d"),
            "INSERT INTO t VALUES (1, 5)",
            "t.c=d",
            "SELECT concat(v.c, d, g) FROM v, t",
            "556",
            id="rename-column-used-everywhere",
        ),
        pytest.param(
            "table p {\n id integer @id\n}",
            "table c {\n id integer @id\n a integer\n b integer\n"
            " @@foreign_key(a, b) -> p(id, k)\n}\n"
            "table p {\n id integer @id\n k integer @default(1)\n @@unique(id, k)\n}",
            "INSERT INTO p VALUES (7)",
            None,
            "INSERT INTO c VALUES (1, 7, 1) RETURNING concat(a, b)",
            "71",
            id="child-of-new-composite-unique",
        ),
        pytest.param(
            three_schemas("0"),
            three_schemas("5"),
            "INSERT INTO b.t VALUES (1, 6)",
            None,
            "SELECT string_agg(pg_get_constraintdef(oid), ' ' ORDER BY conrelid::regclass::text)"
            " FROM pg_constraint WHERE conname = 'c'",
            "CHECK ((n > 0)) CHECK ((n > 5)) CHECK ((n > 0))",
            id="same-names-in-three-schemas",
        ),
        pytest.param(
            two_indexes("x", "y"),
            two_indexes("y", "x"),
            "SELECT 1",
            None,
            "SELECT concat(pg_get_indexdef('x'::regclass, 1, true),"
            " pg_get_indexdef('y'::regclass, 1, true))",
            "ba",
            id="swap-index-names",
        ),
        pytest.param(
            long_names("integer"),
            long_names("bigint"),
            "SELECT 1",
            None,
            "SELECT string_agg(DISTINCT octet_length(relname)::text, ' ') FROM pg_class"
            " WHERE relname LIKE 'a\\_name%' AND relkind = 'r'",
            "57 61 63",
            id="long-names",
        ),
    ],
)
async def test_changes_with_dependents(
    home: Path,
    kit_url: str,
    capsys: Output,
    before: str,
    after: str,
    seed: str,
    rename: str | None,
    query: str,
    want: str,
) -> None:
    declare(home, before)
    assert await cli("generate") == 0
    await migrated(capsys)
    await execute(kit_url, seed)
    declare(home, after)
    renames = ("--rename", rename) if rename else ("--no-renames",)
    assert await cli("generate", "--allow-data-loss", *renames) == 0
    await migrated(capsys)
    assert (await fetch_one(kit_url, query))[0] == want
    assert "drift:       none" in await doctor(capsys)
    await assert_settled(capsys)
    # An empty database gets the same schema from the history.
    await execute(kit_url, "DROP TABLE __mizzle_migrations; DROP SCHEMA public CASCADE")
    await execute(kit_url, "DROP SCHEMA IF EXISTS a CASCADE; DROP SCHEMA IF EXISTS b CASCADE")
    await execute(kit_url, "CREATE SCHEMA public")
    await migrated(capsys)
    assert "drift:       none" in await doctor(capsys)


async def test_on_connect_may_give_up_the_rights_its_settings_need(
    home: Path, kit_url: str, capsys: Output
) -> None:
    # The user was restored before the settings, which it may not set.
    from mizzle import Database
    from mizzle.dialects.base import Connection
    from mizzle.kit import migrate

    declare(home, "table t {\n id integer @id\n}")
    assert await cli("generate") == 0
    record = "INSERT INTO seen SELECT session_user, current_user, current_setting('{}')"
    logs = record.format("log_min_duration_statement")
    await custom(home, f"CREATE TABLE seen (s text, c text, v text); {logs}")
    await custom(home, f"RESET ROLE; {logs}; SET work_mem = '9MB'")
    await custom(home, logs)
    role = f"mizzle_hook_{uuid.uuid4().hex[:8]}"
    await execute(
        kit_url,
        f"CREATE ROLE {role}; CREATE ROLE {role}_b; CREATE ROLE {role}_su SUPERUSER; "
        f"GRANT {role}_b TO {role}; GRANT CREATE ON SCHEMA public TO {role}, {role}_b; "
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {role}, {role}_b GRANT ALL ON TABLES TO PUBLIC; "
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {role}, {role}_b GRANT ALL ON SEQUENCES TO PUBLIC",
    )
    hooks = [
        (f"SET SESSION AUTHORIZATION {role}; SET ROLE {role}_b", (role, f"{role}_b")),
        (f"SET SESSION AUTHORIZATION {role}", (role, role)),
        (f"SET ROLE {role}_su", ("mizzle", f"{role}_su")),
    ]
    try:
        for last, (session, current) in hooks:
            calls = 0

            async def hook(conn: Connection, last: str = last) -> None:
                nonlocal calls
                calls += 1
                # Another value each time: this one is set again, not left as the hook has it.
                value = 7000 if calls == 1 else 8000
                await conn.execute(f"SET log_min_duration_statement = {value}; {last}", [])

            async with await Database.connect(
                kit_url, schema=[], on_connect=hook, pool_size=1
            ) as db:
                assert len(await migrate(db, str(home / "migrations"))) == 4
            rows = "SELECT array_agg(concat_ws(' ', s, c, v)) FROM seen"
            [seen] = await fetch_one(kit_url, rows)
            assert seen[0] == seen[2] == f"{session} {current} 7s"
            await execute(kit_url, "DROP TABLE seen, t, __mizzle_migrations")
    finally:
        names = f"{role}, {role}_b, {role}_su"
        await execute(kit_url, f"DROP OWNED BY {names}; DROP ROLE {names}")


@pytest.mark.usefixtures("failed_index")
@pytest.mark.parametrize(
    ("sql", "refused"),
    [
        ("UPDATE t SET i = lower(i)", False),
        ("CREATE INDEX other ON t (i)", False),
        ("ALTER TABLE t ADD CONSTRAINT k CHECK (i <> '')", False),
        ("CREATE TABLE part (LIKE t) PARTITION BY LIST (i); DROP TABLE part", False),
        ("CREATE UNIQUE INDEX IF NOT EXISTS i ON t (a)", True),
        ('/* i */ create unique index if not exists "i" on only public.t using btree (i)', True),
        ("ALTER TABLE t RENAME i TO b; CREATE INDEX IF NOT EXISTS i ON t (b)", True),
    ],
)
async def test_an_invalid_index_named_as_a_column(
    home: Path, kit_url: str, capsys: Output, sql: str, refused: bool
) -> None:
    # Any word counted as the index's name, so a column of that name stopped the migration.
    await execute(kit_url, "ALTER TABLE t ADD COLUMN i text")
    await custom(home, sql)
    capsys.readouterr()
    assert await cli("migrate") == int(refused)
    assert ("index public.i on public.t is INVALID" in capsys.readouterr().err) == refused


async def test_attaching_an_invalid_index(home: Path, kit_url: str, capsys: Output) -> None:
    declare(home, "table t {\n id integer @id\n}")
    await execute(
        kit_url,
        "CREATE TABLE p (a int) PARTITION BY LIST (a); CREATE TABLE p1 PARTITION OF p "
        "FOR VALUES IN (1); CREATE INDEX pi ON ONLY p (a); INSERT INTO p VALUES (1)",
    )
    await execute(kit_url, "CREATE INDEX ci ON p1 (a)")
    await execute(
        kit_url, "UPDATE pg_index SET indisvalid = false WHERE indexrelid = 'ci'::regclass"
    )
    await custom(home, "ALTER INDEX pi ATTACH PARTITION public.ci")
    capsys.readouterr()
    assert await cli("migrate") == 1
    assert "index public.ci on public.p1 is INVALID" in capsys.readouterr().err
