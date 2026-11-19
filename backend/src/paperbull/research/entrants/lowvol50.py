"""§5.7's `lowvol50`: Nifty500 Low Volatility 50 replica.

§5.7's row, verbatim: `lowvol50 | Nifty500 Low Volatility 50 replica |
Long-term | Lowest 1-year volatility; top 50; quarterly`. So: universe size
500 (`data.index_universe(size=500)`, M3c Task 1's turnover-ranked
`index_universe_at` reached through `PointInTimeData`'s proxy -- never
`index_universe_at` directly and never `data._session`, for the reason
`entrants/momentum.py`'s module docstring gives at length: an entrant
holding a raw session can issue a query `pit.py`'s own AST fence
(`test_every_time_series_query_is_fenced_at_as_of`) cannot see, because that
fence only ever parses `pit.py`'s own source), basket 50, ranked
**ascending** by `realised_volatility(candles, TWELVE_MONTH_SESSIONS)` --
lowest first -- and `RebalanceSchedule.QUARTERLY`, the member M3a added as
its Ruling 7 *because* this entrant needs a cadence its own inline comment
omits (`research/strategy.py`'s module docstring). Horizon is
`Horizon.LONG_TERM`, as the spec row states directly.

**A `None` score means ineligible, never zero, and the direction of that
error here is the opposite of, and more dangerous than,
`entrants/momentum.py`'s identical guard.** `realised_volatility` returns
`None` for an instrument with fewer than `TWELVE_MONTH_SESSIONS + 1` (253)
candles, or a zero-volatility series. In a *descending* momentum ranking,
treating `None` as `0` places a new listing mid-pack, behind every stock
with positive momentum -- a survivable error. This ranking is **ascending**,
so a `None`-as-zero bug would instead sort that same new listing to the very
front: a stock with eight days of history would not merely slip into the
basket, it would be ranked the single lowest-volatility name in the entire
universe, ahead of every real constituent. Scores are therefore collected
only from members `realised_volatility` actually returned a `Decimal` for; a
`None` is dropped before the sort, never mapped to a value.

**Equal weight, `1 / 50`, fixed -- never `1 / len(selected)`.** See
`entrants/momentum.py`'s module docstring for the full case: pegging the
denominator to the nominal basket size, rather than to however many names
actually scored, keeps a name's weight from depending on how many others
happened to score that day. It does **not** keep the quantity fixed -- M3c
reversed M3a's Ruling 1, so a rebalance re-weights every name it keeps to
`_target_qty(equity, weight, close)` whatever its declared weight did
(`docs/superpowers/notes/2026-11-19-r1-measurement.md`).

`_WEIGHT_SCALE` is restated here rather than imported from
`entrants/momentum.py` -- each module owns its own quantization constant,
there being no shared scale for a portfolio weight in `research/numeric.py`.

**No `target`, `stop` or `exit_date`.** Same rule as every rebalance
replica: §5.7's "exits a position on removal at its next rebalance"
(`research/strategy.py`'s module docstring), not the triple-barrier shape
the three ML models use.

**The lookback handed to `realised_volatility` is `_LOWVOL_LOOKBACK =
TWELVE_MONTH_SESSIONS + 1` (253), not the bare 252 a literal reading of
"1-year volatility" suggests.** `realised_volatility(candles, 252)` forms
252 daily log returns, which needs 253 closes -- one more than the window
length itself, exactly the off-by-one `entrants/momentum.py`'s own
docstring records this plan's sketch making for its 12-month leg. Importing
`TWELVE_MONTH_SESSIONS` from `research/factors.py` and adding 1 here keeps
that number computed once rather than restated as a bare `253` a second
time.
"""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from paperbull.research.factors import TWELVE_MONTH_SESSIONS, realised_volatility
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule, Strategy, TargetPosition

_LOWVOL_LOOKBACK = TWELVE_MONTH_SESSIONS + 1
"""Closes requested per instrument -- see the module docstring's correction
of the literal "252" reading. `realised_volatility`'s 252-session window
needs 253 closes; one fewer and every score is `None`."""

_WEIGHT_SCALE = Decimal("0.000001")
"""This module's own quantization scale for an equal weight -- see
`entrants/momentum.py`'s identical constant for why no scale in
`research/numeric.py` fits a portfolio weight."""


@dataclass(frozen=True)
class _Scored:
    instrument_id: int
    score: Decimal


class LowVolatility50:
    """§5.7's `lowvol50`: Nifty500 Low Volatility 50 replica. See the module
    docstring for the ranking direction, the `None`-handling and the
    lookback decision.
    """

    code = "lowvol50"
    horizon = Horizon.LONG_TERM
    rebalance = RebalanceSchedule.QUARTERLY

    universe_size = 500
    basket_size = 50

    async def select(self, as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        """Top `basket_size` by **lowest** `realised_volatility`, within the
        `universe_size`-member turnover-ranked universe on `data.as_of`.

        `as_of` is accepted to satisfy `Strategy` and never read directly --
        `data.as_of` is authoritative (`research/strategy.py`'s module
        docstring), exactly as `entrants/momentum.py`'s identical parameter
        is treated.
        """
        members = await data.index_universe(size=self.universe_size)

        scored: list[_Scored] = []
        for member in members:
            candles = await data.candles(member.instrument_id, lookback=_LOWVOL_LOOKBACK)
            score = realised_volatility(candles, TWELVE_MONTH_SESSIONS)
            if score is None:
                continue
            scored.append(_Scored(member.instrument_id, score))

        # Ascending by score -- lowest volatility first, the opposite
        # ordering of `entrants/momentum.py`'s descending-by-momentum sort.
        # instrument_id as a deterministic tie-break, the same idiom
        # `index_universe_at` itself uses for its turnover ranking, so an
        # exact score tie does not depend on dict/scan order.
        scored.sort(key=lambda s: (s.score, s.instrument_id))

        weight = (Decimal(1) / Decimal(self.basket_size)).quantize(
            _WEIGHT_SCALE, rounding=ROUND_HALF_UP
        )
        return [
            TargetPosition(instrument_id=s.instrument_id, weight=weight)
            for s in scored[: self.basket_size]
        ]


LOWVOL50: Strategy = LowVolatility50()
"""The singleton entrant. See `entrants/momentum.py`'s identical pattern:
there is no per-call state to keep separate, and the `Strategy`-typed
annotation is a standing `mypy --strict` check that this class still
satisfies the `Protocol`."""
