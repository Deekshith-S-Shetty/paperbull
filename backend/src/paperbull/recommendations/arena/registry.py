"""The entrant registry: §5.7's table as data, for the backtest cycle.

**Exactly seven codes**, the whole of §5.7's entrant table plus `mom_regime`
(M3b/M3e): six tradeable replicas and `nifty50_bh`, the one benchmark row.
Each is an `EntrantSpec`, not a constructed `Strategy` -- `factory` is a
zero-argument callable (the entrant's own class, e.g. `ClenowMomentum`, not
its module-level singleton) so the backtest cycle can build a **fresh
instance per run** rather than share the one every other caller in this
codebase reuses. That matters even though every shipped entrant is
stateless today (M3e Task 1 made `clenow_momentum` so; every other entrant
always was): a cycle that iterated the singletons would survive a future
entrant regaining state by accident, right up until two windows of the same
cycle silently shared it. `test_a_factory_returns_a_new_instance_on_every_call`
is the sabotage's own target.

`is_benchmark` and `needs_mood` are read by `recommendations/arena/
backtests.py`, not by this module: `is_benchmark` routes `nifty50_bh` to
`score_curve` over its index series instead of `run_simulation` (R-L:
`strategies.horizon` stores `'benchmark'` for it), and `needs_mood` is why
`mom_regime` is skipped for any window starting before mood exists
(2022-01-03, M3b) -- the 2018 window, concretely, on today's registry.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from paperbull.research.entrants.clenow_momentum import ClenowMomentum
from paperbull.research.entrants.dual_momentum import DualMomentum
from paperbull.research.entrants.lowvol50 import LowVolatility50
from paperbull.research.entrants.mom_regime import MomRegime
from paperbull.research.entrants.momentum import Midcap150Momentum50, Nifty200Momentum30
from paperbull.research.entrants.nifty50_bh import Nifty50BuyAndHold
from paperbull.research.strategy import Strategy


@dataclass(frozen=True)
class EntrantSpec:
    """One row of §5.7's entrant table, as data.

    `factory()` returns a fresh `Strategy` instance; the cycle never reuses
    one across windows or across entrants. `code`, `horizon` and
    `rebalance` are read off that instance (it is the `Strategy`, not this
    dataclass, that carries them -- see `strategy.py`'s `Protocol`), so
    this type does not restate them a second time for the registry to
    drift out of sync with.
    """

    code: str
    name: str
    description: str
    factory: Callable[[], Strategy]
    is_benchmark: bool
    needs_mood: bool


ENTRANTS: tuple[EntrantSpec, ...] = (
    EntrantSpec(
        code="nifty200_mom30",
        name="Nifty 200 Momentum 30",
        description=(
            "Normalised momentum score from 6 & 12-month returns / volatility; "
            "top 30 of the Nifty 200; semi-annual rebalance."
        ),
        factory=Nifty200Momentum30,
        is_benchmark=False,
        needs_mood=False,
    ),
    EntrantSpec(
        code="midcap150_mom50",
        name="Midcap 150 Momentum 50",
        description=(
            "The same momentum score over the Nifty Midcap 150 (turnover ranks "
            "101-250); top 50; semi-annual rebalance."
        ),
        factory=Midcap150Momentum50,
        is_benchmark=False,
        needs_mood=False,
    ),
    EntrantSpec(
        code="lowvol50",
        name="Low Volatility 50",
        description=(
            "Nifty500 Low Volatility 50 replica: lowest 1-year realised "
            "volatility; top 50; quarterly rebalance."
        ),
        factory=LowVolatility50,
        is_benchmark=False,
        needs_mood=False,
    ),
    EntrantSpec(
        code="clenow_momentum",
        name="Clenow Momentum",
        description=(
            "Annualised 90-day regression slope x R-squared; ATR risk-parity "
            "sizing; Nifty 50 > 200-day moving average regime gate; weekly "
            "rebalance."
        ),
        factory=ClenowMomentum,
        is_benchmark=False,
        needs_mood=False,
    ),
    EntrantSpec(
        code="dual_momentum",
        name="Dual Momentum",
        description=(
            "Antonacci-style dual momentum: Nifty 50 vs Midcap 150 vs a "
            "liquid/gold proxy by 12-month return, holding the winner or cash "
            "if absolute momentum is negative; monthly rebalance."
        ),
        factory=DualMomentum,
        is_benchmark=False,
        needs_mood=False,
    ),
    EntrantSpec(
        code="mom_regime",
        name="Momentum Regime",
        description=(
            "nifty200_mom30's selection, fully to cash in Risk-off mood "
            "(M3e R-C); weekly rebalance."
        ),
        factory=MomRegime,
        is_benchmark=False,
        needs_mood=True,
    ),
    EntrantSpec(
        code="nifty50_bh",
        name="Nifty 50 Buy & Hold",
        description="The Nifty 50 index series itself -- the benchmark every slot is read against.",
        factory=Nifty50BuyAndHold,
        is_benchmark=True,
        needs_mood=False,
    ),
)
