"""§5.7's `clenow_momentum`: Clenow "Stocks on the Move" replica.

§5.7's row, verbatim (with "x" standing in for the row's own multiplication
sign, which `ruff`'s `RUF002` flags as an ambiguous character in a
docstring): *"Annualised 90-day regression slope x R²; ATR
risk-parity sizing; buy only when Nifty 50 > 200-DMA; weekly rebalance"*,
horizon Positional. This is the only entrant in the Arena table that
rebalances weekly, and Task 5 (M3c) reversed `backtest.py`'s Ruling 1 --
"a rebalance does not resize a position it re-selects" -- specifically
because this entrant's ATR weights move every week for names it keeps
holding, not only for names it adds or drops. Until that reversal,
`_refuse_reweight` raised on exactly the order this module issues every
single week it holds anything at all.

**Three mechanics, each a separate reading where §5.7's row under-specifies
it, documented here rather than left implicit:**

**1. Ranking.** Universe membership is `data.index_universe(size=
universe_size)` -- M3c Task 1's turnover-ranked top N, reached through
`PointInTimeData`'s proxy, never `index_universe_at` directly and never
`data._session` (`entrants/momentum.py`'s module docstring gives the long
form of why: a raw session query is invisible to `pit.py`'s own AST fence).
`universe_size = 500` is this module's own reading -- §5.7's row names no
universe for this entrant, unlike `nifty200_mom30`'s explicit "Nifty 200" --
chosen to match `lowvol50`'s identical choice for a broad-universe replica
with no stated size. Within that universe, every member is scored by
`regression_slope_r2(candles, sessions=REGRESSION_SESSIONS)` and ranked
descending, with `instrument_id` as the deterministic tie-break
`index_universe_at` itself uses. A `None` score (fewer than
`REGRESSION_SESSIONS` candles, confirmed below to be 90, not 91) means
ineligible, never zero, the same rule every sibling entrant in this package
applies to its own scoring factor.

**2. ATR risk-parity sizing, and why the clamp is not redundant with the
normalisation the brief also asks for.** Each candidate's raw weight is
`risk_per_position / (atr / price)` -- `_RISK_PER_POSITION = Decimal
("0.001")` is this module's own reading of "a fixed fraction of portfolio
value" (§5.7 states the formula, not the constant; 0.1% of equity moving
by one ATR is the standard Clenow figure and, paired with `basket_size =
20`, gives a typical liquid name roughly 5% of the book -- the two numbers
were chosen together, not independently). "Normalised so the basket's
weights sum to at most 1" is implemented as a **greedy fill in rank
order**, not a single rescale-by-the-realised-total: each candidate, taken
best-ranked first, gets `min(raw_weight, remaining_capacity)` where
`remaining_capacity` is `1` minus what has already been allocated, and
allocation stops the moment capacity reaches zero. This guarantees the sum
is at most `1` **by construction**, for any input, and it is why the clamp
is not dead code. A single rescale-by-total (`scale every raw weight by 1 /
sum(raw) when sum(raw) > 1`) would *also* guarantee the bound mathematically
-- any individual non-negative term is bounded above by a sum that includes
it -- which makes a *separate* clamp provably unreachable under that
scheme, for any fixture whatsoever: if one term's raw value alone exceeds
`1`, the sum exceeds `1` too, so the rescale (if applied) always catches it
first. The greedy design does not have that property: a degenerate,
near-zero-ATR name's raw weight is clamped against *whatever capacity
remains*, independent of what later (lower-ranked, unprocessed) names might
have looked like, so the clamp is doing real, load-bearing work --
confirmed directly: `test_a_very_low_atr_stock_is_clamped_into_bounds`
removes it and the test fails, which a rescale-by-total design could not
produce for any fixture built against it. That fixture has one name, so the
remaining capacity there is `1` and it cannot tell "clamp to what remains"
from "clamp to 1";
`test_capacity_runs_out_across_several_names_and_the_last_admitted_is_clamped`
is the several-name witness for the sum bound itself.

**The cost of that choice, which is real and is not a defect: the greedy fill
is path-dependent.** A name's final weight depends on which *higher-ranked*
names were processed before it, because it is clamped against whatever
capacity they left. So two stocks with identical slope and identical ATR can
receive different weights purely by rank position, and the last name admitted
before capacity runs out gets a weight unrelated to its own risk — the
property risk parity is supposed to deliver.

That is a genuine departure from a rescale-by-total, which is
scale-invariant and gives every name a weight proportional to its own
`1 / (atr / price)` regardless of ordering. It is accepted here because the
clamp is the only guard against a near-zero-ATR name demanding a weight
outside `(0, 1]`, and under a rescale that guard is **provably unreachable by
any fixture** — an unenforceable guard being the worse of the two failures on
a project that has now found four of them. If a later milestone wants
scale-invariant weights, the trade to re-open is "rescale by total **and**
validate the pre-rescale maximum separately", which keeps both properties at
the price of two passes.

**3. The regime gate.** `_regime_is_bullish` reads the last `
NIFTY_50_DMA_LOOKBACK` (200) points of `index_series(NIFTY_50, lookback=
200)` and compares the latest value against the plain mean of all 200 --
never as a `TargetPosition`: an index is not tradeable, and this module
reads the series only as a return/level comparison, exactly as
`nifty50_bh`'s benchmark entrant reads it. **Fewer than 200 points means
the regime cannot be confirmed, and this module reads that conservatively
as gate-closed** -- the same "insufficient data means ineligible, never
permissive" rule `regression_slope_r2` and `average_true_range` apply to
too short a candle window, applied here to too short an index history.

**Existing positions are held, not liquidated -- stated plainly, because
the architecture makes it a real design decision, not a one-line
consequence.** §5.7's "buy only when Nifty 50 > 200-DMA" reads as a
constraint on entries; it says nothing about exits, and the real "Stocks on
the Move" methodology holds existing winners through a temporary regime
dip rather than panic-selling the whole book on the index alone. But
`research/strategy.py`'s documented rule is that an instrument **absent**
from the returned list is removed at the next rebalance, so a `select()`
that returns `[]` whenever the gate is shut would not merely stop buying --
it would sell everything, the opposite of the brief's stated reading. There
is no `TargetPosition` shape that says "keep this without re-ranking it", so
the gate needs to know what the book holds.

**It reads the book from `data.held` (M3e R-B), and keeps no state of its
own.** When the gate is open, the natural top-`basket_size` ranking is sized
and returned in full, new names included. When the gate is shut, the natural
ranking is computed exactly the same way (so a name that has fallen out of
the top `basket_size` on its own merits is still dropped -- the gate does not
freeze the ranking, only new entries) and then filtered down to
`{name in the natural ranking} ∩ data.held`: a held name still ranked keeps
being resized; a name not held is refused as a new entry regardless of how
well it now ranks. `data.held is None` raises: "not told" is not "nothing
held".

**What this replaced, and the two defects it closes.** Until M3e this class
kept `self._held`, the ids it had *returned* last time, because
`PointInTimeData` exposed no holdings. That was:

- **Ruling 57's leak.** A gate-open entry refused at the open (`DONT_CHASE`,
  the realistic trigger since momentum names gap up; or `CASH`,
  `NO_FILL_BAR`, `BELOW_ONE_SHARE`) was in `self._held` anyway, so once the
  gate shut it passed the filter and was **bought with the gate shut**. The
  backtester now passes what *filled*, and
  `test_a_refused_entry_is_not_bought_after_the_gate_shuts` (the old
  known-limitation test, inverted) pins the fix.
- **Ruling 31's unsafe singleton.** `self._held` leaked from one run into
  the next on a shared instance. The class is now stateless, like every
  sibling: `test_interleaved_runs_on_one_instance_give_identical_results`
  runs the shipped `CLENOW_MOMENTUM` across two windows and back.

Two further differences from the old filter, both corrections: a position
whose removal was refused (`NO_FILL_BAR`) is still held, so it now counts as
held; and a name held across an ISIN change is known by its new listing
from the switch day (the backtester names the book by the listing trading
on the rebalance day), where `self._held` still carried the old id and the
gate dropped the company.

**No `target`, `stop` or `exit_date`.** §5.7's own prose (§5.7, "How the
champion drives the product") allows a rebalance strategy a stop-loss "per
strategy rules **if any**" -- conditional, not universal. This entrant's
row states a ranking rule, a sizing rule, a regime gate and a cadence; it
states no stop-loss rule, so this module reads "if any" as "none here",
consistent with `entrants/momentum.py` and `entrants/lowvol50.py`'s
identical choice for their own rows. One consequence worth naming plainly:
`research/backtest.py`'s own module docstring, written while fixing the
resize/trigger precedence (Task 5), anticipates "the next entrant to ship,
`clenow_momentum`, re-weights weekly with a trailing stop" -- a forward
guess about this entrant's shape, not a specification. Because this module
sets no `stop` (nor `target` nor `exit_date`) on any `TargetPosition`, none
of its positions ever carries a trigger, and the stop/target-vs-resize
collision that ruling anticipated does not actually arise for this entrant:
it exercises the plain resize-vs-removal mechanic Ruling 1's reversal
added, not the trigger-precedence rules layered on top of it. Flagged here
rather than silently reconciled, because the comment that anticipated it
was itself a prediction, not a binding rule, and this entrant's own §5.7
row is the authority.

**`REGRESSION_SESSIONS = 90`, not 91.** `regression_slope_r2(candles,
sessions=90)` fits a line over `sessions` points, not a return over
`sessions` steps, and needs exactly `sessions` candles -- its own docstring
says so and its guard is `len(candles) < sessions`. This differs from
`average_true_range`, which genuinely needs `sessions + 1` (a true range
needs the session *before* the window to form the first one), and from
`total_return`/`realised_volatility` elsewhere in this package, which need
`sessions + 1` for the same reason. `_CANDLE_LOOKBACK` is `max
(REGRESSION_SESSIONS, ATR_SESSIONS + 1)` = 90, which already covers both
factors from one fetch.
"""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from paperbull.market_data.series.keys import NIFTY_50
from paperbull.research.factors import average_true_range, regression_slope_r2
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule, Strategy, TargetPosition

REGRESSION_SESSIONS = 90
"""Candles `regression_slope_r2` needs -- see the module docstring's
correction of the 91-candle planning figure: a regression fit needs exactly
`sessions` points, not `sessions + 1`."""

ATR_SESSIONS = 20
"""`average_true_range`'s own default window."""

_CANDLE_LOOKBACK = max(REGRESSION_SESSIONS, ATR_SESSIONS + 1)
"""One candle fetch covers both factors -- see the module docstring."""

NIFTY_50_DMA_LOOKBACK = 200
"""Index points needed to form the 200-DMA the regime gate compares
against. Fewer than this and the regime cannot be confirmed -- see the
module docstring's "insufficient data means ineligible" reading."""

_RISK_PER_POSITION = Decimal("0.001")
"""This module's reading of "a fixed fraction of portfolio value" -- §5.7
states the sizing formula, not this constant. See the module docstring."""

_WEIGHT_SCALE = Decimal("0.000001")
"""This module's own quantization scale for a position weight -- no scale
in `research/numeric.py` fits a portfolio weight; see
`entrants/momentum.py`'s identical constant for the full reasoning."""


@dataclass(frozen=True)
class _Scored:
    instrument_id: int
    slope_r2: Decimal
    atr: Decimal
    price: Decimal


class ClenowMomentum:
    """§5.7's `clenow_momentum`. See the module docstring for the ranking,
    sizing, regime-gate and book-reading decisions.

    `basket_size` is the number of names the ranking considers for sizing --
    not a promise that every rebalance holds exactly this many, since ATR
    risk-parity sizing can exhaust the `1`-weight capacity before reaching
    the bottom of the ranked list, and the regime gate can refuse every name
    not already held. `universe_size` is this module's own reading of a
    broad universe §5.7's row does not name.
    """

    code = "clenow_momentum"
    horizon = Horizon.POSITIONAL
    rebalance = RebalanceSchedule.WEEKLY

    universe_size = 500
    basket_size = 20

    async def select(self, as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        """This week's ATR risk-parity basket, gated by the Nifty 50 regime.

        `as_of` is accepted to satisfy `Strategy` and never read directly --
        `data.as_of` is authoritative, exactly as every sibling entrant in
        this package treats the same parameter.

        **`data.held` must be given** (M3e R-B): the gate keeps only names the
        book holds, and `None` -- "no book was given" -- cannot be told from
        an empty book, which with the gate shut would sell everything. So it
        raises rather than guess.
        """
        held = data.held
        if held is None:
            raise ValueError(
                "clenow_momentum needs the book: build PointInTimeData with held=... "
                "(frozenset() for an empty book). Its regime gate blocks entries, "
                "not exits, so it must know what is held"
            )
        gate_open = await self._regime_is_bullish(data)
        members = await data.index_universe(size=self.universe_size)

        scored: list[_Scored] = []
        for member in members:
            candles = await data.candles(member.instrument_id, lookback=_CANDLE_LOOKBACK)
            slope_r2 = regression_slope_r2(candles, sessions=REGRESSION_SESSIONS)
            if slope_r2 is None:
                continue
            atr = average_true_range(candles, sessions=ATR_SESSIONS)
            price = candles[-1].close
            if atr is None or atr <= 0 or price <= 0:
                continue
            scored.append(_Scored(member.instrument_id, slope_r2, atr, price))

        # Descending by score; instrument_id as the deterministic tie-break
        # `index_universe_at` itself uses, so an exact score tie does not
        # depend on dict/scan order.
        scored.sort(key=lambda s: (-s.slope_r2, s.instrument_id))
        candidates = scored[: self.basket_size]

        if not gate_open:
            # No entries: keep only names the book holds. Ranking decay
            # still applies on top of this -- a name that fell out of
            # `candidates` on its own merits is filtered out here whether or
            # not it is held, which is the module docstring's "the gate does
            # not freeze the ranking" claim.
            candidates = [c for c in candidates if c.instrument_id in held]

        return self._size(candidates)

    def _size(self, candidates: list[_Scored]) -> list[TargetPosition]:
        """Greedy ATR risk-parity fill, best-ranked first. See the module
        docstring for why this makes the `(0, 1]` clamp load-bearing rather
        than redundant with the sum-to-at-most-1 guarantee."""
        positions: list[TargetPosition] = []
        running_total = Decimal(0)
        for candidate in candidates:
            remaining = Decimal(1) - running_total
            if remaining <= 0:
                break
            raw_weight = _RISK_PER_POSITION / (candidate.atr / candidate.price)
            weight = min(raw_weight, remaining).quantize(_WEIGHT_SCALE, rounding=ROUND_HALF_UP)
            if weight <= 0:
                continue
            positions.append(TargetPosition(instrument_id=candidate.instrument_id, weight=weight))
            running_total += weight
        return positions

    async def _regime_is_bullish(self, data: PointInTimeData) -> bool:
        """Nifty 50's latest level against its trailing `
        NIFTY_50_DMA_LOOKBACK`-point mean. Read only as a level comparison,
        never as a `TargetPosition` -- an index is not tradeable."""
        series = await data.index_series(NIFTY_50, lookback=NIFTY_50_DMA_LOOKBACK)
        if len(series) < NIFTY_50_DMA_LOOKBACK:
            return False
        dma = sum((point.value for point in series), Decimal(0)) / Decimal(len(series))
        return series[-1].value > dma


CLENOW_MOMENTUM: Strategy = ClenowMomentum()
"""The singleton entrant. **Stateless since M3e Task 1, like every sibling
singleton in this package**: the book arrives in `data.held`, so this
constant is safe to share across windows, folds and the live runner (M3c
Ruling 31's risk is gone; `test_interleaved_runs_on_one_instance_give_
identical_results` pins it). The `Strategy`-typed annotation remains a
standing `mypy --strict` check that the class satisfies the `Protocol`."""
