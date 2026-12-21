from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any

import pydantic
import pytest
from asyncpg import Point, Range

from mizzle.core.errors import SchemaError
from mizzle.core.query.builder import QueryBuilder
from mizzle.core.schema.table import Table
from mizzle.core.schema.types import integer, numeric, text
from mizzle.dialects.postgres.types import array, custom, jsonb, point, serial
from mizzle.pydantic import insert_model, select_model, update_model
from tests.models import Posts, Role, Users
from tests.unit.conftest import FakeRunner


class Price(Table, name="price"):
    id = serial().primary_key()
    amount = numeric(5, 2).not_null()
    tags = array(text().not_null())


def test_select_model_requires_every_column() -> None:
    Model = select_model(Users)
    with pytest.raises(pydantic.ValidationError):
        Model(id=1, email="a")
    row = Users.from_db(
        {
            "id": 1,
            "email": "a",
            "bio": None,
            "role": Role.ADMIN,
            "created_at": "2024-01-01T00:00:00Z",
        }
    )
    out = Model.model_validate(row)  # straight from a table row (from_attributes)
    assert out.model_dump()["role"] is Role.ADMIN


def test_insert_model_matches_database_rules() -> None:
    Model = insert_model(Users)
    ok = Model(email="a@x.io")  # id serial, role/created_at have defaults, bio nullable
    assert ok.model_dump(exclude_unset=True) == {"email": "a@x.io"}
    errors = {e["loc"][0]: e["type"] for e in _errors(Model, {})}
    assert errors == {"email": "missing"}
    assert _errors(Model, {"email": "x" * 256})[0]["type"] == "string_too_long"
    assert _errors(Model, {"email": "a", "role": "boss"})[0]["loc"] == ("role",)
    assert _errors(Model, {"email": "a", "extra": 1})[0]["type"] == "extra_forbidden"


def test_update_model_is_partial_and_keeps_not_null() -> None:
    Model = update_model(Users)
    assert Model().model_dump(exclude_unset=True) == {}
    assert Model(bio=None).model_dump(exclude_unset=True) == {"bio": None}


def test_numeric_and_arrays() -> None:
    Model = insert_model(Price)
    assert Model(amount="123.45", tags=["a"]).model_dump()["amount"] == Decimal("123.45")
    assert _errors(Model, {"amount": "1234.5"})  # 5 digits max, 2 after the point
    assert _errors(Model, {"amount": "1", "tags": [1]})


def test_array_elements_may_be_null() -> None:
    # Q5-7: any PostgreSQL array can hold NULL; a row with one failed to validate.
    class Nulls(Table, name="nulls"):
        id = serial().primary_key()
        xs = array(integer())
        pts = array(point())

    Model = select_model(Nulls)
    out = Model.model_validate({"id": 1, "xs": [1, None], "pts": [Point(1, 2), None]})
    assert out.model_dump()["xs"] == [1, None]
    assert Model.model_validate_json(out.model_dump_json()).model_dump() == out.model_dump()


def test_arrays_may_have_more_dimensions() -> None:
    # Q6-5: mizzle writes and reads [[1, 2], [3, 4]]; select_model rejected it.
    class Grid(Table, name="grid"):
        id = serial().primary_key()
        cells = array(integer())

    Model = select_model(Grid)
    out = Model.model_validate({"id": 1, "cells": [[1, 2], [3, None]]})
    assert out.model_dump()["cells"] == [[1, 2], [3, None]]
    assert Model.model_validate({"id": 1, "cells": [[[1]], [[None]]]})
    assert _errors(Model, {"id": 1, "cells": [[1, "x"]]})


def test_refine_exclude_and_name() -> None:
    Model = insert_model(
        Posts, refine={"title": pydantic.constr(min_length=3)}, exclude=["meta"], name="NewPost"
    )
    assert Model.__name__ == "NewPost"
    assert "meta" not in Model.model_fields
    assert _errors(Model, {"author_id": 1, "title": "ab"})
    with pytest.raises(SchemaError):
        insert_model(Posts, exclude=["nope"])


async def test_models_feed_insert_and_update(qb: QueryBuilder, runner: FakeRunner) -> None:
    body = insert_model(Users)(email="a@x.io", bio=None)
    assert qb.insert(Users).values(body).to_sql() == (
        'INSERT INTO "users" ("email", "bio") VALUES ($1, $2)',
        ("a@x.io", None),
    )
    patch = update_model(Users)(role=Role.ADMIN)
    sql, params = qb.update(Users).set(patch).all_rows().to_sql()
    assert sql == 'UPDATE "users" SET "role" = $1' and params == ("admin",)
    bulk = [insert_model(Users)(email=e) for e in ("a", "b")]
    assert qb.insert(Users).values(bulk).to_sql()[1] == ("a", "b")


def _errors(model: type[pydantic.BaseModel], data: dict[str, Any]) -> list[Any]:
    try:
        model.model_validate(data)
    except pydantic.ValidationError as exc:
        return list(exc.errors())
    return []


def test_generated_and_key_columns_are_not_client_settable() -> None:
    assert "id" not in insert_model(Users).model_fields  # serial
    assert "id" not in update_model(Users).model_fields  # primary key
    assert "id" in select_model(Users).model_fields
    assert _errors(insert_model(Users), {"email": "a", "id": 5})[0]["type"] == "extra_forbidden"


def test_include_is_an_allowlist() -> None:
    SignUp = insert_model(Users, include=["email", "bio"])
    assert set(SignUp.model_fields) == {"email", "bio"}
    attack = _errors(SignUp, {"email": "a", "role": "admin"})
    assert attack[0]["loc"] == ("role",) and attack[0]["type"] == "extra_forbidden"
    assert "id" in update_model(Users, include=["id", "bio"]).model_fields  # explicit opt-in
    with pytest.raises(SchemaError):
        insert_model(Users, include=["nope"])


def test_models_accept_every_value_the_column_holds() -> None:
    # C35: inet/cidr were IPv4-only; Point, Line and BitString broke schema building.
    import ipaddress

    from asyncpg import BitString, Line, Point

    from mizzle.pg import cidr, inet, line, point, varbit

    class Net(Table, name="net"):
        id = serial().primary_key()
        ip = inet().not_null()
        net = cidr()
        p = point()
        b = line()
        bits = varbit()

    Model = select_model(Net)
    for ip in ("::1", "10.1.2.3", "10.1.2.3/24"):
        Model.model_validate(
            {
                "id": 1,
                "ip": ip,
                "net": "2001:db8::/32",
                "p": None,
                "b": None,
                "bits": None,
            }
        )
    row = Model.model_validate(
        {
            "id": 1,
            "ip": ipaddress.ip_interface("10.1.2.3/24"),
            "net": ipaddress.ip_network("10.0.0.0/8"),
            "p": Point(1, 2),
            "b": Line(1, -1, 0),
            "bits": BitString.from_int(5, 3),
        }
    )
    assert row.model_dump()["p"] == Point(1, 2)
    with pytest.raises(pydantic.ValidationError):
        Model.model_validate(
            {"id": 1, "ip": "::1", "net": None, "p": "(1,2)", "b": None, "bits": None}
        )
    insert_model(Net).model_validate({"ip": "::1"})


def test_geometry_and_bit_strings_round_trip_json() -> None:
    # Q14: BitString had no serializer and no JSON input form.
    from asyncpg import BitString, Point

    from mizzle.pg import point, varbit

    class Spots(Table, name="spots"):
        id = serial().primary_key()
        at = point()
        bits = varbit()

    Model = select_model(Spots)
    row = Model(id=1, at=Point(1.5, -2), bits=BitString.from_int(5, 4))
    assert Model.model_validate_json(row.model_dump_json()) == row
    assert row.model_dump(mode="json")["bits"] == "0101"


def test_custom_fields_take_their_py_type() -> None:
    class Odd(Table, name="odd"):
        id = serial().primary_key()
        anything = custom("tsvector")
        span = custom("int4range", py_type=Range)

    # Q8-4: without py_type the value (a Range, a Record...) may have no JSON form.
    with pytest.raises(SchemaError, match=r"Odd\.anything: select_model needs .*py_type="):
        select_model(Odd)
    with pytest.raises(SchemaError, match="anything"):
        select_model(Odd, include=["id", "anything"])
    Model = select_model(Odd, refine={"anything": str})
    model = Model(id=1, anything="'a'", span=Range(1, 2))
    assert model.model_dump()["span"] == Range(1, 2)
    assert select_model(Odd, exclude=["anything"]).model_fields.keys() == {"id", "span"}
    with pytest.raises(pydantic.ValidationError):
        Model(id=1, anything=None, span="[1,2)")
    assert insert_model(Odd).model_fields["anything"].annotation == object | None


@dataclass(frozen=True)
class Nights:
    first: int
    last: int


def _span(nights: Nights) -> Range[int]:
    return Range(nights.first, nights.last)


class Inner(pydantic.BaseModel):
    a: int


async def test_models_keep_custom_class_values(qb: QueryBuilder) -> None:
    # Q8-3: model_dump() turned the dataclass into a dict, which encode= cannot take.
    class Stay(Table, name="stay"):
        id = serial().primary_key()
        nights = custom("int4range", py_type=Nights, encode=_span)
        meta = jsonb()

    body = insert_model(Stay, refine={"meta": Inner}).model_validate_json(
        '{"nights": {"first": 1, "last": 3}, "meta": {"a": 1}}'
    )
    assert qb.insert(Stay).values(body).to_sql()[1] == (Range(1, 3), {"a": 1})  # json: dumped
    patch = update_model(Stay)(nights=Nights(2, 4))
    assert qb.update(Stay).set(patch).all_rows().to_sql()[1] == (Range(2, 4),)


class Settings(pydantic.BaseModel):
    theme: str
    lang: str = "en"


class Slug:
    def __init__(self, text: str) -> None:
        self.text = text


async def test_models_dump_values_but_only_set_fields(qb: QueryBuilder) -> None:
    # R9-2: exclude_unset also dropped a nested model's defaults; Q9-4: values skipped the
    # model's serializers. Only the top-level unset fields are left out.
    class Account(Table, name="account"):
        id = serial().primary_key()
        name = text()
        slug = text()
        settings = jsonb()
        stays = array(custom("int4range", py_type=Nights, encode=_span))

    class Body(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
        name: str | None = None
        slug: Annotated[Slug, pydantic.PlainSerializer(lambda v: v.text.lower())] | None = None
        settings: Settings | None = None
        stays: list[Nights] | None = None

    body = Body(slug=Slug("Hello-W"), settings=Settings(theme="dark"), stays=[Nights(1, 3)])
    sql_text, params = qb.insert(Account).values(body).to_sql()
    assert "name" not in sql_text
    assert params == ("hello-w", {"theme": "dark", "lang": "en"}, [Range(1, 3)])
    patch = qb.update(Account).set(Body(settings=Settings(theme="x"))).all_rows()
    assert patch.to_sql()[1] == ({"theme": "x", "lang": "en"},)


def test_numeric_too_big_is_one_error_and_nan_still_fits() -> None:
    # The NaN branch of a union added a second error, "expected NaN", to every value
    # that did not fit; API clients saw it with an internal location.
    Model = insert_model(Price)
    [error] = _errors(Model, {"amount": "1234.5"})
    assert error["loc"] == ("amount",)
    assert error["type"] == "decimal_whole_digits"
    assert Model(amount="NaN").model_dump()["amount"].is_nan()
    assert Model.model_validate_json('{"amount": "NaN"}').model_dump()["amount"].is_nan()
    assert _errors(Model, {"amount": "Infinity"})  # only an unbounded numeric holds it
    assert _errors(Model, {"amount": "abc"})[0]["type"] == "decimal_parsing"


def test_geometry_and_bit_strings_have_json_schemas() -> None:
    # They showed as "any value" in OpenAPI; the schema is the JSON form they read back.
    from mizzle.pg import line, varbit

    class Shapes(Table, name="shapes"):
        id = serial().primary_key()
        at = point()
        edge = line()
        bits = varbit()

    for mode in ("validation", "serialization"):
        props = select_model(Shapes).model_json_schema(mode=mode)["properties"]
        assert props["at"]["anyOf"][0] == {
            "type": "array",
            "items": {"type": "number"},
            "minItems": 2,
            "maxItems": 2,
        }
        assert props["edge"]["anyOf"][0]["minItems"] == 3
        assert props["bits"]["anyOf"][0] == {"type": "string", "pattern": "^[01]*$"}


def test_update_excludes_table_primary_key() -> None:
    from mizzle import Constraint, primary_key

    class Member(Table):
        org = integer("organization_id").not_null()
        user_id = integer().not_null()
        bio = text()

        @classmethod
        def config(cls) -> list[Constraint]:
            return [primary_key(cls.org, cls.user_id)]

    assert set(update_model(Member).model_fields) == {"bio"}
    assert set(update_model(Member, include=["org"]).model_fields) == {"org"}
    assert set(insert_model(Member).model_fields) == {"org", "user_id", "bio"}


def test_scale_larger_than_precision() -> None:
    class PriceFraction(Table):
        n = numeric(2, 4).not_null()

    model = select_model(PriceFraction)
    for value in ("0.0012", "-0.0099", "0.0000", "0.00120"):
        assert model(n=value).model_dump()["n"] == Decimal(value)
    for value in ("0.01", "-0.0100", "0.00001"):
        with pytest.raises(pydantic.ValidationError):
            model(n=value)


def test_serialization_alias_keeps_explicit_values(qb: QueryBuilder) -> None:
    class Payload(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(serialize_by_alias=True)
        email: str
        bio: str = pydantic.Field(serialization_alias="about")
        role: Role = Role.ADMIN

        @pydantic.field_serializer("bio")
        def serialize_bio(self, value: str) -> str:
            return value.strip()

    payload = Payload(email="a@example.org", bio=" hello ")
    assert (
        qb.insert(Users).values(payload).to_sql()
        == qb.insert(Users).values(email=payload.email, bio="hello").to_sql()
    )


def test_negative_numeric_scale_rejects_rounding_and_overflow() -> None:
    class Rounded(Table):
        n = numeric(3, -2)
        big = numeric(50, -2)

    model = insert_model(Rounded)
    for value in ("99900", "-99900", "0.00", "1.2e3", "100.0000"):
        assert model(n=value).model_dump()["n"] == Decimal(value)
    for value in ("1", "100.01", "-101", "100000", "-100000", "Infinity"):
        with pytest.raises(pydantic.ValidationError):
            model(n=value)
    assert model(n="NaN").model_dump()["n"].is_nan()
    exact = "9" * 50 + "00"
    assert model(big=exact).model_dump()["big"] == Decimal(exact)
    with pytest.raises(pydantic.ValidationError):
        model(big=exact[:-1] + "1")


def test_fixed_width_strings_and_clock_values_follow_column_constraints() -> None:
    from mizzle.pg import char, time

    class Event(Table):
        code = char(3)
        at = time()
        remote = array(time(tz=True))

    model = insert_model(Event)
    model(code="ABC", at="10:00", remote=["12:30:00+02:00", None])
    with pytest.raises(pydantic.ValidationError):
        model(code="ABCD")
    with pytest.raises(pydantic.ValidationError):
        model(at="10:00:00+01:00")
    with pytest.raises(pydantic.ValidationError):
        model(remote=["10:00"])
