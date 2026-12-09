"""§5.7's `Strategy` contract, transcribed rather than redesigned.

Every Arena entrant (the eight replicas in §5.7's table) and every ML model
(§5.1's three triple-barrier models) implements this one `Protocol`. There is
no logic here and none belongs here: this module names the shapes the spec
already named, so Tasks 6 (the backtester) and 7 (the entrants) have one
place to import them from rather than each inventing its own.

**Why `PointInTimeData` is imported under `TYPE_CHECKING` rather than
plainly, even though §5.7's signature names it directly.** `PointInTimeData`
(`research/pit.py`) is a session-aware database accessor. If this module
imported it at runtime, every future entrant -- and every test that merely
wants `Strategy` or `TargetPosition` -- would drag in SQLAlchemy and the
corporate-actions service to declare a type signature. The annotation stays
exactly as the spec wrote it (a plain `"PointInTimeData"` string, matching
the existing house pattern in
`market_data/sources/protocols.py`/`market_data/live/replay.py` rather than
a module-wide `from __future__ import annotations`, so this file does not
introduce a second convention for the same job) and the runtime import is
simply absent. There is no existing `TYPE_CHECKING` precedent inside
`trading/`, so this is a new pattern for that package's neighbours to pick
up, not one borrowed from it -- but it is not new to the codebase.

**`select`'s two parameters carry two sources of "now", and that is a
redundancy in the spec's own signature, not a bug introduced here.**
`as_of` arrives as a plain value and `data.as_of` (`PointInTimeData`'s
read-only property, Task 3) is the date every one of `data`'s own queries is
actually fenced at. **`data.as_of` is authoritative.** A strategy that
computes with the bare `as_of` parameter instead -- an exit date, a horizon
check -- risks disagreeing with the prices and universe `data` actually
handed it, if a caller ever let the two drift. Task 6 is expected to always
construct both from the same value (`select(data.as_of, data)`), which makes
the two parameters equal in practice; `select`'s docstring says so anyway,
because "equal in practice" is a caller's discipline, not something this
`Protocol` can enforce on its own.

**Ruling 7 -- `RebalanceSchedule` has a `quarterly` member that §5.7's own
inline comment omits.** The comment reads `daily | weekly | monthly |
semiannual`; two paragraphs later, the same section's entrant table defines
`lowvol50` as rebalancing **quarterly**, and the word appears three times in
the spec while never appearing in the enum it names. An enum that cannot
express an entrant its own section defines is the incomplete artifact, not
the entrant table, so `quarterly` is added here. If a future reader is
tempted to "fix" this enum back down to four members because the spec's
comment says so: don't -- `lowvol50` is the reason it has five, and deleting
the member breaks that entrant, not this file.

(The spec also writes "semi-annual" with a hyphen in prose and `semiannual`
in the `Protocol` comment. The enum uses `semiannual` -- the spelling that
has to survive as a Python identifier -- and does not carry both.)

**A flag for Task 6 and Task 7, left unresolved here because changing it is
a `Protocol`-shape decision and this task was told to transcribe, not
redesign.** `select` is transcribed as a plain `def`, exactly as §5.7 writes
it. Every one of `PointInTimeData`'s own accessors -- `candles`,
`candles_since`, `universe`, `index_series` -- is `async def` (Task 3), and
Task 6's `run_backtest` is specified `async def` too. A synchronous `select`
cannot `await` any of them: calling `data.candles(...)` from inside a plain
`def` returns an unawaited coroutine object, not data, and every entrant in
§5.7's table (every one scores candles or universe membership) needs
exactly that call to do anything at all. Nor can a synchronous `select`
paper over this with `asyncio.run(...)` -- this codebase's own convention
for that call (`market_data/backfill.py`, `worker/tasks.py`, and others) is
always a true top-level entry point, never nested inside a caller that is
itself inside a running loop, and `run_backtest` already is one; `asyncio.run`
raises `RuntimeError` if called from there. The likely fix is `async def
select` (so `run_backtest` does `await strategy.select(data.as_of, data)`),
but that is a signature change the spec's snippet does not show, so it is
named here rather than made unilaterally.

**`TargetPosition`'s `target`, `stop` and `exit_date` are `None` by default,
and `None` means something specific: "this strategy does not carry its own
exit, and relies on §5.7's stated rule that a rebalance strategy exits a
position on removal at its next rebalance."** That is a different thing from
a model-driven entrant's triple-barrier exit, which sets all three to real
values. Both shapes are legal and Task 6's backtester must branch on which
one it was handed rather than assume either -- which is exactly why none of
the three is defaulted to a sentinel. A sentinel `Decimal("0")` target, for
instance, would be indistinguishable from a real (if nonsensical) target of
zero at the type level, forcing the backtester to special-case a magic
number instead of checking `is None`. `None` has no such ambiguity.

**An index is not tradeable (a Global Constraint, enforced today at five
call sites -- three in `trading/`: `validation.py:87`, `fills.py:138`,
`watchlist.py:33`; one in `market_data/instruments/service.py:233`, the
search filter; and `research/backtest.py`'s `_refuse_if_index`, which is
the one that catches a `TargetPosition` naming an index -- and this module
adds no sixth guard here.** A strategy may *read* an index as a return series
(`PointInTimeData.index_series`, Task 3) -- §5.7's `nifty50_bh` benchmark
entrant does exactly that -- but must never emit a `TargetPosition` naming
one. Checking that needs the instrument's `asset_class`, which is a database
read this types-only module does not perform; the guard belongs to the
backtester (Task 6), where it is the `_refuse_if_index` named above, the way
`pit.py`'s own docstring reasons about the same boundary for `candles()`.
This module's
contribution is restraint: `TargetPosition.instrument_id` is a plain `int`,
not a richer type that would make an index-bearing position look like a
validated, legitimate value.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from paperbull.research.pit import PointInTimeData


class Horizon(StrEnum):
    """§5.7's three holding-period slots, §5.1's table confirms the same three
    names against their time barriers (15 / 90 / 400 sessions)."""

    SWING = "swing"
    POSITIONAL = "positional"
    LONG_TERM = "long_term"


class RebalanceSchedule(StrEnum):
    """§5.7's rebalance cadences, plus `quarterly` -- see Ruling 7 above."""

    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    QUARTERLY = "quarterly"
    SEMIANNUAL = "semiannual"


@dataclass(frozen=True)
class TargetPosition:
    """One entrant's desired position as of a `select()` call.

    `weight` is the fraction of portfolio value this position should hold,
    validated to `(0, 1]`: §5.6 uses 10% equal-weight normally and 5% in
    risk-off, so the realistic range is small, but the type refuses nonsense
    outright rather than letting a zero (a position that is not a position)
    or a weight above 1 (leverage this product does not have) reach the
    backtester. `target`, `stop` and `exit_date` are optional -- see the
    module docstring for what their absence means and why it is not
    represented any other way.
    """

    instrument_id: int
    weight: Decimal
    target: Decimal | None = None
    stop: Decimal | None = None
    exit_date: date | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.weight, Decimal):
            raise TypeError(
                f"TargetPosition.weight must be a Decimal, got {type(self.weight).__name__}"
            )
        # `is_finite()` first: a `<` / `<=` comparison against `Decimal("NaN")`
        # raises `decimal.InvalidOperation`, not the plain `ValueError` every
        # other out-of-range weight gets here, so a NaN would otherwise escape
        # as the wrong exception type with a confusing message. `Infinity`
        # compares cleanly (it is simply > 1) but is excluded by the same
        # check for the same underlying reason: neither is a real weight.
        if not self.weight.is_finite() or not (Decimal(0) < self.weight <= Decimal(1)):
            raise ValueError(f"TargetPosition.weight must be in (0, 1], got {self.weight!r}")


class Strategy(Protocol):
    """§5.7's entrant contract, verbatim: every Arena replica and every ML
    model implements this.

    `code` is the entrant's identifier (e.g. `"nifty200_mom30"`); `horizon`
    and `rebalance` are fixed per entrant, not chosen per call. See the
    module docstring for `select`'s two sources of "now" and for what
    `TargetPosition`'s optional fields mean.
    """

    code: str
    horizon: Horizon
    rebalance: RebalanceSchedule

    async def select(self, as_of: date, data: "PointInTimeData") -> list[TargetPosition]:
        """This entrant's desired positions as of `as_of`.

        `data.as_of` is authoritative over the bare `as_of` parameter if the
        two could ever disagree -- see the module docstring. `data` is a
        `PointInTimeData` (Task 3): every price, universe membership and
        index level it returns is already fenced so that nothing after
        `as_of` can reach this method, so a conforming `select` needs no
        fencing of its own to stay point-in-time correct.

        **The entrant's own book arrives in `data.held`** (M3e R-B), keeping
        this two-argument signature: the ids held after `as_of`'s fills, or
        `None` when the caller gave no book. An entrant that needs it raises
        on `None` (`clenow_momentum`); the others ignore it. An entrant keeps
        no state between calls: the book is the caller's, not its memory.

        **`async`, where §5.7 writes a plain `def` -- the spec contradicts
        itself and the type it names is the half that wins.** §5.7 declares
        `def select(self, as_of: date, data: PointInTimeData)`, but every
        accessor on the `PointInTimeData` it names in that same signature is
        `async def` (`candles`, `candles_since`, `universe`,
        `index_series`), and there is no synchronous accessor at all. A
        synchronous `select` therefore **cannot read the data it is handed**:
        `asyncio.run()` raises from inside an already-running loop, which is
        where a strategy is called, and this codebase uses it only at
        top-level entry points. So the sync signature is not merely awkward,
        it is unimplementable.

        Of the three ways out, this is the cheapest and the least surprising.
        Sync wrappers on `PointInTimeData` would double its surface and give
        the next reader two ways to do everything. Pre-materialising a
        snapshot and passing that instead would contradict the type §5.7
        names *and* break the per-rebalance-date view in live use -- §5.7
        requires an entrant to run "through the same data ... the same
        backtester **and the same paper-trading engine**", so `select` is not
        a backtest-only method. Making `select` `async` costs a strategy
        author one keyword and one `await`, and `run_backtest` is already
        `async def`, so the caller can await it without ceremony.
        """
        ...
