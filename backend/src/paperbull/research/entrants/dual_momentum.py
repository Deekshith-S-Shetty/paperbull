"""§5.7's `dual_momentum`: Antonacci-style dual momentum, traded through ETFs.

§5.7's row, verbatim: `dual_momentum | Dual momentum (Antonacci-style) |
Long-term | Monthly: Nifty 50 vs Midcap 150 vs liquid/gold proxy by 12-month
return; hold the winner, cash if absolute momentum negative`. There are two
momentum tests, applied once a month. **Relative** momentum picks the leg with
the highest 12-month return. **Absolute** momentum then holds cash instead if
that winner's return is negative.

**It is a portfolio entrant, run through `run_backtest`, not a scored
series.** §5.7 says every entrant is "a plug-in run through the same data
..., the same cost/slippage model, the same backtester and the same
paper-trading engine". Only `nifty50_bh`'s row says "Index series", and that
row is the benchmark, not a contender for a horizon slot. An earlier version
of this module scored a stitched index rotation through `score_curve`. That
was overruled (M3c Task 7 fix round), for three reasons. Like every
series `score_curve` scores, it reported `turnover=0.0`, a book that never
filled, which Task 8's champion rule disqualifies (`champion.has_traded`),
so the entrant could never win Long-term and nothing would say why. It put a
pre-cost CAGR in a field named `cagr_after_costs`. And it could not hold the live model
portfolio §4.6 gives every entrant. The stitch was deleted rather than kept
alongside, because a second, flattering scoring path is the one a leaderboard
would pick up.

**The three legs, and what each trades.** An index is not tradeable (five
guard sites; the one an entrant meets is `backtest.py`'s `_refuse_if_index`),
so each leg trades an ETF:

| leg | scored from | trades | proxy ISIN |
|---|---|---|---|
| `nifty_50` | `index:nifty_50` series | NIFTYBEES | INF204KB14I2 |
| `midcap_150` | `index:nifty_midcap_150` series | MID150BEES | INF204KB1V68 |
| `gold` | GOLDBEES's own candles | GOLDBEES | INF204KB17I5 |

**Proxies are resolved by ISIN through `data.listing()`, then checked against
`data.universe()`; never by `instrument_id` and never by symbol.** An identity
column is not stable across databases. A symbol can be renamed, and the
universe reports a renamed instrument under its *historical* symbol. An ISIN
is the stable public identifier, **of a listing, not of a fund**: all three
ETFs moved from `INF732E...` to `INF204KB...` on 2019-12-20, when the fund
house changed. The ISINs below are today's. `data.listing(isin)` follows the
reviewed succession back to the listing that traded on `as_of`, so before
2019-12-20 the leg trades `INF732E01011` and its history is the old listing's
(S-D). Read by today's ISIN alone, that history was empty, and the entrant sat
in cash for every month before 2020 (pre-flight 3 of the ISIN-successions
plan).

**The old listings' in-series unit splits come from NSE's ETF feed.**
NIFTYBEES split 10:1 and GOLDBEES 100:1 on 2019-12-19, the old listings' last
session. NSE files ETF actions under `index=mf`, which `corporate_actions`
holds only once `make corporate-actions-history WRITE=1` has run
(ISIN-successions Task 3b); the nightly job keeps it current after
`extended_actions_live` is on. Both actions are filed under the old listings'
own ISINs (`INF732E01011`, `INF732E01102`), so they link exactly, with factors
0.1 and 0.01. **On a database where that write has not run, both the mark and
the signal are wrong:** the candles fall 90 % and 99 % that day unadjusted, a
position held through it is marked down by the same (measured: the book held
GOLDBEES and fell 96.5 %), and the false 99 % fall sits inside gold's 12-month
return for the next 252 sessions, so gold cannot win during 2020. Measured
with the actions overlaid (Task 3b, 2018-01-01 to 2026-12-04): CAGR 0.1510,
max drawdown 0.3198, against -0.2220 / 0.9719 without them.

**Signal and execution use different series on purpose, and the rule is
uniform.** Each leg is scored from the most direct price series of its
underlying that the data holds. For the two equity legs that is the index
itself. Its history is much longer than the ETF's (MID150BEES listed in early
2023), and an official index level carries none of a fund's tracking error,
dividend payouts or unit events. For gold, `market_series` holds no gold price
series, so the ETF's own candles are the series. That is why §5.7 says "proxy"
for that leg and for no other. The two equity returns come from
`level_return` over 253 index points. The gold return comes from
`total_return` over 253 GOLDBEES candles. Both are the same arithmetic, since
`total_return` delegates to `level_return`. A ranking on all three ETFs'
candles was considered and rejected. It would rank the equity legs on fund
prices that any distribution or tracking error moves, which the index itself
does not. It would also leave the Midcap leg unscorable until 2024, a year
after MID150BEES listed, which makes the ineligibility cost below a year
longer than it needs to be.

**The comparison is mildly biased, in a known direction.** Nifty 50 and
Midcap 150 are *price* indices: they exclude their constituents' dividends
(roughly 1-1.5 % a year for Nifty 50). Gold's return is an ETF price net of
its expense ratio (well under 1 %). On balance gold is favoured over the
equity legs by around half a point a year, and every leg looks slightly worse
against the absolute-momentum zero than a total-return version would, so
the entrant goes to cash a little more often. These are market-typical
figures, not measured ones. The data holds no total-return or gold-spot
series that would remove the bias.

**The equity window is counted in index points, not anchored to a date.**
`index_series(key, 253)` returns the last 253 points at or before `as_of`.
A missing point in `market_series` (measured: 5 of 44 candle sessions lack
one, two mid-history and two where the series lags the candles) stretches
the window past 252 sessions, or ends it a day or two before the signal
day. Gold's window is 253 candles that always end on the signal day. So the
legs can be ranked over slightly different spans. The drift makes the
equity signal stale, never early, so there is no look-ahead. Requiring an
index point on `as_of` was rejected: on a day the series lags the candles,
it would drop both equity legs and hand the decision to gold or cash.

**The gold leg depends on the ETF feed being ingested.** `data.candles`
adjusts for corporate actions. Before the Task 3b write, `corporate_actions`
recorded none for GOLDBEES, and its 100:1 split was exactly the unrecorded
unit split this paragraph once warned of. After the write, NSE's `index=mf`
history from 2016-11 is in the table, and the R10 audit (no held one-day move
above 35 %) reads 0 for this entrant over 2018-2026. A unit split NSE never
published in that feed would still go unrecorded.

**The liquid half of "liquid/gold" is excluded, for a measured reason.**
LIQUIDBEES pays its yield as daily dividend units. Its close sits at about
1000 indefinitely: measured at 999.99 to 1000.00 across every stored session.
A 12-month *price* return on it is about 0 by construction, so as a leg it
would be cash at a 0% rate under another name, and the roughly 6-7% the fund
actually earns would stay hidden. Cash here earns 0, so that understatement
applies to every month spent in cash.

**A leg whose proxy cannot be traded on the signal day is ineligible.** It is
never scored and never traded. There are two conditions, and each does
separate work:

- **The proxy's ISIN is not in `data.universe()`.** That is, its listing date
  is known and later than `as_of`.
- **The proxy has no candle on `as_of`.** This is the condition that actually
  bites on this database. `universe_at` admits a NULL `listing_date`, and all
  three ETFs are stored with one (measured). So on a ten-year backfill,
  MID150BEES is *in* the universe in 2016 and simply has no bars. Without
  this check, Midcap would score from its index, be selected, and be
  declined by the backtester as `NO_SIGNAL_BAR`. The entrant would then sit
  a month in cash while a valid Nifty 50 or gold leg went unheld. The check
  also matches the backtester's own rule exactly: a target with no bar on
  the signal day is not sized.

  One consequence is named rather than prevented. A single missed print on the
  winning leg's ETF hands the month to the runner-up, because `select` does
  not read the book (`data.held`, given since M3e Task 1, which left this
  entrant's figures untouched) and so does not "keep what it holds". The same happens on
  a day with no equity bars that falls on a month's first session. One is
  stored: 2026-10-23 holds only a NIFTY 50 index candle, and the backtester's
  calendar still counts it as a session. Measured, the three ETFs have a bar
  on every one of the 39 index days, so transient gaps are rare.

**What that costs:** before MID150BEES listed, this entrant is a two-leg
rotation (Nifty 50 vs gold) under the `dual_momentum` name. Its early-period
CAGR is not what three-leg dual momentum would have earned. The entrant can
only trade what existed, so this is a true cost, not a bias: it never holds
an instrument that could not have been bought.

**The rule, in `pick_winner`, and its four edges.**

1. **Zero is held, not cash.** The spec says "cash if absolute momentum
   *negative*", and zero is not negative, so the test is `best < 0`.
2. **A tie goes to the earlier leg in `LEGS`**: Nifty 50, then Midcap 150,
   then gold. Nifty 50 comes first because it is the larger, less volatile
   index and the Arena's benchmark. `pick_winner` sorts on `(-return,
   priority index)` explicitly and does not rely on the mapping's iteration
   order.
3. **Insufficient history is ineligible, never zero.** A leg with fewer than
   253 points (or 253 candles, for gold) has no 252-session return, and it is
   dropped before the ranking. A zero would compete: it would beat a negative
   leg and be held.
4. **An ineligible leg does not disqualify the others.** The eligible legs
   are ranked among themselves. A leg missing from `priority` raises
   `ValueError`, because it has no defined rank.

**Weight 1, the whole book, and why that is the largest weight that fills.**
`TargetPosition` refuses a weight above 1, so 1 is the ceiling. It fills
(measured, `test_weight_one_fills_on_entry_and_on_rotation`) because
`backtest._target_qty` already sizes against the don't-chase limit grown by
`CASH_BUFFER`, about 2.5% above the signal close. On a rotation day,
`_net_day_orders` returns sells before buys, so the old ETF's proceeds fund
the new one. **The cost:** that buffer is the entire margin. If the ETF
being sold gaps down at the rotation open by about **2.2%** or more, its
proceeds no longer cover the new buy. (On a 250 close: a 244.75 open, a
2.1% gap, rotates; a 244.50 open, 2.2%, does not.) The buy is then declined
`CASH`, and the entrant sits in cash until the next monthly rebalance. A
lower weight would widen the margin by leaving more of the book in 0% cash,
which taxes every month to insure a few.
`test_a_rotation_after_a_gap_down_is_declined_for_cash` asserts both sides
of that boundary.

**Weight 1 is not the whole book, and holding it costs a trade a month
(Ruling 58).** The same buffered denominator that makes weight 1 fill means
`_target_qty` sizes a weight-1 position to about 97.5% of equity, so the
book carries a ~2.5% cash buffer -- and since M3c reversed R1, a rebalance
re-weights the name it keeps. So on every monthly rebalance on which the
same leg wins, the book trades to restore that buffer: a `RESIZE` sell
after a rise (paying the ₹15.34 depository charge, as every sell day does),
a `RESIZE` buy after a fall, and a small trim even on a flat month, because
the entry's charges moved equity. That is up to one small fill a month
that "hold the winner" does not suggest, each paying one order's charges.
The whole-branch review measured it as small against the book; no test
asserts a figure for it, so none is quoted here. Accepted, not changed:
suppressing a resize for one entrant would re-open R1 for it, and the
buffer is what makes the rotation fill at all.

**Cadence is `RebalanceSchedule.MONTHLY`, enforced by the backtester.**
`run_backtest` calls `select` on the window's first day and on the first
trading day of each later month (`rebalance_bucket`). A better leg that
appears mid-month is not traded until the next one. The tests check this
through a real `run_backtest`, not by reading the enum.

`horizon = Horizon.LONG_TERM`, as the spec row states.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from paperbull.market_data.series.keys import NIFTY_50, NIFTY_MIDCAP_150
from paperbull.research.factors import TWELVE_MONTH_SESSIONS, level_return, total_return
from paperbull.research.pit import PointInTimeData
from paperbull.research.strategy import Horizon, RebalanceSchedule, Strategy, TargetPosition


@dataclass(frozen=True)
class Leg:
    """One leg: its name, the ETF it trades (by ISIN), and the index series
    that scores it -- `None` meaning the ETF's own candles score it."""

    name: str
    proxy_isin: str
    series_key: str | None


NIFTYBEES_ISIN = "INF204KB14I2"
MID150BEES_ISIN = "INF204KB1V68"
GOLDBEES_ISIN = "INF204KB17I5"

LEGS: tuple[Leg, ...] = (
    Leg("nifty_50", NIFTYBEES_ISIN, NIFTY_50),
    Leg("midcap_150", MID150BEES_ISIN, NIFTY_MIDCAP_150),
    Leg("gold", GOLDBEES_ISIN, None),
)
"""The legs, **in tie-break priority order** (the module docstring's edge 2)."""

_RETURN_LOOKBACK = TWELVE_MONTH_SESSIONS + 1
"""Points (or candles) requested per leg: a 252-session return needs 253."""

_WEIGHT = Decimal("1")
"""The winner's weight: the whole book. See the module docstring."""


@dataclass(frozen=True)
class Pick:
    """The leg `winner` chose and the proxy instrument it trades."""

    leg: str
    instrument_id: int


def pick_winner(returns: Mapping[str, Decimal | None], priority: Sequence[str]) -> str | None:
    """The leg to hold, or `None` for cash.

    `None` returns are ineligible and dropped. Among the rest, the highest
    return wins. An exact tie goes to the leg earlier in `priority`. If the
    winner's return is negative (strictly: zero is held), the answer is
    cash. No eligible leg also means cash. A key missing from `priority`
    raises `ValueError`, because a leg with no place in the tie-break has no
    defined rank.
    """
    eligible = [(leg, value) for leg, value in returns.items() if value is not None]
    if not eligible:
        return None
    leg, best = min(eligible, key=lambda item: (-item[1], priority.index(item[0])))
    if best < 0:
        return None
    return leg


class DualMomentum:
    """§5.7's `dual_momentum`. See the module docstring for the legs, the
    proxy resolution, the eligibility rule and the weight."""

    code = "dual_momentum"
    horizon = Horizon.LONG_TERM
    rebalance = RebalanceSchedule.MONTHLY

    legs: tuple[Leg, ...] = LEGS

    async def select(self, as_of: date, data: PointInTimeData) -> list[TargetPosition]:
        """The winning leg's ETF at weight 1, or `[]` for cash.

        `as_of` is accepted to satisfy `Strategy`. `data.as_of` is the
        authoritative date (`research/strategy.py`).
        """
        pick = await self.winner(data)
        if pick is None:
            return []
        return [TargetPosition(instrument_id=pick.instrument_id, weight=_WEIGHT)]

    async def winner(self, data: PointInTimeData) -> Pick | None:
        """The leg to hold from `data.as_of`'s close, or `None` for cash."""
        listed = {member.instrument_id for member in await data.universe()}
        returns: dict[str, Decimal | None] = {}
        instruments: dict[str, int] = {}
        for leg in self.legs:
            instrument_id = await data.listing(leg.proxy_isin)
            returns[leg.name] = None
            if instrument_id is None or instrument_id not in listed:
                continue  # not listed as of `as_of`: never scored, never traded
            instruments[leg.name] = instrument_id
            returns[leg.name] = await self._twelve_month_return(leg, instrument_id, data)
        name = pick_winner(returns, [leg.name for leg in self.legs])
        return None if name is None else Pick(leg=name, instrument_id=instruments[name])

    async def _twelve_month_return(
        self, leg: Leg, instrument_id: int, data: PointInTimeData
    ) -> Decimal | None:
        """The leg's 252-session return, or `None` when it is ineligible.
        This includes the case where its proxy has no bar on `as_of`."""
        candles = await data.candles(
            instrument_id, lookback=1 if leg.series_key is not None else _RETURN_LOOKBACK
        )
        if not candles or candles[-1].trade_date != data.as_of:
            return None  # the proxy cannot be traded on the signal day
        if leg.series_key is None:
            return total_return(candles, TWELVE_MONTH_SESSIONS)
        points = await data.index_series(leg.series_key, lookback=_RETURN_LOOKBACK)
        return level_return([point.value for point in points], TWELVE_MONTH_SESSIONS)


DUAL_MOMENTUM: Strategy = DualMomentum()
"""The singleton entrant. See `entrants/momentum.py`'s identical pattern."""
