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


class _NotPublished(Exception):
    pass


async def test_quiet_exception_does_not_open_the_breaker(clock: FakeClock) -> None:
    primary = FakeSource("a", [_NotPublished("no data yet")])
    backup = FakeSource("b", ["B"])
    router = SourceRouter(
        "quotes", [primary, backup], clock, failure_threshold=1, quiet=(_NotPublished,)
    )
    for _ in range(5):
        assert await router.run(lambda s: s.fetch()) == ("b", "B")
    [primary_status, backup_status] = router.statuses()
    assert primary_status.state == "ready"
    assert primary_status.failures == 0
    assert primary_status.last_error == "skipped: no data yet"
    assert backup_status.state == "ready"


async def test_quiet_exception_propagates_when_it_is_the_last_source(clock: FakeClock) -> None:
    router = SourceRouter(
        "quotes",
        [FakeSource("a", [_NotPublished("no data yet")])],
        clock,
        quiet=(_NotPublished,),
    )
    with pytest.raises(_NotPublished, match="no data yet"):
        await router.run(lambda s: s.fetch())


async def test_empty_source_list_raises_a_distinct_message(clock: FakeClock) -> None:
    router: SourceRouter[FakeSource] = SourceRouter("quotes", [], clock)
    with pytest.raises(RuntimeError, match="no sources configured"):
        await router.run(lambda s: s.fetch())


async def test_all_open_breakers_raises_a_distinct_message(clock: FakeClock) -> None:
    primary = FakeSource("a", [RuntimeError("boom")])
    router = SourceRouter("quotes", [primary], clock, failure_threshold=1)
    with pytest.raises(RuntimeError, match="boom"):
        await router.run(lambda s: s.fetch())
    with pytest.raises(RuntimeError, match="open breaker"):
        await router.run(lambda s: s.fetch())
