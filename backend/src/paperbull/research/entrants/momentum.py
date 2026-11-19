"""§5.7's `nifty200_mom30` and `midcap150_mom50`: the shared momentum replica.

§5.7's two rows, verbatim: `nifty200_mom30` is *"Nifty 200 universe;
normalised momentum score from 6 & 12-month returns ÷ volatility; top 30;
semi-annual rebalance"*, horizon Positional. `midcap150_mom50` is *"Same
scoring on Midcap 150 universe; top 50; semi-annual"*, also Positional. The
scoring is identical between the two rows and only two numbers differ -- the
universe size `index_universe_at` is asked for and the basket size taken
from the ranking -- so this module carries one private base,
`_MomentumReplica`, and two public one-line subclasses that each supply
`code`, `universe_size` and `basket_size`. Two near-copies of the scoring
loop would drift the moment one of them was touched without the other.

**Equal weight, `1/30` and `1/50`, and that is a reading, not a quotation.**
§5.7's table states no weighting for either row; §5.6's 10% equal-weight is
the sizing rule for the engine's own triple-barrier *recommendations*
(`ml_swing`, `ml_positional`, `factor_longterm`), not for an index replica
approximating a published "top N" methodology. Equal weight is what "top N"
implies absent a stated tilt -- a free-float- or turnover-weighted basket is
a different, unstated rule. `Decimal(1) / 30` does not terminate, so the
weight is quantized to six decimal places (`_WEIGHT_SCALE`, this module's
own -- no scale in `research/numeric.py` is for a portfolio weight) with
`ROUND_HALF_UP` before `TargetPosition` ever sees it; `TargetPosition.
__post_init__` refuses anything outside `(0, 1]`, and both quantized weights
(`0.033333`, `0.02`) clear that comfortably.

**The weight is `1 / basket_size`, fixed, never `1 / len(selected)`.** A
thin universe or a run of `None` scores can hand back fewer than
`basket_size` names -- `index_universe_at` already returns fewer than asked
when the point-in-time universe is thinner, and this module does the same
when `risk_adjusted_momentum` scores fewer than `basket_size` members
`None`-free. Renormalising to the names actually held would change a held
position's weight the next time the eligible count differs -- exactly the
resize M3a Ruling 1's `_refuse_reweight` exists to catch. Pegging the
denominator to the nominal basket size instead means a name selected on two
different rebalance dates always gets the identical weight, no matter how
many other names were eligible each time, which is what makes the no-resize
invariant automatic here rather than something this module has to enforce
by hand -- Task 6's `clenow_momentum` is where that stops being automatic.

**A `None` score means ineligible, never zero.** `risk_adjusted_momentum`
returns `None` for an instrument with fewer than `TWELVE_MONTH_SESSIONS + 1`
(253) candles, or a zero-volatility series. Treating `None` as a zero score
would rank a brand-new listing with no history above every real constituent
with negative momentum -- the ranking would reward silence. Scores are
therefore collected only from members `risk_adjusted_momentum` actually
returned a `Decimal` for; a `None` is dropped before the sort, never mapped
to a value.

**No `target`, `stop` or `exit_date`.** §5.7: a rebalance strategy "exits a
position on removal at its next rebalance" (`research/strategy.py`'s module
docstring) -- the `None`/`None`/`None` shape that rule describes, not the
triple-barrier shape the three ML models use.

**The lookback handed to `risk_adjusted_momentum` is 253, not the 252 this
task's own plan sketches in its Step 3, and the discrepancy is worth
recording rather than copying.** `risk_adjusted_momentum`'s 12-month leg
needs `TWELVE_MONTH_SESSIONS + 1` closes at minimum (`research/factors.py`:
`total_return` and `realised_volatility` each need `sessions + 1` candles to
form `sessions` return/log-return periods). Calling `data.candles(
instrument_id, lookback=252)`, as the plan's sketch literally reads, would
hand the function 252 closes -- one short of what its own 12-month leg
needs -- so every score would be `None` and every selection empty, the exact
hazard this task's brief names explicitly elsewhere ("seed fewer and every
score is `None`, every selection is empty, and a boundary assertion passes
because an empty list contains neither name"), except caused by this
module's own call rather than by a thin fixture. `_MOMENTUM_LOOKBACK =
TWELVE_MONTH_SESSIONS + 1` names the corrected value once, imported from
`research/factors.py` rather than restated as a bare `253`.

**`index_universe_at` needs a raw `AsyncSession`, and `PointInTimeData` --
`select`'s only sanctioned argument besides `as_of` -- exposes none.**
`Strategy.select`'s signature is `(self, as_of: date, data: PointInTimeData)`;
`PointInTimeData`'s public surface is `candles`, `candles_since`, `universe`
(the *unranked*, uncapped `universe_at`), `index_series` and the `as_of`
property -- no accessor returns a session, and none wraps `index_universe_at`
for a caller that needs the turnover-ranked top N. This task's plan sketches
`index_universe_at(session, as_of, size=...)` in its own Step 3 without
saying where `session` comes from, and this task's file list does not
include `pit.py`, so adding a proxy method there is out of this task's
remit -- and would need coordinating with Tasks 4 (`lowvol50`) and 6
(`clenow_momentum`), which share the identical dependency shape. This module
instead reads `data._session` directly: `research/pit.py`'s own docstring
calls that attribute "reachable" and "private by convention only", the same
status it gives `_as_of`, and every read `index_universe_at` performs is
itself fenced at the `as_of` this module hands it alongside -- never a bare
`as_of` parameter that could disagree with it (`data.as_of` is authoritative
per `research/strategy.py`'s module docstring). So this does not reopen the
lookahead question `pit.py` exists to close; it is an encapsulation
compromise, not a correctness one. Flagged in this task's report as a
question for a later task: a `PointInTimeData.index_universe(size, ...)`
proxy would remove the need for all three entrants that share it.
"""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from paperbull.research.factors import TWELVE_MONTH_SESSIONS, risk_adjusted_momentum
from paperbull.research.index_universe import index_universe_at
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule, Strategy, TargetPosition

_MOMENTUM_LOOKBACK = TWELVE_MONTH_SESSIONS + 1
"""Closes requested per instrument -- see the module docstring's correction
of the plan's `lookback=252` sketch. `risk_adjusted_momentum`'s 12-month leg
needs `TWELVE_MONTH_SESSIONS + 1` candles; one fewer and every score is
`None`."""

_WEIGHT_SCALE = Decimal("0.000001")
"""This module's own quantization scale for an equal weight. No scale in
`research/numeric.py` fits: `PRICE_SCALE`, `MONEY_SCALE` and `QTY_SCALE` are
each tied to a specific `NUMERIC` column, and a portfolio weight is none of
those. Six places is finer than either basket size needs to resolve and
exists so the rounding is a stated decision, not an artefact of some other
scale."""


@dataclass(frozen=True)
class _Scored:
    instrument_id: int
    score: Decimal


class _MomentumReplica:
    """§5.7's shared momentum scoring, with `code`, `universe_size` and
    `basket_size` supplied by each subclass. See the module docstring for
    the weighting, `None`-handling and lookback decisions.
    """

    code: str
    universe_size: int
    basket_size: int
    horizon = Horizon.POSITIONAL
    rebalance = RebalanceSchedule.SEMIANNUAL

    async def select(self, as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        """Top `basket_size` by `risk_adjusted_momentum`, within the
        `universe_size`-member turnover-ranked universe on `data.as_of`.

        `as_of` is accepted to satisfy `Strategy` and never read directly --
        `data.as_of` is authoritative (`research/strategy.py`'s module
        docstring) and is what both `index_universe_at` and `data.candles`
        below are fenced at. See the module docstring for why this reads
        `data._session` directly.
        """
        members = await index_universe_at(data._session, data.as_of, size=self.universe_size)

        scored: list[_Scored] = []
        for member in members:
            candles = await data.candles(member.instrument_id, lookback=_MOMENTUM_LOOKBACK)
            score = risk_adjusted_momentum(candles)
            if score is None:
                continue
            scored.append(_Scored(member.instrument_id, score))

        # Descending by score; instrument_id as a deterministic tie-break,
        # the same idiom `index_universe_at` itself uses for its turnover
        # ranking, so an exact score tie does not depend on dict/scan order.
        scored.sort(key=lambda s: (-s.score, s.instrument_id))

        weight = (Decimal(1) / Decimal(self.basket_size)).quantize(
            _WEIGHT_SCALE, rounding=ROUND_HALF_UP
        )
        return [
            TargetPosition(instrument_id=s.instrument_id, weight=weight)
            for s in scored[: self.basket_size]
        ]


class Nifty200Momentum30(_MomentumReplica):
    """§5.7: Nifty 200 universe, top 30, semi-annual rebalance."""

    code = "nifty200_mom30"
    universe_size = 200
    basket_size = 30


class Midcap150Momentum50(_MomentumReplica):
    """§5.7: Midcap 150 universe, top 50, semi-annual rebalance."""

    code = "midcap150_mom50"
    universe_size = 150
    basket_size = 50


NIFTY200_MOM30: Strategy = Nifty200Momentum30()
"""The singleton entrant. See `entrants/nifty50_bh.py`'s identical pattern:
there is no per-call state to keep separate, and the `Strategy`-typed
annotation is a standing `mypy --strict` check that this class still
satisfies the `Protocol`."""

MIDCAP150_MOM50: Strategy = Midcap150Momentum50()
"""The singleton entrant -- see `NIFTY200_MOM30`."""
