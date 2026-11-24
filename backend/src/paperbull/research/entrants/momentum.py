"""§5.7's `nifty200_mom30` and `midcap150_mom50`: the shared momentum replica.

§5.7's two rows, verbatim: `nifty200_mom30` is *"Nifty 200 universe;
normalised momentum score from 6 & 12-month returns ÷ volatility; top 30;
semi-annual rebalance"*, horizon Positional. `midcap150_mom50` is *"Same
scoring on Midcap 150 universe; top 50; semi-annual"*, also Positional. The
scoring is identical between the two rows and only the universe band and
the basket size differ, so this module carries one private base,
`_MomentumReplica`, and two public subclasses that each supply `code`,
`universe_skip`, `universe_size` and `basket_size`. Two near-copies of the
scoring loop would drift the moment one of them was touched without the
other.

**The Midcap 150 is a band, not a prefix: ranks 101-250, never the top 150.**
NSE's Nifty Midcap 150 is the 150 names ranked after the Nifty 100 in the
eligible universe; it excludes the Nifty 100 by definition. The first version
of this module asked for `index_universe(size=150)`, which is the 150
*most*-traded names -- a strict prefix of `nifty200_mom30`'s own top-200
universe, predominantly large-cap, under a "Midcap 150" label (M3c
whole-branch review, H2; Ruling 56). So `universe_skip` is an explicit class
attribute: the replica asks for the top `universe_skip + universe_size` and
drops the first `universe_skip`. `Nifty200Momentum30.universe_skip` is `0`
and `Midcap150Momentum50.universe_skip` is `100`.

Two costs, recorded with the ruling. It is a **turnover-ranked**
approximation of ranks 101-250, the same declared divergence from NSE's
free-float-market-cap ranking as every universe here, so the band's edges
are where the two rankings disagree most. And early in a backtest, when the
point-in-time universe holds fewer than 250 eligible names, the band is
short: under 250 names it holds fewer than 150, and **at 100 or fewer it
holds none, so the entrant selects nothing** -- an empty basket, not an
error, exactly as `index_universe_at` returns fewer than asked.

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
`None`-free. Renormalising to the names actually held would make a held
position's *weight* depend on how many other names happened to be eligible
that day, so the book would be re-weighted by a fact about the fixture
rather than by anything §5.7 states. Pegging the denominator to the nominal
basket size instead means a name selected on two different rebalance dates
always gets the identical weight.

**That is a statement about the weight, not about the quantity, and M3c's
R1 measurement is where the difference turned out to matter.** Under M3a's
Ruling 1 a constant weight meant a re-selected name was never traded again,
and `_refuse_reweight` existed to refuse the entrants that did change a
weight. M3c reversed that ruling
(`docs/superpowers/notes/2026-11-19-r1-measurement.md`): a rebalance now
re-weights every name it keeps to `_target_qty(equity, weight, close)`, so
this entrant *does* trade at every rebalance even though its weights never
move -- equity and prices do. Measured on this entrant over four semi-annual
rebalances, re-weighting raised turnover by 43.0% and cost drag by 56.7%
over the rule that did not -- equivalently, that rule understated them by
30.1% and 36.2%. The reversed figures are asserted in `test_r1_resize.py`;
the R1 note has both sets. A fixed denominator is still the
right reading of "top N"; it simply never implied a fixed share count.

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

**This module calls `data.index_universe(size=...)`, never `index_universe_at`
directly.** `Strategy.select`'s only arguments are `as_of` and `data:
PointInTimeData`; `index_universe_at` (Task 1) needs a raw `AsyncSession`,
which `data` does not hand out on its public surface. `PointInTimeData.
index_universe` (`research/pit.py`) is the proxy that closes that gap --
added alongside this task rather than worked around here, because the
alternative (reaching into `data._session`) would have been invisible to
`pit.py`'s own AST-based fence test (`test_every_time_series_query_is_fenced_
at_as_of`), which only ever inspects `pit.py`'s source: a query issued from
`entrants/momentum.py` is a query that test cannot see at all, fenced or not.
Once that reach is normalised in one entrant, nothing stops the next one
from doing the same without a fence -- and Tasks 4 (`lowvol50`) and 6
(`clenow_momentum`) need the identical turnover-ranked top N, so fixing it
here once means neither of them meets the gap at all.
"""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from paperbull.research.factors import TWELVE_MONTH_SESSIONS, risk_adjusted_momentum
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
    """§5.7's shared momentum scoring, with `code`, `universe_skip`,
    `universe_size` and `basket_size` supplied by each subclass. See the
    module docstring for the universe band, the weighting, `None`-handling
    and lookback decisions.

    The universe is turnover ranks `universe_skip + 1` through
    `universe_skip + universe_size`. `universe_skip` has no default here, so
    a third subclass must state its band rather than inherit a prefix.
    """

    code: str
    universe_skip: int
    universe_size: int
    basket_size: int
    horizon = Horizon.POSITIONAL
    rebalance = RebalanceSchedule.SEMIANNUAL

    async def select(self, as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        """Top `basket_size` by `risk_adjusted_momentum`, within turnover
        ranks `universe_skip + 1 .. universe_skip + universe_size` on
        `data.as_of`.

        `as_of` is accepted to satisfy `Strategy` and never read directly --
        `data.as_of` is authoritative (`research/strategy.py`'s module
        docstring) and is what both `data.index_universe` and `data.candles`
        below are fenced at, inside `PointInTimeData` itself.
        """
        ranked = await data.index_universe(size=self.universe_skip + self.universe_size)
        members = ranked[self.universe_skip :]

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
    universe_skip = 0
    universe_size = 200
    basket_size = 30


class Midcap150Momentum50(_MomentumReplica):
    """§5.7: Midcap 150 universe, top 50, semi-annual rebalance.

    The Midcap 150 is turnover ranks 101-250 -- the top 250 less the top
    100 -- never the top 150. See the module docstring (Ruling 56).
    """

    code = "midcap150_mom50"
    universe_skip = 100
    universe_size = 150
    basket_size = 50


NIFTY200_MOM30: Strategy = Nifty200Momentum30()
"""The singleton entrant. See `entrants/nifty50_bh.py`'s identical pattern:
there is no per-call state to keep separate, and the `Strategy`-typed
annotation is a standing `mypy --strict` check that this class still
satisfies the `Protocol`."""

MIDCAP150_MOM50: Strategy = Midcap150Momentum50()
"""The singleton entrant -- see `NIFTY200_MOM30`."""
