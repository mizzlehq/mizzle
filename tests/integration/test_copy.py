"""COPY: copy_into (bulk load) and copy_to (export)."""

import asyncio
import io
from collections.abc import Buffer, Iterator
from pathlib import Path
from typing import final

import pydantic
import pytest
from asyncpg import Range
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from mizzle import (
    Database,
    DatabaseError,
    QueryError,
    Table,
    UniqueViolation,
    asc,
    eq,
    placeholder,
    sql,
)
from mizzle.dialects.postgres.driver import PostgresDriver
from mizzle.pg import array, custom, integer, jsonb, serial, text
from tests.integration.test_bulk import Rows, count, db, rows
from tests.integration.test_fuzz_types import Owners, Things, check, runner, thing_values
from tests.models import Role, Users

__all__ = ["db", "runner"]  # fixtures


# -- copy_into ----------------------------------------------------------------------


async def test_copy_into_round_trips(db: Database) -> None:
    sent = [
        {"n": 1, "label": "plain", "small": 7, "doc": {"a": [1, None, "x"]}},
        {"n": 2, "label": "tab\tnew\nline\\ 'q' \"dq\"", "small": None, "doc": None},
        {"n": 3, "label": "", "small": -32768, "doc": [1.5, True]},
    ]
    assert await db.copy_into(Rows, sent) == 3
    got = await db.select().from_(Rows).order_by(asc(Rows.n))
    assert [{k: getattr(r, k) for k in sent[0]} for r in got] == sent
    # Enums (and server defaults for columns left out) through the shared test schema.
    assert await db.copy_into(Users, [{"email": "a@x.io", "role": Role.ADMIN}]) == 1
    [user] = await db.select().from_(Users)
    assert user.role is Role.ADMIN and user.created_at is not None


async def test_copy_into_takes_models(db: Database) -> None:
    class Row(pydantic.BaseModel):
        n: int
        label: str

    assert await db.copy_into(Rows, (Row(n=i, label=str(i)) for i in range(3))) == 3
    assert await count(db) == 3


async def test_copy_into_columns_and_generators(db: Database) -> None:
    assert await db.copy_into(Rows, rows(500), columns=[Rows.n, Rows.label]) == 500
    assert await db.copy_into(Rows, iter([])) == 0
    assert await count(db) == 500


async def test_copy_into_inside_a_transaction(db: Database) -> None:
    with pytest.raises(RuntimeError):
        async with db.transaction() as tx:
            await tx.copy_into(Rows, rows(10))
            assert await tx.select().from_(Rows).where(eq(Rows.n, 3))
            raise RuntimeError
    assert await count(db) == 0


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ({"n": 1, "label": "x", "nope": 1}, "has no column"),
        ({"n": 1, "label": None}, "NOT NULL"),
        ({"n": "1", "label": "x"}, "expects int"),
        ({"n": 1}, "required"),
        ({"n": 1, "label": "x", "small": 1}, "sets small"),
        ({"label": "x"}, "required"),
        ({"n": 1, "label": sql("'x'")}, "SQL expressions"),
    ],
)
async def test_copy_into_checks_rows_like_insert(
    db: Database, bad: dict[str, object], message: str
) -> None:
    # The bad row comes after good ones, mid-COPY: nothing is stored.
    with pytest.raises(QueryError, match=message):
        await db.copy_into(Rows, [*rows(1000, start=10), bad])
    assert await count(db) == 0


async def test_copy_into_column_checks(db: Database) -> None:
    with pytest.raises(QueryError, match="required"):
        await db.copy_into(Rows, rows(1), columns=[Rows.n])
    with pytest.raises(QueryError, match="not a column"):
        await db.copy_into(Rows, rows(1), columns=[Users.email])
    with pytest.raises(QueryError, match="has no value for small"):
        await db.copy_into(Rows, rows(1), columns=[Rows.n, Rows.label, Rows.small])


@final
class RowsLabelled(Table, name="bulk_rows"):
    id = serial().primary_key()
    n = integer().not_null().unique()
    label = text().not_null().default_fn(lambda: "made")


async def test_copy_into_columns_runs_default_fn(db: Database) -> None:
    # A default_fn column left out of columns= gets its default, as insert() gives it.
    assert await db.copy_into(RowsLabelled, [{"n": 1}, {"n": 2}], columns=[RowsLabelled.n]) == 2
    assert await db.copy_into(RowsLabelled, [{"n": 3, "label": "mine"}]) == 1
    got = await db.select(RowsLabelled.label).from_(RowsLabelled).order_by(asc(RowsLabelled.n))
    assert [label for (label,) in got] == ["made", "made", "mine"]


async def test_copy_into_errors_hide_values(db: Database) -> None:
    secret = "s3cret-value"
    await db.copy_into(Rows, [{"n": 1, "label": secret}])
    with pytest.raises(UniqueViolation) as unique:
        await db.copy_into(Rows, [{"n": 1, "label": secret}])
    with pytest.raises(DatabaseError, match="value hidden") as overflow:
        await db.copy_into(Rows, [{"n": 2, "label": "x", "small": 99999}])
    for error in (unique.value, overflow.value):
        assert secret not in str(error) and "99999" not in str(error)
    assert await count(db) == 1


class Stays(Table, name="copy_stays"):
    id = serial().primary_key()
    n = integer().not_null()
    nights = custom("int4range")


async def test_copy_into_custom_columns_falls_back_to_insert(
    db: Database, driver: PostgresDriver
) -> None:
    # COPY sends binary values, which an extension type may not have: insert_many instead.
    async with driver.acquire() as conn:
        await conn.execute(
            "DROP TABLE IF EXISTS copy_stays;"
            " CREATE TABLE copy_stays (id serial PRIMARY KEY, n int NOT NULL, nights int4range)",
            [],
        )
    try:
        rows = [{"n": 1, "nights": Range(1, 3)}, {"n": 2, "nights": None}]
        assert await db.copy_into(Stays, rows) == 2
        got = await db.select(Stays.n).from_(Stays).order_by(Stays.n)
        assert got == [(1,), (2,)]
    finally:
        async with driver.acquire() as conn:
            await conn.execute("DROP TABLE copy_stays", [])


async def test_copy_into_checks_columns_before_falling_back_to_insert(
    db: Database, driver: PostgresDriver
) -> None:
    # B13: with a custom() column, insert_many() ran before columns= was checked, so a
    # row went in with columns the list left out, or with a column of another table.
    async with driver.acquire() as conn:
        await conn.execute(
            "DROP TABLE IF EXISTS copy_stays;"
            " CREATE TABLE copy_stays (id serial PRIMARY KEY, n int NOT NULL, nights int4range)",
            [],
        )
    try:
        with pytest.raises(QueryError, match=r"Stays\.n is required"):
            await db.copy_into(Stays, [{"n": 1}], columns=[Stays.nights])
        with pytest.raises(QueryError, match="not a column"):
            await db.copy_into(Stays, [{"n": 1}], columns=[Rows.n])
        with pytest.raises(QueryError, match="sets nights, which the first row"):
            await db.copy_into(Stays, [{"n": 1, "nights": Range(1, 3)}], columns=[Stays.n])
        assert await db.select(Stays.n).from_(Stays) == []
        # B14: a row without a column columns= names went in with NULL.
        with pytest.raises(QueryError, match="row 1 has no value for nights"):
            await db.copy_into(
                Stays, [{"n": 1, "nights": Range(1, 3)}, {"n": 2}], columns=[Stays.n, Stays.nights]
            )
        with pytest.raises(QueryError, match="row 1 has no value for nights"):
            await db.copy_into(Stays, [{"n": 1, "nights": Range(1, 3)}, {"n": 2}])
        assert await db.select(Stays.n).from_(Stays) == []
        assert await db.copy_into(Stays, [{"n": 1}, {"n": 2}], columns=[Stays.n]) == 2
    finally:
        async with driver.acquire() as conn:
            await conn.execute("DROP TABLE copy_stays", [])


class TaggedStays(Table, name="copy_stays"):
    id = serial().primary_key()
    n = integer().not_null()
    nights = custom("int4range")
    tag = integer().default_fn(lambda: 99)


async def test_copy_into_fallback_rows_may_rely_on_python_defaults(
    db: Database, driver: PostgresDriver
) -> None:
    # B15: the fallback's row check looked at the given keys before defaults, so a row
    # leaving a default_fn column out was refused; COPY accepts it.
    async with driver.acquire() as conn:
        await conn.execute(
            "DROP TABLE IF EXISTS copy_stays; CREATE TABLE copy_stays"
            " (id serial PRIMARY KEY, n int NOT NULL, nights int4range, tag int)",
            [],
        )
    try:
        t = TaggedStays
        assert await db.copy_into(t, [{"n": 1}, {"n": 2}], columns=[t.n, t.tag]) == 2
        assert await db.copy_into(t, [{"n": 3}, {"n": 4, "tag": 7}]) == 2
        assert await db.copy_into(t, [{"n": 5, "tag": 7}, {"n": 6}]) == 2
        got = await db.select(t.n, t.tag).from_(t).order_by(t.n)
        assert got == [(1, 99), (2, 99), (3, 99), (4, 7), (5, 7), (6, 99)]
    finally:
        async with driver.acquire() as conn:
            await conn.execute("DROP TABLE copy_stays", [])


async def test_copy_into_reads_each_model_once(db: Database, driver: PostgresDriver) -> None:
    # B16: rows were turned into dicts several times; a serializer that drains an
    # iterator then gave [] the second time, and the row went in with an empty array.
    from typing import Any

    from mizzle.pg import array

    class Lists(Table, name="copy_lists"):
        id = serial().primary_key()
        entries = array(integer()).not_null()
        span = custom("int4range")

    class Plain(Table, name="copy_plain"):
        id = serial().primary_key()
        entries = array(integer()).not_null()

    calls: list[int] = []

    class Payload(pydantic.BaseModel):
        entries: Any

        @pydantic.field_serializer("entries")
        def collect(self, entries: Any) -> list[int]:
            calls.append(1)
            return list(entries)

    async with driver.acquire() as conn:
        await conn.execute(
            "DROP TABLE IF EXISTS copy_lists, copy_plain;"
            " CREATE TABLE copy_lists"
            " (id serial PRIMARY KEY, entries int[] NOT NULL, span int4range);"
            " CREATE TABLE copy_plain (id serial PRIMARY KEY, entries int[] NOT NULL)",
            [],
        )
    try:
        for table in (Lists, Plain):
            calls.clear()
            rows = [Payload(entries=iter([11, 22])), Payload(entries=iter([33]))]
            assert await db.copy_into(table, rows) == 2
            assert len(calls) == 2, table.__name__
        assert await db.select(Lists.entries).from_(Lists).order_by(Lists.id) == [
            ([11, 22],),
            ([33],),
        ]
        assert await db.select(Plain.entries).from_(Plain).order_by(Plain.id) == [
            ([11, 22],),
            ([33],),
        ]
    finally:
        async with driver.acquire() as conn:
            await conn.execute("DROP TABLE copy_lists, copy_plain", [])


@settings(
    max_examples=30,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(sent=st.lists(thing_values, min_size=1, max_size=20))
def test_copy_into_every_type_round_trips(
    runner: tuple[asyncio.Runner, Database], sent: list[dict[str, object]]
) -> None:
    loop, db = runner
    columns = [c for c in Things.__table__.columns.values() if c.attr != "id"]

    async def scenario() -> None:
        [owner] = await db.insert(Owners).values({}).returning()
        full = [{c.attr: row.get(c.attr) for c in columns} | {"owner_id": owner.id} for row in sent]
        assert await db.copy_into(Things, full) == len(full)
        got = (
            await db.select().from_(Things).where(eq(Things.owner_id, owner.id)).order_by(Things.id)
        )
        for values, row in zip(sent, got, strict=True):
            check(values, row, "copy_into")
        await db.delete(Owners).where(eq(Owners.id, owner.id))

    loop.run(scenario())


# -- copy_to ------------------------------------------------------------------------


async def test_copy_to_exports(db: Database, tmp_path: Path) -> None:
    await db.copy_into(Rows, [{"n": 1, "label": 'a,"b"', "doc": {"k": 1}}])
    await db.copy_into(Rows, rows(3, start=2))
    query = db.select(Rows.n, Rows.label).from_(Rows).where(eq(Rows.label, 'a,"b"'))

    buffer = io.BytesIO()
    assert await db.copy_to(query, buffer, header=True) == 1
    assert buffer.getvalue() == b'n,label\n1,"a,""b"""\n'

    path = tmp_path / "rows.csv"
    assert await db.copy_to(db.select().from_(Rows).order_by(Rows.n), str(path)) == 4
    assert path.read_text().splitlines()[0] == '1,1,"a,""b""",,"{""k"": 1}"'

    chunks: list[bytes] = []

    async def write(chunk: bytes) -> None:
        chunks.append(chunk)

    exported = await db.copy_to(db.query(Rows).find_many(), write, format="text")
    assert exported == 4 and b"".join(chunks).count(b"\n") == 4
    assert await db.copy_to(sql("select 1 as one"), write, format="binary") == 1


async def test_copy_to_values_with_quotes_and_dollars(db: Database) -> None:
    query = sql("select {} as a, {}::float8 as b, '$1' as c", "it's $1 \\ x", 0.1)
    buffer = io.BytesIO()
    assert await db.copy_to(query, buffer) == 1
    assert buffer.getvalue() == b"it's $1 \\ x,0.1,$1\n"


async def test_copy_to_errors(db: Database, tmp_path: Path) -> None:
    with pytest.raises(DatabaseError, match="DivisionByZero"):
        await db.copy_to(sql("select 1 / 0"), io.BytesIO())
    with pytest.raises(QueryError, match="placeholders"):
        await db.copy_to(db.select().from_(Rows).where(eq(Rows.n, placeholder("n"))), io.BytesIO())
    await db.copy_into(Rows, [{"n": 1, "label": "a"}])

    async def full(_: bytes) -> None:
        raise OSError(28, "No space left on device")

    # An output error is raised as it is, not as a lost connection.
    with pytest.raises(OSError) as caught:
        await db.copy_to(db.select().from_(Rows), full)
    assert type(caught.value) is OSError
    with pytest.raises(IsADirectoryError):
        await db.copy_to(db.select().from_(Rows), str(tmp_path))
    assert await db.copy_to(db.select().from_(Rows), str(tmp_path / "ok.csv")) == 1


async def test_copy_to_float_values_are_exact(pg_url: str) -> None:
    # The server quotes COPY's values; with extra_float_digits 0 it rounded 0.1 + 0.2 to 0.3.
    settings = {"extra_float_digits": "0"}
    async with await Database.connect(pg_url, server_settings=settings) as db:
        buffer = io.BytesIO()
        query = sql("select 1 as one where {}::float8 = 0.1::float8 + 0.2::float8", 0.1 + 0.2)
        assert await db.copy_to(query, buffer) == 1


async def test_copy_to_inlines_only_real_placeholders(db: Database) -> None:
    # "$1" inside quoted text and identifiers is not a parameter.
    query = sql("""select {} as a, '$1' as b, 'it''s $1' as c, 2 as "$1" """, "x")
    buffer = io.BytesIO()
    assert await db.copy_to(query, buffer) == 1
    assert buffer.getvalue() == b"x,$1,it's $1,2\n"


async def test_copy_to_leaves_dollar_n_inside_identifiers(db: Database) -> None:
    # F33: PostgreSQL allows "$" in an unquoted identifier; x$1 was replaced by the value.
    query = sql(
        'SELECT {}::text AS a, x$1 AS v, é$1 AS w FROM (SELECT 42 AS "x$1", 7 AS "é$1") s', "ff"
    )
    assert await db.execute(query) == [{"a": "ff", "v": 42, "w": 7}]
    buffer = io.BytesIO()
    assert await db.copy_to(query, buffer) == 1
    assert buffer.getvalue() == b"ff,42,7\n"


@pytest.mark.parametrize(
    "text",
    [
        "select {} /* /* nested */ $1 */",  # read as two comments by a simple scanner
        "select {} -- $1",
        "select {}, $q$ $1 $q$",
        "select {}, E'\\' $1'",  # a backslash: read differently with standard_conforming_strings
        "select {}, 'unclosed $1",
    ],
)
async def test_copy_to_refuses_sql_it_could_misread(db: Database, text: str) -> None:
    # Values are written into the SQL: only where PostgreSQL surely sees "$n" as a
    # parameter. Elsewhere a value could end a comment or a string and run as SQL.
    with pytest.raises(QueryError, match="without comments"):
        await db.copy_to(sql(text, "x */ select 1 --"), io.BytesIO())


async def test_copy_to_raw_sql_does_not_leak_settings(pg_url: str) -> None:
    # B06: a raw query exported with COPY ran set_config(..., false) on a pooled connection;
    # copy_to() never marked it for a reset, so the next user kept the setting.
    async with await Database.connect(pg_url, pool_size=1, reset_connections="auto") as db:
        query = sql("select set_config('application_name', 'copy_leak', false) as v")
        assert await db.copy_to(query, io.BytesIO()) == 1
        [row] = await db.execute(sql("show application_name"))
        assert row["application_name"] != "copy_leak"


async def test_copy_into_runs_python_defaults_once_per_row(
    db: Database, driver: PostgresDriver
) -> None:
    # B08: the first row was prepared once to find the columns and again to send it: a
    # counter default stored [2, 3] for two rows, not [1, 2]. The INSERT fallback too.
    import itertools

    counter = itertools.count(1)

    class Counted(Table, name="copy_counted"):
        id = serial().primary_key()
        n = integer().not_null().default_fn(lambda: next(counter))

    class CountedRange(Table, name="copy_counted_range"):
        id = serial().primary_key()
        n = integer().not_null().default_fn(lambda: next(counter))
        span = custom("int4range")

    async with driver.acquire() as conn:
        await conn.execute(
            "DROP TABLE IF EXISTS copy_counted, copy_counted_range;"
            " CREATE TABLE copy_counted (id serial PRIMARY KEY, n int NOT NULL);"
            " CREATE TABLE copy_counted_range (id serial PRIMARY KEY, n int NOT NULL,"
            " span int4range)",
            [],
        )
    try:
        assert await db.copy_into(Counted, [{}, {}]) == 2
        assert await db.select(Counted.n).from_(Counted).order_by(Counted.n) == [(1,), (2,)]
        assert await db.copy_into(CountedRange, [{}, {}]) == 2  # the INSERT fallback
        got = await db.select(CountedRange.n).from_(CountedRange).order_by(CountedRange.n)
        assert got == [(3,), (4,)]
    finally:
        async with driver.acquire() as conn:
            await conn.execute("DROP TABLE copy_counted, copy_counted_range", [])


@pytest.mark.parametrize("error", [FileNotFoundError("data.csv"), ValueError("bad line 7")])
async def test_copy_into_raises_the_rows_own_error(db: Database, error: Exception) -> None:
    # G01: an OSError from the caller's rows looked like a lost connection and expired the
    # pool; a ValueError became "a COPY value ... cannot be encoded (value hidden)".
    def failing() -> Iterator[dict[str, object]]:
        yield from rows(3)
        raise error

    await db.copy_into(Rows, rows(1, start=10))
    await asyncio.gather(*(db.execute(sql("SELECT pg_sleep(0.05)")) for _ in range(3)))
    assert db.pool_stats().idle == 3
    with pytest.raises(type(error)) as raised:
        await db.copy_into(Rows, failing())
    assert raised.value is error
    # Only the cancelled COPY's own connection is replaced; the others stay pooled.
    assert db.pool_stats().idle == 2 and await count(db) == 1


class PartWriter(io.BytesIO):
    """An unbuffered file: a write can take only a part."""

    def write(self, data: Buffer, /) -> int:
        return super().write(bytes(data)[:7])


async def test_copy_to_an_output_that_writes_a_part(db: Database) -> None:
    out = PartWriter()
    await db.copy_to(sql("SELECT repeat('x', 20) AS a FROM generate_series(1, 3)"), out)
    assert out.getvalue().count(b"x" * 20 + b"\n") == 3


class Documents(Table, name="copy_documents"):
    items = array(jsonb())


async def test_a_value_that_is_no_json_in_an_array(db: Database) -> None:
    await db.execute(sql("DROP TABLE IF EXISTS copy_documents"))
    await db.execute(sql("CREATE TABLE copy_documents (items jsonb[])"))
    bad: list[dict[str, object]] = [{"items": [{1, 2}]}]
    with pytest.raises(QueryError, match="jsonb array: Object of type set"):  # was a TypeError
        await db.copy_into(Documents, bad)
    with pytest.raises(QueryError, match="jsonb array: Object of type set"):
        await db.insert_many(Documents, bad)
    await db.execute(sql("DROP TABLE copy_documents"))
