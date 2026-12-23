"""mizzle on a real MySQL server. Set MIZZLE_TEST_MYSQL_URL to run."""

from __future__ import annotations

import datetime as dt
import enum
import os
import uuid
from collections.abc import AsyncGenerator
from decimal import Decimal

import pytest

from mizzle import (
    CheckViolation,
    Column,
    Constraint,
    Database,
    DatabaseError,
    ForeignKeyViolation,
    QueryError,
    SchemaError,
    Table,
    UniqueViolation,
    alias,
    and_,
    array_agg,
    avg,
    between,
    case_,
    cast,
    check,
    coalesce,
    concat,
    contains,
    count,
    date_trunc,
    desc,
    eq,
    excluded,
    exists,
    extract,
    get_field,
    get_field_text,
    get_path,
    get_path_text,
    greatest,
    gt,
    has_all_keys,
    has_any_key,
    has_key,
    ilike,
    in_,
    index,
    is_distinct_from,
    json_agg,
    jsonb_build_array,
    jsonb_build_object,
    left,
    like,
    lower,
    lpad,
    many,
    max_,
    not_in,
    not_like,
    now,
    nullif,
    one,
    pg,
    placeholder,
    primary_key,
    regexp_replace,
    right,
    row_number,
    rpad,
    split_part,
    sql,
    starts_with,
    stddev,
    string_agg,
    strpos,
    sum_,
    unique,
)
from mizzle import mysql as my

pytestmark = pytest.mark.skipif(
    not os.environ.get("MIZZLE_TEST_MYSQL_URL"), reason="set MIZZLE_TEST_MYSQL_URL"
)


class Mood(enum.Enum):
    HAPPY = "happy"
    SAD = "it's \\ sad"


class Users(Table, name="my_users"):
    id = my.serial().primary_key()
    email = my.varchar(100).not_null().unique()
    age = my.integer()
    balance = my.numeric(12, 2).not_null().default(Decimal("0"))
    active = my.boolean().not_null().default(True)
    created_at = my.timestamp(tz=True).not_null().default(now())

    posts = many(lambda: Posts)


class Posts(Table, name="my_posts"):
    id = my.bigserial().primary_key()
    author_id = my.integer().not_null().references(lambda: Users.id, on_delete="cascade")
    title = my.text().not_null().default("un'titled \\")
    meta = my.json[dict[str, object]]()
    score = my.double_precision()

    author = one(lambda: Users, fields=lambda: [Posts.author_id], references=lambda: [Users.id])


class Every(Table, name="my_every"):
    id = my.uuid().primary_key().default_fn(uuid.uuid4)
    small = my.smallint()
    big = my.bigint()
    flag = my.boolean()
    real = my.double_precision()
    money = my.numeric(30, 10)
    name = my.varchar(50)
    code = my.char(3)
    body = my.longtext()
    raw = my.longblob()
    short = my.varbinary(10)
    day = my.date()
    clock = my.time()
    at = my.timestamp()
    moment = my.timestamp(tz=True)
    doc = my.json[object]()
    mood = my.mysql_enum(Mood)
    year = my.custom("year")
    every_id = my.uuid()

    copies = many(lambda: Every, relation_name="copy")
    copy = one(
        lambda: Every,
        fields=lambda: [Every.every_id],
        references=lambda: [Every.id],
        relation_name="copy",
    )


class Members(Table, name="my_members"):
    team = my.varchar(20).primary_key()
    n = my.integer().not_null()


TABLES = [Users, Posts, Every, Members]


@pytest.fixture
async def db() -> AsyncGenerator[Database]:
    url = os.environ["MIZZLE_TEST_MYSQL_URL"]
    async with await Database.connect(url, schema=TABLES) as database:
        names = ", ".join(t.__table__.name for t in TABLES)
        await database.execute(sql(f"DROP TABLE IF EXISTS {names}"))
        await my.create_all(database)
        await my.create_all(database)  # leaves what is there alone
        yield database


@pytest.fixture
async def people(db: Database) -> Database:
    people = [
        {"email": "ann@x", "age": 30, "balance": Decimal("10.50")},
        {"email": "bob@x", "age": 20, "active": False},
        {"email": "cat@x"},
    ]
    ann, bob, _ = await db.insert(Users).values(people).returning()
    posts = [
        {"author_id": ann.id, "title": "b", "meta": {"n": 1, "tags": ["x", "y"]}, "score": 1.5},
        {"author_id": ann.id, "title": "a", "meta": {"n": 2.0, "none": None}},
        {"author_id": bob.id, "title": "c", "score": 0.1},
    ]
    assert await db.insert(Posts).values(posts) == 3
    return db


VALUES: dict[str, object] = {
    "small": -(2**15),
    "big": 2**63 - 1,
    "flag": True,
    "real": 0.1 + 0.2,
    "money": Decimal("12345678901234567890.0123456789"),
    "name": 'it\'s \\ "é" 😀',
    "code": "ab",
    "body": "x" * 100_000,
    "raw": bytes(range(256)) * 300,
    "short": b"\x00\xff",
    "day": dt.date(2024, 2, 29),
    "clock": dt.time(23, 59, 59, 123456),
    "at": dt.datetime(1, 1, 1, 2, 3, 4, 5).replace(year=1234),
    "moment": dt.datetime(2024, 1, 2, 3, 4, 5, 6, tzinfo=dt.UTC),
    "doc": {"a": [1, 2.5, None, True, "é"], "b": {}},
    "mood": Mood.SAD,
    "year": 2024,
    "every_id": uuid.UUID(int=5),
}


def cast_column(column: object) -> Column[object]:
    assert isinstance(column, Column)
    return column


async def test_every_type_reads_back(db: Database) -> None:
    [row] = await db.insert(Every).values(VALUES).returning()
    [empty] = await db.insert(Every).values({}).returning()
    [again] = await db.select().from_(Every).where(eq(Every.id, row.id))
    for name, value in VALUES.items():
        for got in (getattr(row, name), getattr(again, name)):
            assert (type(got), got) == (type(value), value), name
        assert getattr(empty, name) is None
        if name in ("body", "raw", "doc"):
            continue
        # Next to a value, and in a list.
        column = cast_column(Every.__table__.columns[name])
        assert await db.select(count()).from_(Every).where(eq(column, value)) == [(1,)], name
        assert await db.select(count()).from_(Every).where(in_(column, [value])) == [(1,)], name


async def test_values_mysql_cannot_hold(db: Database) -> None:
    for values in (
        {"real": float("nan")},
        {"money": Decimal("Infinity")},
        {"at": dt.datetime(2024, 1, 1, tzinfo=dt.UTC)},
        {"moment": dt.datetime(2024, 1, 1)},
        {"doc": {"a": float("inf")}},
    ):
        with pytest.raises(QueryError):
            await db.insert(Every).values(values)
    with pytest.raises(DatabaseError, match="too long"):
        await db.insert(Every).values(name="x" * 51)


async def test_defaults_and_returning(db: Database) -> None:
    [post_author] = await db.insert(Users).values(email="a").returning()
    assert post_author.balance == 0
    assert post_author.active is True
    assert abs(post_author.created_at - dt.datetime.now(dt.UTC)) < dt.timedelta(minutes=5)
    [post] = await db.insert(Posts).values(author_id=post_author.id).returning()
    assert post.title == "un'titled \\"
    rows = await db.insert(Users).values([{"email": f"u{i}"} for i in range(50)]).returning()
    assert [r.email for r in rows] == [f"u{i}" for i in range(50)]
    assert [r.id for r in rows] == list(range(rows[0].id, rows[0].id + 50))
    # Given ids, not in order, and a projection.
    values = [{"id": i, "email": f"v{i}"} for i in (900, 700, 800)]
    query = db.insert(Users).values(values)
    assert await query.returning(Users.id, Users.email) == [(v["id"], v["email"]) for v in values]
    query = db.insert(Members).values([{"team": "b", "n": 1}, {"team": "a", "n": 2}])
    assert await query.returning({"t": Members.team, "m": Members.n}) == [
        {"t": "b", "m": 1},
        {"t": "a", "m": 2},
    ]
    many_ = await db.insert_many(Users, ({"email": f"w{i}"} for i in range(2500)), returning=True)
    assert [r.email for r in many_] == [f"w{i}" for i in range(2500)]
    assert await db.insert_many(Users, [{"email": "q1"}, {"email": "q2", "age": 5}]) == 2
    prepared = db.insert(Users).values(email=placeholder("e")).returning(Users.email)
    ready = prepared.prepare()
    assert [await ready.execute(e=e) for e in ("p1", "p2")] == [[("p1",)], [("p2",)]]


async def test_returning_that_mysql_cannot_do(db: Database) -> None:
    mixed = db.insert(Users).values([{"email": "a"}, {"id": 5, "email": "b"}])
    for query in (
        mixed.returning(),
        db.update(Users).set(age=1).all_rows().returning(),
        db.delete(Users).all_rows().returning(),
        db.insert(Members).values(team="a", n=1).on_duplicate_key_update({"n": 1}).returning(),
    ):
        with pytest.raises(QueryError, match="returning"):
            await query
    assert await db.select(count()).from_(Users) == [(0,)]


async def test_upserts(db: Database) -> None:
    async def upsert(*teams: tuple[str, int]) -> None:
        rows = [{"team": team, "n": n} for team, n in teams]
        insert = db.insert(Members).values(rows)
        await insert.on_duplicate_key_update({"n": excluded(Members.n) + Members.n})

    await upsert(("a", 1), ("b", 2))
    await upsert(("a", 10), ("c", 3))
    query = db.select(Members.team, Members.n).from_(Members).order_by(Members.team)
    assert await query == [("a", 11), ("b", 2), ("c", 3)]
    source = db.select(Members.team, Members.n * 2).from_(Members).where(eq(Members.team, "b"))
    insert = db.insert(Members).from_select([Members.team, Members.n], source)
    await insert.on_duplicate_key_update({"n": excluded(Members.n)})
    assert await query == [("a", 11), ("b", 4), ("c", 3)]
    # excluded() of a column that the insert leaves out is its default.
    user = db.insert(Users).values(email="a", age=5)
    set_ = {"balance": excluded(Users.balance) + 1, "age": excluded(Users.id)}
    await user.on_duplicate_key_update(set_)
    await user.on_duplicate_key_update({"balance": excluded(Users.balance) + 1})
    assert await db.select(Users.age, Users.balance).from_(Users) == [(5, 1)]
    with pytest.raises(QueryError, match=r"excluded\(Users.age\)"):
        some = db.select(Users.email).from_(Users)
        insert = db.insert(Users).from_select([Users.email], some)
        await insert.on_duplicate_key_update({"age": excluded(Users.age)})
    copies = [{"team": "a", "n": 1}, {"team": "z", "n": 26}]
    assert await db.insert(Members).values(copies[1]) == 1
    with pytest.raises(QueryError, match="on_duplicate_key_update"):
        await db.insert(Members).values(copies).on_conflict_do_nothing()


async def test_selects(people: Database) -> None:
    db = people
    names = db.select(Users.email).from_(Users)
    assert await names.where(and_(gt(Users.age, 10), Users.active)) == [("ann@x",)]
    # NULLs sort first, unless asked otherwise.
    assert [e for (e,) in await names.order_by(Users.age)] == ["cat@x", "bob@x", "ann@x"]
    last = desc(Users.age, nulls="first")
    assert [e for (e,) in await names.order_by(last)] == ["cat@x", "ann@x", "bob@x"]
    assert [e for (e,) in await names.order_by(Users.id).offset(1)] == ["bob@x", "cat@x"]
    assert await names.where(is_distinct_from(Users.age, 20)).order_by(Users.id) == [
        ("ann@x",),
        ("cat@x",),
    ]
    assert await names.where(like(Users.email, "b%")) == [("bob@x",)]
    assert await names.where(ilike(Users.email, "BO%")) == [("bob@x",)]
    # The collation of the column decides: by default "ANN@X" is "ann@x".
    assert await names.where(eq(Users.email, "ANN@X")) == [("ann@x",)]
    assert await names.where(in_(Users.id, [])) == []
    first = db.select(Users.id).from_(Users).order_by(Users.id).limit(1)
    assert await names.where(in_(Users.id, first)) == [("ann@x",)]
    other = alias(Users, "other")
    pairs = db.select(Users.email, other.email).from_(Users).join(other, gt(Users.age, other.age))
    assert await pairs == [("ann@x", "bob@x")]
    seconds = db.select(Users.email).from_(Users).where(eq(Users.age, 20))
    both = names.where(eq(Users.age, 30)).union(seconds).order_by(desc(Users.email))
    assert await both.limit(5) == [("bob@x",), ("ann@x",)]


async def test_a_list_placeholder(people: Database) -> None:
    query = people.select(Users.email).from_(Users).order_by(Users.id)
    some = query.where(and_(gt(Users.id, 0), in_(Users.email, placeholder("e")))).prepare()
    assert await some.execute(e=["ANN@x", "cat@x", "no"]) == [("ann@x",), ("cat@x",)]
    assert await some.execute(e=["bob@x"]) == [("bob@x",)]
    assert await some.execute(e=[]) == []
    rest = query.where(and_(not_in(Users.id, placeholder("i")), gt(Users.id, placeholder("m"))))
    prepared = rest.prepare()
    assert len(await prepared.execute(i=[], m=0)) == 3
    assert len(await prepared.execute(i=[2**30, -5], m=0)) == 3
    with pytest.raises(QueryError):
        await prepared.execute(i=5, m=0)


async def test_expressions(people: Database) -> None:
    db = people
    age = Users.age
    [row] = (
        await db.select(
            {
                "divided": age / 7,
                "exact": Users.balance / 3,
                "name": concat(Users.email, "-", age),
                "biggest": greatest(age, 5, 31),
                "case": case_().when(gt(age, 25), "old").else_("young"),
                "text": cast(Users.active, my.text()),
                "year": extract("year", Users.created_at),
                "month": date_trunc("month", Users.created_at),
                "later": Users.created_at + dt.timedelta(days=1, microseconds=5),
                "since": now() - Users.created_at,
                "missing": coalesce(age, 0),
                "at": Users.created_at,
            }
        )
        .from_(Users)
        .where(eq(age, 30))
    )
    at = row["at"]
    assert isinstance(at, dt.datetime)
    assert row["divided"] == 4
    assert row["exact"] == Decimal("3.5")
    assert row["name"] == "ann@x-30"
    assert row["biggest"] == 31
    assert row["case"] == "old"
    assert row["text"] == "true"
    assert row["year"] == at.year
    assert row["month"] == at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    assert row["later"] == at + dt.timedelta(days=1, microseconds=5)
    assert isinstance(row["since"], dt.timedelta)
    assert row["missing"] == 30


async def test_aggregates(people: Database) -> None:
    db = people
    [row] = await db.select(
        count(),
        count(Users.age),
        sum_(Users.age),
        avg(Users.age),
        max_(Users.balance),
        count().filter(gt(Users.age, 25)),
        sum_(Users.age).filter(gt(Users.age, 25)),
        string_agg(Users.email, ", "),
    ).from_(Users)
    assert row == (3, 2, 50, Decimal(25), Decimal("10.50"), 1, 30, "ann@x, bob@x, cat@x")
    # An expression with values, both selected and grouped by.
    group = case_().when(gt(Users.age, 25), "it's \\ old").else_("young")
    query = db.select(group, count()).from_(Users).group_by(group).order_by(group)
    assert await query == [("it's \\ old", 1), ("young", 2)]
    rank = row_number().over(order_by=Users.id)
    total = sum_(Users.age).over(order_by=Users.id)
    ranked = db.select(Users.email, rank, total).from_(Users).order_by(Users.id).limit(2)
    assert await ranked == [("ann@x", 1, 30), ("bob@x", 2, 50)]


async def test_json(people: Database) -> None:
    db = people
    query = db.select(Posts.title).from_(Posts).order_by(Posts.title)
    assert await query.where(eq(Posts.meta, {"tags": ["x", "y"], "n": 1.0})) == [("b",)]
    assert await query.where(in_(Posts.meta, [{"n": 2, "none": None}, {}])) == [("a",)]
    assert await query.where(eq(get_field(Posts.meta, "n"), 2)) == [("a",)]
    assert await query.where(gt(get_field(Posts.meta, "n"), 1)) == [("a",)]
    assert await query.where(contains(Posts.meta, {"tags": ["y"]})) == [("b",)]
    assert await query.where(has_key(Posts.meta, "none")) == [("a",)]
    assert await query.where(has_any_key(Posts.meta, ["tags", "none"])) == [("a",), ("b",)]
    assert await query.where(has_all_keys(Posts.meta, ["tags", "none"])) == []
    fields = db.select(
        get_field(Posts.meta, "tags"),
        get_path(Posts.meta, ["tags", "1"]),
        get_path_text(Posts.meta, ["tags", "-1"]),
        get_field_text(Posts.meta, "n"),
        get_field_text(Posts.meta, "none"),
        get_field_text(Posts.meta, "0"),
    ).from_(Posts)
    assert await fields.where(eq(Posts.title, "b")) == [(["x", "y"], "y", "y", "1", None, None)]
    odd = {'a"b': 1, "c.d": 2, "é \\ $[0]": 3, "0": 4}
    await db.update(Posts).set(meta=odd).where(eq(Posts.title, "a"))
    for key, value in odd.items():
        got = db.select(get_field(Posts.meta, key), get_path(Posts.meta, [key])).from_(Posts)
        assert await got.where(eq(Posts.title, "a")) == [(value, value)], key


async def test_updates_and_deletes(people: Database) -> None:
    db = people
    # Each value reads the old row.
    changed = {"age": Users.id * 100, "balance": cast(Users.age, my.numeric(12, 2))}
    assert await db.update(Users).set(changed).where(eq(Users.email, "ann@x")) == 1
    [ann] = await db.select().from_(Users).where(eq(Users.email, "ann@x"))
    assert (ann.age, ann.balance) == (ann.id * 100, 30)
    assert await db.update(Users).set(age=ann.age).where(eq(Users.id, ann.id)) == 1  # the same
    swap = {"title": concat(Posts.author_id), "author_id": cast(Posts.title, my.integer())}
    with pytest.raises(QueryError, match="one by one"):
        await db.update(Posts).set(swap).all_rows()
    joined = db.update(Posts).set(title=Users.email).from_(Users)
    assert await joined.where(and_(eq(Posts.author_id, Users.id), eq(Posts.title, "c"))) == 1
    assert (await db.select(Posts.title).from_(Posts).where(eq(Posts.title, "bob@x"))) != []
    # A subquery on the table itself.
    oldest = db.select(max_(Users.id)).from_(Users)
    assert await db.delete(Users).where(in_(Users.id, oldest)) == 1
    other = alias(Users, "other")
    younger = db.select(other.id).from_(other).where(gt(other.id, Users.id))
    assert await db.delete(Users).where(exists(younger)) == 1
    using = db.delete(Posts).using(Users).where(eq(Posts.author_id, Users.id))
    assert await using == 1
    top = db.with_(cte := db.select(Users.id).from_(Users).cte("top"))
    left = top.delete(Users).where(in_(Users.id, db.select(cte.c("id", int)).from_(cte)))
    assert await left == 1


async def test_streams_and_transactions(people: Database) -> None:
    db = people
    query = db.select(Users.email).from_(Users).where(gt(Users.id, 0)).order_by(Users.id)
    assert [e async for (e,) in query.stream(2)] == ["ann@x", "bob@x", "cat@x"]
    with pytest.raises(ZeroDivisionError):
        async with db.transaction("serializable") as tx:
            await tx.insert(Users).values(email="gone").returning()
            raise ZeroDivisionError
    assert await db.select(count()).from_(Users) == [(3,)]
    assert await db.explain(query)
    assert await db.explain(query, analyze=True)
    with pytest.raises(QueryError, match="MySQL does not support NOTIFY"):
        await db.notify("x")


async def test_relations(people: Database) -> None:
    db = people
    users = await db.query(Users).find_many(
        order_by=Users.id,
        with_={"posts": {"order_by": Posts.title, "with_": {"author": True}}},
    )
    assert [[p.title for p in u.posts] for u in users] == [["a", "b"], ["c"], []]
    a, b = users[0].posts
    assert (b.meta, b.score) == ({"n": 1, "tags": ["x", "y"]}, 1.5)
    assert (a.meta, a.score) == ({"n": 2.0, "none": None}, None)
    author = a.author
    assert author is not None
    [ann] = await db.select().from_(Users).where(eq(Users.email, "ann@x"))
    assert vars(author) == vars(ann)
    [ann] = await db.query(Users).find_many(
        where=eq(Users.email, "ann@x"),
        with_={"posts": {"order_by": desc(Posts.title), "limit": 1, "where": gt(Posts.id, 0)}},
    )
    assert [p.title for p in ann.posts] == ["b"]
    # GROUP_CONCAT() ignored the keys after one that is the same for all rows.
    [ann, *_] = await db.query(Users).find_many(
        order_by=Users.id, with_={"posts": {"order_by": desc(Posts.id, nulls="last")}}
    )
    assert [p.title for p in ann.posts] == ["a", "b"]
    [ann, *_] = await db.query(Users).find_many(
        order_by=Users.id, with_={"posts": {"order_by": Posts.title, "offset": 1}}
    )
    assert [p.title for p in ann.posts] == ["b"]


async def test_every_type_in_a_relation(db: Database) -> None:
    [row] = await db.insert(Every).values(VALUES | {"id": uuid.UUID(int=5)}).returning()
    [again] = await db.query(Every).find_many(with_={"copies": True, "copy": True})
    for name, value in VALUES.items():
        for got in (getattr(again.copies[0], name), getattr(again.copy, name)):
            assert (type(got), got) == (type(value), value), name
    assert row.id == again.copies[0].id


async def test_a_value_of_another_type_is_refused(people: Database) -> None:
    """MySQL turned "ann@x" into the number 0, so ``eq(Users.email, 0)`` matched every row."""
    db = people
    email = cast_column(Users.email)
    wrong: list[tuple[Column[object], object]] = [
        (email, 0),
        (email, b"ann@x"),
        (cast_column(Users.id), "ann"),
        (cast_column(Users.active), 1),
        (cast_column(Users.balance), "x"),
        (cast_column(Users.created_at), "2024-01-01"),
    ]
    for column, value in wrong:
        query = db.select(Users.id).from_(Users)
        for bad in (eq(column, value), in_(column, [value]), between(column, value, value)):
            with pytest.raises(QueryError, match="expects"):
                await query.where(bad)
        with pytest.raises(QueryError, match="expects"):
            await query.where(eq(column, placeholder("v"))).prepare().execute(v=value)
        with pytest.raises(QueryError, match="expects"):
            await query.where(in_(column, placeholder("v"))).prepare().execute(v=[value])
    number = cast_column(Users.id)
    ids = db.select(number).from_(Users)
    text = cast_column(Users.email)
    for condition in (
        eq(email, number),
        in_(email, ids),
        eq(nullif(text, ""), 0),
        gt(text, number),
    ):
        with pytest.raises(QueryError, match=r"cannot compare|expects"):
            await db.select(Users.id).from_(Users).where(condition)


async def test_functions_agree_with_the_other_databases(people: Database) -> None:
    db = people
    email = Users.email
    query = db.select(
        left(email, -2),
        right(email, -2),
        lpad(email, 7, "xy"),
        lpad(email, -1),
        rpad(email, 3, ""),
        regexp_replace(email, "[AN]", r"<\&$>", flags="i"),
        regexp_replace(email, "(n)", r"\1\1", flags="g"),
        strpos(email, "N"),
        starts_with(email, "ann"),
        jsonb_build_object("a", Users.active, "b", [1, None], "c", email),
        jsonb_build_array(Users.age, Users.active, None),
    ).from_(Users)
    assert await query.where(eq(email, "ann@x")) == [
        (
            *("ann", "n@x", "xyann@x", "", "ann", "<a$>nn@x", "annnn@x", 2, True),
            *({"a": True, "b": [1, None], "c": "ann@x"}, [30, True, None]),
        )
    ]
    [(every, some, spread)] = await db.select(
        json_agg(Users.active),
        json_agg(Users.age).filter(gt(Users.age, 25)),
        stddev(Users.age),
    ).from_(Users)
    assert (every, some) == ([True, False, True], [30])
    assert isinstance(spread, Decimal)
    assert round(spread, 9) == Decimal("7.071067812")
    for missing in (split_part(email, "@", 1), array_agg(Users.id)):
        with pytest.raises(QueryError, match="MySQL does not support"):
            await db.select(missing).from_(Users)


class Teams(Table, name="my_teams"):
    id = my.integer().primary_key()
    lead_id = my.integer().references(lambda: Workers.id, on_delete="set null")
    name = my.varchar(30).not_null().default("it's \\ 100%").comment("the team's \\ name")
    note = my.text().default("a 'long' \\ note")
    data = my.json[dict[str, object]]().default({"a": ["it's", 1.5, True]})
    raw = my.blob().default(b"\x00'\\")
    price = my.numeric(8, 3).default(Decimal("-1.250"))
    ratio = my.double_precision().default(0.1)
    day = my.date().default(dt.date(2024, 2, 29))
    at = my.timestamp().default(dt.datetime(2024, 2, 29, 1, 2, 3, 4))
    seen = my.timestamp(tz=True).default(now())
    mood = my.mysql_enum(Mood).default(Mood.SAD)
    size = my.integer().not_null().default(sql("(1 + 2)"))
    twice = my.integer().generated_always_as(sql("`size` * 2"))

    @classmethod
    def config(cls) -> list[Constraint]:
        return [
            unique(cls.name, cls.day, name="my_teams_name"),
            index("my_teams_price").on(cls.price, cls.ratio),
            index("my_teams_lower").on(lower(cls.name)),
            check("my_teams_size", gt(cls.size, 0)),
            check("my_teams_text", not_like(cls.name, "%'\\\\%")),
        ]


class Workers(Table, name="my_workers"):
    id = my.integer().primary_key()
    team_id = my.integer().references(lambda: Teams.id, on_delete="cascade")
    boss_id = my.integer().references(lambda: Workers.id)


class Links(Table, name="my_links"):
    a = my.integer()
    b = my.varchar(5)
    n = my.integer()

    @classmethod
    def config(cls) -> list[Constraint]:
        return [primary_key(cls.a, cls.b)]


async def test_create_all(db: Database) -> None:
    async with await Database.connect(
        os.environ["MIZZLE_TEST_MYSQL_URL"], schema=[Workers, Teams, Links]
    ) as other:

        async def drop() -> None:
            async with other.driver.acquire() as conn:
                await conn.execute("SET foreign_key_checks = 0", [])
                await conn.execute("DROP TABLE IF EXISTS my_teams, my_workers, my_links", [])
                await conn.execute("SET foreign_key_checks = 1", [])

        await drop()
        try:
            await my.create_all(other)
            await my.create_all(other)
            await check_teams(other)
        finally:
            await drop()


async def check_teams(db: Database) -> None:
    [team] = await db.insert(Teams).values(id=1).returning()
    assert team.name == "it's \\ 100%"
    assert team.note == "a 'long' \\ note"
    assert team.data == {"a": ["it's", 1.5, True]}
    assert team.raw == b"\x00'\\"
    assert (team.price, team.ratio) == (Decimal("-1.250"), 0.1)
    assert (team.day, team.at) == (dt.date(2024, 2, 29), dt.datetime(2024, 2, 29, 1, 2, 3, 4))
    assert team.seen is not None
    assert (team.mood, team.size, team.twice) == (Mood.SAD, 3, 6)
    with pytest.raises(UniqueViolation) as caught:
        await db.insert(Teams).values(id=2)
    assert caught.value.constraint == "my_teams_name"
    with pytest.raises(CheckViolation, match="my_teams_size"):
        await db.insert(Teams).values(id=2, name="b", size=0)
    with pytest.raises(ForeignKeyViolation):
        await db.insert(Workers).values(id=1, team_id=9)
    await db.insert(Workers).values([{"id": 1, "team_id": 1}, {"id": 2, "boss_id": 1}])
    await db.update(Teams).set(lead_id=2).where(eq(Teams.id, 1))
    [link] = await db.insert(Links).values(a=1, b="x").returning()
    assert (link.a, link.b, link.n) == (1, "x", None)
    twice = [{"a": 2, "b": "x"}, {"a": 1, "b": "y"}]
    links = await db.insert(Links).values(twice).returning(Links.a, Links.b)
    assert links == [(2, "x"), (1, "y")]
    # The foreign key checks are on again.
    with pytest.raises(ForeignKeyViolation):
        await db.insert(Teams).values(id=5, name="c", lead_id=77)


async def test_tables_that_mysql_cannot_create(db: Database) -> None:
    class LongKey(Table, name="my_bad"):
        id = my.text().primary_key()

    class Partial(Table, name="my_bad"):
        id = my.integer().primary_key()

        @classmethod
        def config(cls) -> list[Constraint]:
            return [index("i").on(cls.id).where(gt(cls.id, 1))]

    class Arrays(Table, name="my_bad"):
        id = my.integer().primary_key()
        tags = pg.array(pg.text())

    class Elsewhere(Table, name="my_bad"):
        id = pg.uuid().primary_key()

    class Undecoded(Table, name="my_bad"):
        id = my.integer().primary_key()
        flag = pg.boolean()

    for table, words in (
        (LongKey, "varchar"),
        (Partial, "partial"),
        (Arrays, "mizzle.mysql"),
        (Elsewhere, "mizzle.mysql"),
        (Undecoded, "mizzle.mysql"),
    ):
        url = os.environ["MIZZLE_TEST_MYSQL_URL"]
        async with await Database.connect(url, schema=[table]) as other:
            with pytest.raises(SchemaError, match=words):
                await my.create_all(other)


class Pairs(Table, name="my_pairs"):
    id = my.serial().primary_key()
    a = my.integer()
    b = my.integer()
    odd = my.integer("a(b")


class ByTime(Table, name="my_by_time"):
    k = my.timestamp(precision=0).primary_key()


class ByNumber(Table, name="my_by_number"):
    k = my.numeric(10, 2).primary_key()


class ByBytes(Table, name="my_by_bytes"):
    k = my.binary(5).primary_key()


class ByChar(Table, name="my_by_char"):
    k = my.char(10).primary_key()


class Boxes(Table, name="my_boxes"):
    id = my.serial().primary_key()
    things = many(lambda: Things)


class Things(Table, name="my_things"):
    id = my.serial().primary_key()
    box_id = my.integer().references(lambda: Boxes.id)
    body = my.longtext()
    tiny = my.custom("tinyblob")
    bits = my.custom("bit(12)")
    exact = my.custom("decimal(20,10)")
    at = my.custom("datetime(3)")
    took = my.custom("time")
    single = my.custom("float")
    box = one(lambda: Boxes, fields=lambda: [Things.box_id], references=lambda: [Boxes.id])


@pytest.fixture
async def more() -> AsyncGenerator[Database]:
    tables = [Pairs, ByTime, ByNumber, ByBytes, ByChar, Boxes, Things]
    async with await Database.connect(os.environ["MIZZLE_TEST_MYSQL_URL"], schema=tables) as db:
        for table in reversed(tables):
            await db.execute(sql(f"DROP TABLE IF EXISTS {table.__table__.name}"))
        await my.create_all(db)
        yield db


async def test_raw_sql_in_an_update_reads_the_old_row(more: Database) -> None:
    [row] = await more.insert(Pairs).values(a=1).returning()
    for text in ("a + 1", "A + 1", "my_pairs.a + 1", "`A` + 1"):
        await more.update(Pairs).set(a=1, odd=0).where(eq(Pairs.id, row.id))
        await more.update(Pairs).set(a=100, b=sql(text)).where(eq(Pairs.id, row.id))
        assert await more.select(Pairs.a, Pairs.b).from_(Pairs) == [(100, 2)]


async def test_returning_finds_a_key_that_mysql_changed(more: Database) -> None:
    late = dt.datetime(2024, 1, 1, 1, 1, 1, 600_000)
    [time_] = await more.insert(ByTime).values(k=late).returning()
    assert time_.k == dt.datetime(2024, 1, 1, 1, 1, 2)
    numbers = [{"k": Decimal("1.005")}, {"k": Decimal(3)}]
    found = await more.insert(ByNumber).values(numbers).returning()
    assert [row.k for row in found] == [Decimal("1.01"), Decimal(3)]
    [bytes_] = await more.insert(ByBytes).values(k=b"abc").returning()
    assert bytes_.k == b"abc\0\0"
    [char_] = await more.insert(ByChar).values(k="abc  ").returning()
    assert char_.k == "abc"


async def test_returning_never_loses_a_row(more: Database) -> None:
    await more.execute(
        sql("CREATE TRIGGER my_up BEFORE INSERT ON my_by_char FOR EACH ROW SET NEW.k = 'other'")
    )
    with pytest.raises(DatabaseError, match="0 of the 1 new rows"):
        await more.insert(ByChar).values(k="abc").returning()
    assert await more.select(count()).from_(ByChar) == [(0,)]


async def test_custom_types_in_a_relation(more: Database) -> None:
    [box] = await more.insert(Boxes).values({}).returning()
    await more.insert(Things).values(
        box_id=box.id,
        tiny=b"\1\xff",
        bits=b"\0\5",
        exact=Decimal("1.5"),
        at=dt.datetime(2024, 1, 1, 1, 1, 1, 5000),
        took=dt.timedelta(hours=-30, seconds=-1),
        single=1.5,
    )
    [plain] = await more.select().from_(Things)
    [loaded] = await more.query(Boxes).find_many(with_={"things": True})
    [thing] = loaded.things
    for name in ("tiny", "bits", "exact", "at", "took", "single"):
        assert repr(getattr(thing, name)) == repr(getattr(plain, name)), name


async def test_large_rows_in_a_relation(more: Database) -> None:
    [box] = await more.insert(Boxes).values({}).returning()
    size = 300_000  # more than the sort buffer
    for _ in range(3):
        await more.insert(Things).values(box_id=box.id, body="x" * size)
    options = {"things": {"order_by": desc(Things.id), "limit": 2}}
    [loaded] = await more.query(Boxes).find_many(with_=options)
    assert [(t.id, len(t.body or "")) for t in loaded.things] == [(3, size), (2, size)]


async def test_a_relation_that_is_too_large_is_an_error(more: Database) -> None:
    # It was an empty list.
    [box] = await more.insert(Boxes).values({}).returning()
    [[packet]] = await more.select(sql("@@max_allowed_packet")).from_(Boxes)
    size = int(str(packet)) // 4
    for _ in range(5):
        await more.insert(Things).values(box_id=box.id, body=sql("REPEAT('x', {})", size))
    with pytest.raises(DatabaseError, match="max_allowed_packet"):
        await more.query(Boxes).find_many(with_={"things": True})
