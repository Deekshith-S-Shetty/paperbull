from datetime import UTC, datetime, timedelta

import pytest

from paperbull.market_data.sources.protocols import SourceUnavailable
from paperbull.market_data.sources.router import SourceRouter
from paperbull.platform.clock import FakeClock


class FakeSource:
    def __init__(self, name: str, answers: list[str | Exception]) -> None:
        self.name = name
        self.answers = answers
        self.calls = 0

    async def fetch(self) -> str:
        self.calls += 1
        answer = self.answers[min(self.calls - 1, len(self.answers) - 1)]
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(datetime(2026, 9, 19, 4, 0, tzinfo=UTC))


async def test_first_healthy_source_wins(clock: FakeClock) -> None:
    primary, backup = FakeSource("a", ["A"]), FakeSource("b", ["B"])
    router = SourceRouter("quotes", [primary, backup], clock)
    assert await router.run(lambda s: s.fetch()) == ("a", "A")
    assert backup.calls == 0


async def test_falls_through_and_opens_the_breaker(clock: FakeClock) -> None:
    primary = FakeSource("a", [RuntimeError("boom")])
    backup = FakeSource("b", ["B"])
    router = SourceRouter("quotes", [primary, backup], clock, failure_threshold=2)
    assert await router.run(lambda s: s.fetch()) == ("b", "B")
    assert await router.run(lambda s: s.fetch()) == ("b", "B")
    assert primary.calls == 2
    assert [s.state for s in router.statuses()] == ["open", "ready"]

    await router.run(lambda s: s.fetch())
    assert primary.calls == 2  # skipped while the breaker is open


async def test_breaker_probes_again_after_the_reset_window(clock: FakeClock) -> None:
    primary = FakeSource("a", [RuntimeError("boom"), "A"])
    backup = FakeSource("b", ["B"])
    router = SourceRouter(
        "quotes", [primary, backup], clock, failure_threshold=1, reset_after=timedelta(seconds=60)
    )
    await router.run(lambda s: s.fetch())
    clock.advance(timedelta(seconds=61))
    assert await router.run(lambda s: s.fetch()) == ("a", "A")
    assert [s.state for s in router.statuses()] == ["ready", "ready"]


async def test_unavailable_source_counts_as_failure_without_error_text(clock: FakeClock) -> None:
    primary = FakeSource("a", [SourceUnavailable("no token")])
    backup = FakeSource("b", ["B"])
    router = SourceRouter("quotes", [primary, backup], clock)
    assert await router.run(lambda s: s.fetch()) == ("b", "B")
    assert router.statuses()[0].last_error == "unavailable: no token"


async def test_last_error_is_raised_when_every_source_fails(clock: FakeClock) -> None:
    router = SourceRouter(
        "quotes",
        [FakeSource("a", [RuntimeError("first")]), FakeSource("b", [ValueError("second")])],
        clock,
    )
    with pytest.raises(ValueError, match="second"):
        await router.run(lambda s: s.fetch())
