import logging
import weakref
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol, TypeVar

from paperbull.market_data.sources.protocols import SourceStatus, SourceUnavailable
from paperbull.platform.clock import Clock

log = logging.getLogger("paperbull.sources")

# Weak, so a short-lived router (one EOD job run) disappears from /system/status
# when it is garbage-collected; the long-lived streamer router stays visible.
_REGISTRY: "weakref.WeakSet[SourceRouter[Any]]" = weakref.WeakSet()


class _Named(Protocol):
    name: str


S = TypeVar("S", bound=_Named)
T = TypeVar("T")


@dataclass
class _Breaker:
    failures: int = 0
    opened_at: datetime | None = None
    last_error: str | None = None


@dataclass(eq=False)
class SourceRouter[S: _Named]:
    capability: str
    sources: Sequence[S]
    clock: Clock
    failure_threshold: int = 3
    reset_after: timedelta = timedelta(seconds=60)
    _breakers: dict[str, _Breaker] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        self._breakers = {source.name: _Breaker() for source in self.sources}
        _REGISTRY.add(self)

    def _ready(self, name: str) -> bool:
        breaker = self._breakers[name]
        if breaker.opened_at is None:
            return True
        return self.clock.now() - breaker.opened_at >= self.reset_after

    def mark_success(self, name: str) -> None:
        self._breakers[name] = _Breaker()

    def _mark_failure(self, name: str, error: str) -> None:
        breaker = self._breakers[name]
        breaker.failures += 1
        breaker.last_error = error
        if breaker.failures >= self.failure_threshold:
            breaker.opened_at = self.clock.now()

    async def run(self, call: Callable[[S], Awaitable[T]]) -> tuple[str, T]:
        last: Exception | None = None
        for source in self.sources:
            if not self._ready(source.name):
                continue
            try:
                result = await call(source)
            except SourceUnavailable as exc:
                self._mark_failure(source.name, f"unavailable: {exc}")
                last = exc
            except Exception as exc:
                self._mark_failure(source.name, f"{type(exc).__name__}: {exc}")
                log.warning(
                    "source failed",
                    extra={"capability": self.capability, "source": source.name},
                )
                last = exc
            else:
                self.mark_success(source.name)
                return source.name, result
        if last is None:
            raise RuntimeError(f"no sources configured for {self.capability}")
        raise last

    def statuses(self) -> list[SourceStatus]:
        out: list[SourceStatus] = []
        for source in self.sources:
            breaker = self._breakers[source.name]
            open_now = breaker.opened_at is not None and not self._ready(source.name)
            out.append(
                SourceStatus(
                    capability=self.capability,
                    source=source.name,
                    state="open" if open_now else "ready",
                    failures=breaker.failures,
                    last_error=breaker.last_error,
                    opened_at=breaker.opened_at,
                )
            )
        return out


def registry() -> list[SourceStatus]:
    return sorted(
        (status for router in list(_REGISTRY) for status in router.statuses()),
        key=lambda status: (status.capability, status.source),
    )
