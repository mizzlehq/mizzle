"""Tracing: the OpenTelemetry adapter sets span attributes."""

from collections.abc import Generator, Mapping
from contextlib import contextmanager
from typing import override

from mizzle import Database, sql
from mizzle.tracing import OpenTelemetryTracer


class FakeSpan:
    def __init__(self) -> None:
        self.attributes: dict[str, object] = {}

    def set_attribute(self, key: str, value: object) -> None:
        self.attributes[key] = value


class FakeOtelTracer:
    def __init__(self) -> None:
        self.spans: list[tuple[str, FakeSpan]] = []

    @contextmanager
    def start_as_current_span(self, name: str) -> Generator[FakeSpan]:
        span = FakeSpan()
        self.spans.append((name, span))
        yield span


def test_opentelemetry_tracer_sets_attributes() -> None:
    otel = FakeOtelTracer()
    tracer = OpenTelemetryTracer(otel)

    with tracer.statement("SELECT 1", ("a",), {"request_id": "r1"}):
        pass
    with tracer.transaction("serializable"):
        pass

    assert otel.spans[0][0] == "db.statement"
    assert otel.spans[0][1].attributes == {
        "db.system": "postgresql",
        "db.statement": "SELECT 1",
        "db.statement.parameters": "('a',)",
        "mizzle.tag.request_id": "r1",
    }
    assert otel.spans[1] == ("db.transaction", otel.spans[1][1])
    assert otel.spans[1][1].attributes == {"db.transaction.isolation": "serializable"}


async def test_the_span_names_the_database() -> None:
    otel = FakeOtelTracer()
    tracer = OpenTelemetryTracer(otel)
    async with await Database.connect("sqlite:///:memory:", tracer=tracer) as db:
        await db.execute(sql("SELECT 1"))
    assert otel.spans[0][1].attributes["db.system"] == "sqlite"


async def test_a_subclass_of_the_tracer_is_kept() -> None:
    class Quiet(OpenTelemetryTracer):
        @contextmanager
        @override
        def statement(
            self, sql: str, params: tuple[object, ...] | None, tags: Mapping[str, object]
        ) -> Generator[object]:
            with super().statement("hidden", None, tags) as span:
                yield span

    otel = FakeOtelTracer()
    async with await Database.connect("sqlite:///:memory:", tracer=Quiet(otel)) as db:
        await db.execute(sql("SELECT 1"))
    attributes = otel.spans[0][1].attributes
    assert (attributes["db.statement"], attributes["db.system"]) == ("hidden", "sqlite")


async def test_a_subclass_of_the_tracer_keeps_its_own_values() -> None:
    class Counting(OpenTelemetryTracer):
        n = 0

        @contextmanager
        @override
        def statement(
            self, sql: str, params: tuple[object, ...] | None, tags: Mapping[str, object]
        ) -> Generator[object]:
            self.n += 1
            with super().statement(sql, params, tags) as span:
                yield span

    tracer = Counting(FakeOtelTracer())
    async with await Database.connect("sqlite:///:memory:", tracer=tracer) as db:
        await db.execute(sql("SELECT 1"))
    assert tracer.n == 1
