"""ISIN-successions Task 5's exit measurement: one entrant, one window, read-only.

Committed by the fix wave after the whole-branch review (D-4): the copy that
produced the Task 5 table in
`docs/superpowers/notes/2026-12-05-isin-successions-rulings.md` lived in the
git-ignored SDD ledger and would have been deleted with it. Re-run it rather
than trusting a quoted figure.

Usage, from `backend/` (one JSON object on stdout)::

    uv run python scripts/successions_exit_measure.py <entrant> <start> <end>
    uv run python scripts/successions_exit_measure.py nifty200_mom30 2018-01-01 2026-12-07

`<entrant>` is one of `nifty200_mom30`, `midcap150_mom50`, `lowvol50`,
`clenow_momentum`, `dual_momentum`, `mom_regime`, or `nifty50_bh` (the benchmark, scored
with `score_curve`). Task 5 ran 17 (entrant, start) pairs, two at a time; a
ten-year `clenow_momentum` run takes several minutes.

**Safety.** One `SET TRANSACTION READ ONLY` transaction with a 120 s statement
timeout, rolled back. `candles_daily` is read only by primary key (one bar
per call); never an `IN` list (the 2026-12-05 OOM). It reads
`instrument_successions` directly for its classification, which is fine for
a measurement script outside `trading` (S-J governs `trading`).

**What it measures**, against the stored tables, no overlay. The simulation
is `run_simulation`'s own body, with `_equity` wrapped to snapshot the book
at each day's close (no behaviour changed). It reaches into `backtest`'s
private `_Simulation`, `_trading_days`, `_bars` and `_last_close`: if those
move, this script is what breaks, not the engine.

R10 (a): a position held at `end` with no bar in the last 5 sessions; classified
by `instrument_successions` (any status). FAIL only if an `active` successor exists.
R10 (b): a position held at the close of day k-1 whose adjusted close moved
more than 35 % from its previous bar to day k. EXEMPT when both bars are the
same listing and NSE's raw `prev_close` on day k equals that listing's raw
close on the previous bar (NSE states no action applied). A switch day is
never exempt (the successor's prev_close always equals the old raw close).
Frozen (the plan's metric): held at `end` with a `no_fill_bar` decline dated
after its last fill; valued at the book's adjusted last close / final equity.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from collections import Counter
from datetime import date
from decimal import Decimal

from sqlalchemy import select, text

from paperbull.config import get_settings
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.instruments.successions import chain_members
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.research import backtest as bt
from paperbull.research.entrants.clenow_momentum import CLENOW_MOMENTUM
from paperbull.research.entrants.dual_momentum import DUAL_MOMENTUM
from paperbull.research.entrants.lowvol50 import LOWVOL50
from paperbull.research.entrants.mom_regime import MOM_REGIME
from paperbull.research.entrants.momentum import MIDCAP150_MOM50, NIFTY200_MOM30
from paperbull.research.entrants.nifty50_bh import SERIES_KEY
from paperbull.research.pit import PointInTimeData
from paperbull.trading.charge_repository import rates_for

ENTRANTS = {
    "nifty200_mom30": NIFTY200_MOM30,
    "midcap150_mom50": MIDCAP150_MOM50,
    "lowvol50": LOWVOL50,
    "clenow_momentum": CLENOW_MOMENTUM,
    "dual_momentum": DUAL_MOMENTUM,
    "mom_regime": MOM_REGIME,
}
MOVE = Decimal("0.35")


async def _raw(session, instrument_id: int, day: date):
    row = (
        await session.execute(
            select(CandleDaily.close, CandleDaily.prev_close).where(
                CandleDaily.instrument_id == instrument_id, CandleDaily.trade_date == day
            )
        )
    ).first()
    return None if row is None else (row[0], row[1])


async def _member_on(session, members: list[int], day: date):
    for m in members:
        raw = await _raw(session, m, day)
        if raw is not None:
            return m, raw
    return None, None


async def _names(session, ids):
    if not ids:
        return {}
    rows = await session.execute(
        select(Instrument.id, Instrument.symbol, Instrument.isin).where(
            Instrument.id.in_(list(ids))
        )
    )
    return {i: f"{s}({isin})" for i, s, isin in rows.tuples()}


async def _succession_out(session, instrument_id: int):
    row = (
        await session.execute(
            text(
                "SELECT s.successor_id, s.status, s.effective_date, n.symbol "
                "FROM instrument_successions s JOIN instruments n ON n.id = s.successor_id "
                "WHERE s.predecessor_id = :i"
            ),
            {"i": instrument_id},
        )
    ).first()
    return None if row is None else tuple(row)


async def benchmark(session, start: date, end: date) -> dict:
    t0 = time.monotonic()
    pit = PointInTimeData(session, end)
    series = await pit.index_series(SERIES_KEY, 6000)
    curve = [(p.trade_date, p.value) for p in series if p.trade_date >= start]
    r = bt.score_curve(curve)
    return {
        "entrant": "nifty50_bh",
        "start": str(start),
        "end": str(curve[-1][0]),
        "cagr": r.cagr_after_costs,
        "max_dd": r.max_drawdown,
        "sharpe": r.sharpe,
        "points": len(curve),
        "wall_s": round(time.monotonic() - t0, 1),
    }


async def simulate(session, code: str, start: date, end: date) -> dict:
    strategy = ENTRANTS[code]
    rates = await rates_for(session, end)
    t0 = time.monotonic()
    days = await bt._trading_days(session, start, end)
    sim = bt._Simulation(session, strategy, days=days, rates=rates, initial_cash=bt.INITIAL_CASH)
    snaps: dict[date, dict[int, Decimal]] = {}
    original = sim._equity

    def hooked(cash, positions, day):
        snaps[day] = {i: p.qty for i, p in positions.items() if p.qty > 0}
        return original(cash, positions, day)

    sim._equity = hooked  # type: ignore[method-assign]
    run = await sim.run()
    wall = time.monotonic() - t0
    r = run.result
    final_equity = run.equity_curve[-1][1]
    end_day = days[-1]
    held_end = snaps[end_day]

    declines = Counter((d.reason, d.held > 0) for d in run.declines)
    last_fill: dict[int, date] = {}
    for f in run.fills:
        last_fill[f.instrument_id] = max(last_fill.get(f.instrument_id, f.trade_date), f.trade_date)

    # Frozen (plan's metric) and stale (R10 a)
    last5 = set(days[-5:])
    frozen, stale = [], []
    for iid, qty in held_end.items():
        bars = sim._bars.get(iid, {})
        close = sim._last_close(iid, end_day) or Decimal(0)
        value = qty * close
        nfb_after = [
            d
            for d in run.declines
            if d.instrument_id == iid
            and d.reason == bt.DeclineReason.NO_FILL_BAR
            and d.trade_date > last_fill.get(iid, date.min)
        ]
        last_bar = max(bars) if bars else None
        if nfb_after:
            frozen.append((iid, value, last_bar, len(nfb_after)))
        if not any(d in bars for d in last5):
            stale.append((iid, value, last_bar))

    # R10 (b): held at the close of day k-1 through a > 35 % move to day k
    moves = []
    for k in range(1, len(days)):
        prev_held = snaps.get(days[k - 1], {})
        for iid in prev_held:
            bars = sim._bars.get(iid, {})
            bar = bars.get(days[k])
            if bar is None:
                continue
            earlier = [d for d in bars if d < days[k]]
            if not earlier:
                continue
            pday = max(earlier)
            ratio = bar.close / bars[pday].close
            if abs(ratio - 1) > MOVE:
                moves.append((iid, days[k], pday, ratio))

    classified_moves = []
    for iid, day, pday, ratio in moves:
        members = [link.instrument_id for link in await chain_members(session, iid)]
        m_now, raw_now = await _member_on(session, list(reversed(members)), day)
        m_prev, raw_prev = await _member_on(session, list(reversed(members)), pday)
        same = m_now is not None and m_now == m_prev
        continuous = same and raw_now[1] is not None and raw_now[1] == raw_prev[0]
        classified_moves.append(
            {
                "id": iid,
                "day": str(day),
                "prev_day": str(pday),
                "move": float(ratio - 1),
                "member_now": m_now,
                "member_prev": m_prev,
                "raw_close_prev": str(raw_prev[0]) if raw_prev else None,
                "raw_prev_close_now": str(raw_now[1]) if raw_now else None,
                "verdict": "exempt(prev_close continuous)"
                if continuous
                else ("FAIL(switch)" if not same else "FAIL(prev_close states an adjustment)"),
            }
        )

    ids = {i for i, *_ in frozen} | {i for i, *_ in stale} | {m["id"] for m in classified_moves}
    names = await _names(session, ids)
    stale_out = []
    for iid, value, last_bar in stale:
        succ = await _succession_out(session, iid)
        if succ is None:
            cls = "no successor (delisting/merger: reported)"
            verdict = "report"
        elif succ[1] == "active":
            cls = f"ACCEPTED successor {succ[0]} {succ[3]} eff {succ[2]}"
            verdict = "FAIL"
        else:
            cls = f"{succ[1]} successor {succ[0]} {succ[3]} eff {succ[2]}"
            verdict = "report(needs_factor)"
        stale_out.append(
            {
                "id": iid,
                "name": names.get(iid),
                "share": float(value / final_equity),
                "last_bar": str(last_bar),
                "class": cls,
                "verdict": verdict,
            }
        )
    for m in classified_moves:
        m["name"] = names.get(m["id"])
    frozen_share = sum((v for _, v, *_ in frozen), Decimal(0)) / final_equity
    stale_share = sum((v for _, v, _ in stale), Decimal(0)) / final_equity
    return {
        "entrant": code,
        "start": str(start),
        "end": str(end_day),
        "cagr": r.cagr_after_costs,
        "max_dd": r.max_drawdown,
        "sharpe": r.sharpe,
        "turnover": r.turnover,
        "cost_drag": r.cost_drag,
        "trades": r.trades,
        "final_equity": str(final_equity),
        "declines": {f"{reason}|held={h}": n for (reason, h), n in sorted(declines.items())},
        "frozen_share": float(frozen_share),
        "frozen": [
            {
                "id": i,
                "name": names.get(i),
                "share": float(v / final_equity),
                "last_bar": str(lb),
                "nfb_after_last_fill": n,
            }
            for i, v, lb, n in frozen
        ],
        "stale_share": float(stale_share),
        "stale": stale_out,
        "r10a_fail": [s for s in stale_out if s["verdict"] == "FAIL"],
        "r10b_moves": classified_moves,
        "r10b_fail": [m for m in classified_moves if m["verdict"].startswith("FAIL")],
        "held_at_end": len(held_end),
        "wall_s": round(wall, 1),
    }


async def main() -> None:
    code, start, end = sys.argv[1], date.fromisoformat(sys.argv[2]), date.fromisoformat(sys.argv[3])
    engine = make_engine(get_settings().database_url)
    try:
        async with make_sessionmaker(engine)() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            await session.execute(text("SET LOCAL statement_timeout = '120s'"))
            try:
                if code == "nifty50_bh":
                    out = await benchmark(session, start, end)
                else:
                    out = await simulate(session, code, start, end)
            finally:
                await session.rollback()
    finally:
        await engine.dispose()
    print(json.dumps(out))


if __name__ == "__main__":
    asyncio.run(main())
