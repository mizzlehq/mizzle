"""Random values of each MySQL column type: what is written is what is read, by ``returning()``,
a select, a stream, a relation (through JSON) and a filter."""

import asyncio
import datetime as dt
import math
import os
import uuid
from collections.abc import Generator
from decimal import Decimal
from typing import cast

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from mizzle import Database, eq
from mizzle.mysql import create_all
from tests.integration.test_fuzz_types import json_values, no_nul, nullable
from tests.integration.test_mysql import Every, Mood, cast_column

all_text = st.text(st.characters(exclude_categories=["Cs"]))
moments = st.datetimes(dt.datetime(1970, 1, 2), dt.datetime(2038, 1, 18))
offsets = st.integers(-15 * 3600, 15 * 3600).map(lambda s: dt.timezone(dt.timedelta(seconds=s)))
VALUES: dict[str, st.SearchStrategy[object]] = {
    "small": st.integers(-(2**15), 2**15 - 1),
    "big": st.integers(-(2**63), 2**63 - 1),
    "flag": st.booleans(),
    "real": st.floats(allow_nan=False, allow_infinity=False),
    "money": st.decimals(-(10**19), 10**19, places=10),
    "name": st.text(no_nul, max_size=50),
    "code": st.text(no_nul, max_size=3).map(lambda s: s.rstrip(" ")),  # char drops them
    "body": all_text,
    "raw": st.binary(),
    "short": st.binary(max_size=10),
    "day": st.dates(),
    "clock": st.times(),
    "at": st.datetimes(),
    "moment": st.builds(
        lambda at, zone: at.replace(tzinfo=dt.UTC).astimezone(zone), moments, offsets
    ),
    "doc": json_values,
    "mood": st.sampled_from(Mood),
    "year": st.integers(1901, 2155),
    "every_id": st.uuids(),
}
rows = st.fixed_dictionaries({}, optional={k: nullable(v) for k, v in VALUES.items()})


def near(value: object, read: object) -> bool:
    """MySQL can change the last digit of a float when it reads JSON text."""
    if isinstance(value, dict) and isinstance(read, dict):
        same = cast(dict[str, object], value).keys() == cast(dict[str, object], read).keys()
        return same and all(near(v, read[k]) for k, v in cast(dict[str, object], value).items())
    if isinstance(value, list) and isinstance(read, list):
        pairs = zip(cast(list[object], value), cast(list[object], read), strict=True)
        return all(near(a, b) for a, b in pairs)
    if isinstance(value, float) and isinstance(read, float):
        return math.isclose(value, read, rel_tol=1e-15, abs_tol=1e-307)
    return value == read


@pytest.fixture(scope="module")
def runner() -> Generator[tuple[asyncio.Runner, Database]]:
    url = os.environ.get("MIZZLE_TEST_MYSQL_URL")
    if not url:
        pytest.skip("set MIZZLE_TEST_MYSQL_URL to run the MySQL tests")
    with asyncio.Runner() as loop:
        db = loop.run(Database.connect(url, schema=[Every], pool_size=2))

        async def drop() -> None:
            async with db.driver.acquire() as conn:
                await conn.execute("DROP TABLE IF EXISTS my_every", [])

        loop.run(drop())
        loop.run(create_all(db))
        yield loop, db
        loop.run(drop())
        loop.run(db.close())


@settings(
    max_examples=int(os.environ.get("MIZZLE_FUZZ_EXAMPLES", "100")),
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@example(sent=[{"real": -0.0, "doc": -0.0, "day": dt.date.min, "at": dt.datetime.min}])
@example(sent=[{"doc": 2**63, "money": Decimal("-0.0000000001"), "at": dt.datetime.max}])
@example(sent=[{"doc": {"": [None]}, "body": "", "raw": b"", "clock": dt.time.max}])
@example(sent=[{"doc": 5.960464477539063e-08}])  # MySQL changes its last digit
@given(sent=st.lists(rows, min_size=1, max_size=4))
def test_values_read_back(
    runner: tuple[asyncio.Runner, Database], sent: list[dict[str, object]]
) -> None:
    loop, db = runner

    def check(want: dict[str, object], got: object, how: str) -> None:
        for name in VALUES:
            value, read = want.get(name), getattr(got, name)
            assert type(read) is type(value), (how, name)
            assert read == value or (name == "doc" and near(value, read)), (how, name)
            if isinstance(value, float):
                assert math.copysign(1, cast(float, read)) == math.copysign(1, value), (how, name)

    async def scenario() -> None:
        await db.delete(Every).all_rows()
        ids = [uuid.uuid4() for _ in sent]
        whole = [{**row, "id": key} for row, key in zip(sent, ids, strict=True)]
        made = await db.insert(Every).values(whole).returning()
        for key, want, got in zip(ids, whole, made, strict=True):
            check(want, got, "returning")
            [read] = await db.select().from_(Every).where(eq(Every.id, key))
            check(want, read, "select")
            async for read in db.select().from_(Every).where(eq(Every.id, key)).stream():
                check(want, read, "stream")
            child = await db.insert(Every).values(every_id=key).returning()
            [loaded] = await db.query(Every).find_many(
                where=eq(Every.id, child[0].id), with_={"copy": True}
            )
            check(want, loaded.copy, "relation")
            for name in ("small", "big", "flag", "real", "money", "day", "clock", "at", "moment"):
                if (value := want.get(name)) is None:
                    continue
                same = eq(cast_column(Every.__table__.columns[name]), value)
                found = await db.select().from_(Every).where(same)
                assert key in [r.id for r in found], (name, value)

    loop.run(scenario())
