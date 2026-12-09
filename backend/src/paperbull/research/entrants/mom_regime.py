"""§5.7's `mom_regime`: `nifty200_mom30`'s selection, fully to cash in Risk-off.

§5.7's row: *"`nifty200_mom30` selection, scaled to cash in Risk-off mood"*.
M3c deferred it because no mood existed. M3b built `market_mood_daily`, scored
continuously from 2022-01-03, and this entrant reads it through
`PointInTimeData.mood()`.

**"Scaled to cash" means weight 0 (the owner, 2026-12-05; M3e R-C).** In
`risk_off`, `select` returns `[]`, and the shared planner (`plan_rebalance`)
then removes every holding whole. In `neutral` and `risk_on` it returns
`nifty200_mom30`'s selection. Nothing in between: no half weight, no
scaling by the score.

**Which selection: the half-year's, held all half-year.** `nifty200_mom30`
rebalances semiannually, so its book through a half-year is what it chose on
that half-year's first market session. `mom_regime` holds that same
selection, asking the replica through an accessor rewound to that session
(`PointInTimeData.rewind`), never at `as_of`. So two weeks of one half-year
return the same names, and only the regime decides whether they are held.
The first session is a market session, a date with a daily candle, not
1 January or 1 July. Because the date comes from the calendar rather than
the backtest window, the answer does not depend on where a window or a live
launch begins.

The scoring is the replica's own: `select` calls `nifty200_mom30.select`.
It is not a copy, so a change to the replica reaches this entrant too.

**Each target is named by the listing trading on `as_of` (T2-R9).** A
basket company can change ISIN after the half-year's first session. The
replica's answer names the listing that traded then, so every id is mapped
through the company's succession chain as of `as_of`
(`PointInTimeData.current_listing`). Before a switch that is the old
listing, and from the switch day the new one, matching the book the engine
holds after migrating the position.

**The timing rule.** The mood for day t is scored at 23:15 IST on t (retry
23:45), from t's close. A rebalance signalled on t reads **t's** row:
- the backtester signals at t's close and fills at t+1's open;
- the live runner (M3e R-H/R-I) signals at 23:50 IST on t, after the mood
  job.

Both read the same row, which is the one the nightly job would have known
at signal time. `mood()` never falls back to an earlier row, and a missing
or unscored day raises `MoodUnavailable`: a backtest stops, and the live
runner stops this portfolio retryably until the day is scored. The test
`test_risk_on_then_risk_off_then_risk_on_buys_sells_everything_and_buys_back`
puts the opposite regime on each rebalance day's neighbours, so a read of
t-1 or t+1 gives a different fill list.

**Weekly, by the plan's default (R-C), kept on Task 2's measurement.** A
weekly cadence reads the regime 52 times a year, against 2 for the
replica's own semiannual cadence. Each weekly rebalance also re-weights the
equal-weight book to its target quantities (M3c's reversal of Ruling 1), and
that turnover is real and is in the figure. The measurement and the ruling
are in `docs/superpowers/notes/2026-12-09-m3e-rulings.md` (T2-R5).

**Stateless.** It reads the regime and the selection afresh on every call
and keeps nothing between calls. It ignores `data.held`: going to cash does
not depend on the book, and the replica does not read it either.
"""

from dataclasses import replace
from datetime import date, timedelta

from paperbull.research.backtest import rebalance_bucket
from paperbull.research.entrants.momentum import NIFTY200_MOM30
from paperbull.research.pit import MoodUnavailable, PointInTimeData, Since
from paperbull.research.strategy import Horizon, RebalanceSchedule, Strategy, TargetPosition
from paperbull.sentiment.mood.score import Regime


def _bucket_start(day: date, schedule: RebalanceSchedule) -> date:
    """The first calendar day of `day`'s bucket under `schedule`.

    Walks back while the previous day is in the same bucket, using
    `rebalance_bucket` itself, so the bucket has one definition. A
    semiannual bucket is at most 184 days long.
    """
    bucket = rebalance_bucket(day, schedule)
    while rebalance_bucket(day - timedelta(days=1), schedule) == bucket:
        day -= timedelta(days=1)
    return day


class MomRegime:
    """§5.7: `nifty200_mom30`'s half-year selection, or cash in Risk-off.

    `inner` is the replica whose selection is held. It defaults to
    `NIFTY200_MOM30`, and a test hands in a spy to see the dated hand-off.
    """

    code = "mom_regime"
    horizon = Horizon.POSITIONAL
    rebalance = RebalanceSchedule.WEEKLY

    def __init__(self, inner: Strategy = NIFTY200_MOM30) -> None:
        self._inner = inner

    async def select(self, as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        """`[]` in Risk-off; otherwise the replica's selection at the first
        market session of `data.as_of`'s bucket under the replica's cadence.

        Raises `MoodUnavailable` when `as_of` has no scored mood. `as_of` is
        accepted for `Strategy` and not read: `data.as_of` is authoritative.
        """
        reading = await data.mood()
        if reading is None:
            raise MoodUnavailable(
                f"no scored market mood for {data.as_of}: mom_regime needs that day's "
                f"regime and never borrows another day's (M3e R-C)"
            )
        if reading.regime is Regime.RISK_OFF:
            return []
        start = _bucket_start(data.as_of, self._inner.rebalance)
        view = await data.rewind(Since(start))
        if view is None:
            raise ValueError(
                f"no market session between {start} and {data.as_of}: the selection "
                f"is taken at the bucket's first session"
            )
        chosen = await self._inner.select(view.as_of, view)
        # T2-R9: the basket was chosen at the half-year's first session; name
        # each company by the listing trading on `as_of`, so an ISIN change
        # since then never leaves a target on a listing that no longer trades.
        return [
            replace(target, instrument_id=await data.current_listing(target.instrument_id))
            for target in chosen
        ]


MOM_REGIME: Strategy = MomRegime()
"""The singleton entrant. It keeps no state between calls (see the module
docstring), so one instance serves every run."""
