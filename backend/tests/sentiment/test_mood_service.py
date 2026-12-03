"""`compute_mood` (Task 7): the one orchestration, and §9.3's own guarantee.

**The fixture.** `_seed_history` writes a deterministic ~5.4-year
(1,400-session) VIX/Nifty history: returns alternate 21-session "calm" and
"rough" blocks (`BLOCK == fit.HORIZON`, restated as a literal below, not
imported -- catalogue B), and `vix_level` is set directly from
`fit.target`'s own output (high where the forward target is roughest, low
where it is calmest) rather than from the block schedule, so the two are
cleanly rank-anti-correlated by construction -- the same binary-variable
trick `test_fit.py` uses, aimed at a *real* `target()` output instead of a
hand-built table. `fit.target`/`fit.walk_forward` are called here only to
*build* the input, never to supply an expected value this file asserts
(that would be reading the answer back from the code under test). This
reliably produces three admitted folds (2020-01-01, 2020-07-01, 2021-01-01)
over sessions starting 2016-01-04 and ending 2021-05-14.

**Breadth never enters these fixtures.** No instrument or candle is ever
seeded, so `compute_breadth` finds no rows and returns `[]` in every test
here except `test_breadth_...`, which is the one short end-to-end path the
plan's own traps ask for -- Decimal breadth over a long fixture is slow,
and every other test needs only the two series `assemble` reads directly.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import SeriesPoint, load_series, upsert_points
from paperbull.platform.clock import FakeClock
from paperbull.sentiment.mood import history
from paperbull.sentiment.mood.fit import HORIZON, fold_in_force, fold_starts, target
from paperbull.sentiment.mood.models import MarketMoodDay, MoodWeights
from paperbull.sentiment.mood.score import Regime
from paperbull.sentiment.mood.service import MoodRun, compute_mood
from tests.trading.test_schema import make_instrument

CLOCK = FakeClock(datetime(2026, 11, 30, 18, 0, tzinfo=UTC))

#: Restated from `fit.py` (catalogue B): a change to the horizon must not
#: be absorbed silently by this fixture's own block length.
_BLOCK = 21
assert _BLOCK == HORIZON


def _weekdays(start: date, n: int) -> list[date]:
    out: list[date] = []
    d = start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _history(
    n: int = 1400, start: date = date(2016, 1, 4)
) -> tuple[list[date], list[Decimal], list[Decimal]]:
    """`n` weekday sessions of closes and a VIX level cleanly rank-anti-

    correlated with `fit.target(closes)`. See the module docstring.
    """
    sessions = _weekdays(start, n)
    closes: list[Decimal] = [Decimal("10000")]
    for i in range(n):
        rough = (i // _BLOCK) % 2 == 1
        pct_move = Decimal("0.04") if rough else Decimal("0.0015")
        sign = 1 if i % 2 == 0 else -1
        closes.append(closes[-1] * (1 + sign * pct_move))
    closes = closes[1:]

    tgt = target(closes)
    defined = sorted(x for x in tgt if x is not None)
    median = defined[len(defined) // 2]
    vix_lo, vix_hi = Decimal("12.00"), Decimal("35.00")
    vix = [vix_hi if (t is not None and t < median) else vix_lo for t in tgt]
    return sessions, closes, vix


async def _seed_history(
    db_session: AsyncSession, sessions: list[date], closes: list[Decimal], vix: list[Decimal]
) -> None:
    await upsert_points(
        db_session,
        [SeriesPoint(keys.NIFTY_50, d, c) for d, c in zip(sessions, closes, strict=True)],
        source="test",
        clock=CLOCK,
    )
    await upsert_points(
        db_session,
        [SeriesPoint(keys.INDIA_VIX, d, v) for d, v in zip(sessions, vix, strict=True)],
        source="test",
        clock=CLOCK,
    )


# --- the no-lookahead guarantee (section 9.3) ---------------------------------


@pytest.mark.parametrize(
    "offset",
    [
        pytest.param(60, id="mid_fold"),
        pytest.param(0, id="at_the_fold_boundary"),
        pytest.param(-1, id="one_session_before_the_fold"),
    ],
)
async def test_truncating_at_t_matches_the_full_run(db_session: AsyncSession, offset: int) -> None:
    """For a t at or near the *second-to-last* fold boundary -- strictly

    before the fixture's last admitted fold (2021-01-01) -- the row
    `compute_mood` gives t must agree whether t's row comes out of one
    *wide* run spanning the whole fixture (whose own `folds` list also
    holds that later fold) or out of a fresh `compute_mood(through=t)`
    call against a database with every row dated after t deleted --
    score, regime, `weights_version`, and the full 6dp breakdown, never
    only the rounded score (a leak that still agrees at 2dp is catalogue
    A's "data after t that cannot move the result"; `_history` keeps
    alternating its calm/rough blocks well past every t tested here, so a
    leak really would pull in more of that alternation and move the 6dp
    percentile, not settle on an unchanged value by coincidence).

    **Comparing against a *wide* run, not another single-day one, is what
    makes "the latest fold regardless of t" detectable at all.** A
    single-day `compute_mood(through=t)` call's own last fold is always
    the correct one for day t by construction (nothing in its own `folds`
    list is ever effective after t), so two single-day calls can never
    witness a day wrongly picking up a fold that will not exist until
    later -- only a wide run, whose `folds` list genuinely holds a fold
    effective *after* t, can.

    **The fold itself is compared whole, not read off one day's `weight`.**
    With a single dominant component, `weight` renormalises to 1.000000
    regardless of the raw `ic` behind it, so a leak that only changes a
    fold's training-set size (e.g. an embargo that admits a few extra
    labels whose own target reads past the fold's effective date) can
    leave every *day-level* field identical while `ic`/`n` themselves
    differ -- exactly catalogue B's "an ordering assertion cannot see a
    scale". Comparing `fold_in_force(...).components` (every
    `ComponentWeight` field, for every one of the 17) closes that gap.

    **All 17 day-level components are compared whole, not just VIX's**
    (Task 7 review, finding 5), and `fii_1d`/`sp500_1d` are seeded too --
    ordinary `market_series` rows -- so two of the sixteen components this
    test previously left at a blanket `insufficient_history` actually
    carry a value and a percentile to compare.
    """
    sessions, closes, vix = _history()
    boundary = fold_starts(sessions)[-2]  # 2020-07-01, strictly before the last fold
    t = sessions[boundary + offset]
    await _seed_history(db_session, sessions, closes, vix)
    await upsert_points(
        db_session,
        [SeriesPoint(keys.FII_NET, d, Decimal("-120.5")) for d in sessions],
        source="test",
        clock=CLOCK,
    )
    await upsert_points(
        db_session,
        [SeriesPoint(keys.SP500, d, Decimal("4500.00") + i) for i, d in enumerate(sessions)],
        source="test",
        clock=CLOCK,
    )

    wide = await compute_mood(
        db_session, CLOCK, through=sessions[-1], start=sessions[0], write=False
    )
    full = next(r for r in wide.results if r.trade_date == t)
    full_fold = fold_in_force(wide.folds, t)

    # Delete every row dated after t -- the truncated environment §9.3 asks for.
    await db_session.execute(
        text("DELETE FROM market_series WHERE trade_date > :t").bindparams(t=t)
    )
    truncated_run = await compute_mood(db_session, CLOCK, through=t, write=False)
    assert truncated_run.results and truncated_run.results[-1].trade_date == t
    truncated = truncated_run.results[-1]
    truncated_fold = fold_in_force(truncated_run.folds, t)

    assert (full.score, full.regime, full.weights_version, full.null_reason) == (
        truncated.score,
        truncated.regime,
        truncated.weights_version,
        truncated.null_reason,
    )
    assert full.components == truncated.components  # all 17, whole
    assert full_fold is not None and truncated_fold is not None
    assert full_fold.effective_from == truncated_fold.effective_from
    assert full_fold.components == truncated_fold.components


async def test_a_past_through_never_writes_a_fold_dated_after_it(
    db_session: AsyncSession,
) -> None:
    """Task 7 review, finding 5: nothing pinned that a past `through`

    (history's own `END=`) cannot store a fold dated after it. The
    sabotage that removed `load_series`'s own upper bound (M4, the
    review's own mutation) fired nowhere in this file -- every downstream
    computation here is already causal by construction (percentiles.py,
    fit.py), so the *day-level* comparisons above cannot see it either.
    This asserts the property directly: run a `write=True` call with
    `through` short of the fixture's own end, and confirm nothing with a
    later `effective_from` is ever written.
    """
    sessions, closes, vix = _history()
    await _seed_history(db_session, sessions, closes, vix)
    boundary = fold_starts(sessions)[-2]
    past_through = sessions[boundary + 5]  # strictly before the last fold

    run = await compute_mood(
        db_session,
        CLOCK,
        through=past_through,
        start=sessions[0],
        write=True,
        refit=True,
    )

    assert run.folds
    assert all(f.effective_from <= past_through for f in run.folds)
    stored = (await db_session.scalars(select(MoodWeights))).all()
    assert stored and all(row.effective_from <= past_through for row in stored)


# --- nightly equals history ---------------------------------------------------


async def test_nightly_day_by_day_matches_one_history_run_across_a_fold_boundary(
    db_session: AsyncSession,
) -> None:
    """`refit=False`, run one day at a time across the last fold boundary,

    must leave `mood_weights` and `market_mood_daily` exactly as a single
    `refit=True` run over the same span would. The nightly loop below
    stands in for `market_mood_sync` itself (a thin calendar/retry wrapper
    around this same `compute_mood` call, covered separately in
    `tests/worker/test_worker.py`) -- the property under test belongs to
    `compute_mood`'s two modes, not to the wrapper.

    **Every stored field is compared, not only `components`** (Task 7
    review, finding 3): `metrics` (`prior_oos_ic`) and `trained_through`
    too, for `mood_weights`, and the day's own `components` breakdown too,
    for `market_mood_daily`. The first draft compared neither, so a
    nightly that wrote a new fold's `prior_oos_ic` as `None` -- T5-R1's own
    named risk, and exactly the reviewer's mutation M5 -- passed unseen
    (data this test's fixture never changes between the two runs is a
    second, independent gap: see
    `test_a_stale_stored_fold_is_scored_as_stored_and_reported` for the
    one case that actually needs two different nights' data to differ).
    """
    sessions, closes, vix = _history()
    await _seed_history(db_session, sessions, closes, vix)
    boundary = fold_starts(sessions)[-1]
    span = sessions[boundary - 10 : boundary + 10]  # straddles the fold boundary

    for day in span:
        await compute_mood(db_session, CLOCK, through=day, write=True, refit=False)

    nightly_weights = {
        row.effective_from: (row.components, row.metrics, row.trained_through)
        for row in (await db_session.scalars(select(MoodWeights))).all()
    }
    nightly_days = {
        row.trade_date: (
            row.score,
            row.regime,
            row.weights_version,
            row.null_reason,
            row.components,
        )
        for row in (await db_session.scalars(select(MarketMoodDay))).all()
    }

    # A fresh database, one `refit=True` call over the identical span.
    await db_session.execute(text("TRUNCATE mood_weights, market_mood_daily"))
    await compute_mood(db_session, CLOCK, through=span[-1], start=span[0], write=True, refit=True)

    history_weights = {
        row.effective_from: (row.components, row.metrics, row.trained_through)
        for row in (await db_session.scalars(select(MoodWeights))).all()
    }
    history_days = {
        row.trade_date: (
            row.score,
            row.regime,
            row.weights_version,
            row.null_reason,
            row.components,
        )
        for row in (await db_session.scalars(select(MarketMoodDay))).all()
    }

    assert nightly_weights == history_weights
    assert len(nightly_weights) >= 2  # at least the fold at the boundary and its predecessor
    # Every fold but the very first ever admitted has a predecessor, so its
    # `prior_oos_ic` is a real number -- `None` here is the reviewer's own
    # mutation M5 (the nightly writing a new fold with `prior_oos_ic=None`).
    by_effective_from = sorted(nightly_weights.items())
    assert all(metrics["prior_oos_ic"] is not None for _, (_, metrics, _) in by_effective_from[1:])
    assert nightly_days == history_days


# --- RULING 13: a stored fold is a point-in-time record ----------------------


async def test_a_stale_stored_fold_is_scored_as_stored_and_reported(
    db_session: AsyncSession,
) -> None:
    """Correcting VIX history after a fold is stored (a stand-in for a

    weekly flow gap-fill, a settled global bar replacing a partial one, or
    a PCR/flow-history rerun) must not silently change what an
    already-scored day's fold was composed with. The next nightly scores
    with the *stored* fold and reports the divergence; it does not fail
    and it does not overwrite (Task 7 review, finding 2; controller's
    RULING 13).
    """
    sessions, closes, vix = _history()
    await _seed_history(db_session, sessions, closes, vix)
    boundary = fold_starts(sessions)[-1]  # 2021-01-01's fold
    d0, d1 = sessions[boundary], sessions[boundary + 1]

    first = await compute_mood(db_session, CLOCK, through=d0, write=True, refit=False)
    assert first.stale_folds == ()
    stored_before = await db_session.get(MoodWeights, d0)
    assert stored_before is not None
    vix_before = next(c for c in stored_before.components if c["key"] == "vix_level")
    # Not a literal read back from the code under test (test-discipline):
    # only the two fields this test's own corruption is designed to flip
    # are asserted as values; the full dict is kept to confirm, later,
    # that storage did not change at all.
    assert vix_before["weight"] == "1.000000" and vix_before["reason"] == "weighted"

    # Correct VIX history for every session before the fold -- degenerate
    # on purpose (a constant), so a fresh refit's own `ic` becomes
    # undefined and its `weight`/`sign` for this exact same fold flip from
    # (1.000000, -1) to (0.000000, 0): a real, unambiguous change, not
    # noise in the sixth decimal (verified against `fit.py` directly
    # while building this fixture, never asserted here as a literal read
    # back from the code under test).
    await upsert_points(
        db_session,
        [SeriesPoint(keys.INDIA_VIX, d, Decimal("12.00")) for d in sessions[:boundary]],
        source="test",
        clock=CLOCK,
    )

    second = await compute_mood(db_session, CLOCK, through=d1, write=True, refit=False)

    assert d0 in second.stale_folds
    # Scored with the *stored* fold -- vix_level is still weighted 1.0 and
    # "scored", never the fresh refit's "unweighted".
    vix_on_d1 = next(c for c in second.results[-1].components if c.key == "vix_level")
    assert vix_on_d1.weight == Decimal("1.000000")
    assert vix_on_d1.status == "scored"
    # And the stored row itself is untouched -- RULING 13 reports, never
    # overwrites.
    stored_after = await db_session.get(MoodWeights, d0)
    assert stored_after is not None
    db_session.expire(stored_after)
    stored_after = await db_session.get(MoodWeights, d0)
    assert next(c for c in stored_after.components if c["key"] == "vix_level") == vix_before


# --- R-C, layer three: a known-fear day ---------------------------------------


async def test_a_known_fear_day_scores_risk_off(db_session: AsyncSession) -> None:
    """After weights are fitted on history where VIX spikes preceded

    volatility, a VIX spike far above anything in the 756-session window
    (plus a nominal FII outflow and breadth collapse, unweighted here but
    present so the fixture reads as the plan describes it) scores < 35 and
    `risk_off`.
    """
    sessions, closes, vix = _history()
    fear_day = sessions[-1] + timedelta(days=7)
    while fear_day.weekday() >= 5:
        fear_day += timedelta(days=1)
    sessions = [*sessions, fear_day]
    closes = [*closes, closes[-1] * Decimal("0.93")]
    vix = [*vix, Decimal("75.00")]  # far above the fixture's historical max of 35
    await _seed_history(db_session, sessions, closes, vix)
    await upsert_points(
        db_session,
        [SeriesPoint(keys.FII_NET, fear_day, Decimal("-4500.0"))],
        source="test",
        clock=CLOCK,
    )

    run = await compute_mood(db_session, CLOCK, through=fear_day, write=False)

    assert run.results[-1].trade_date == fear_day
    assert run.results[-1].score is not None and run.results[-1].score < Decimal(35)
    assert run.results[-1].regime is Regime.RISK_OFF


# --- before any fold exists ---------------------------------------------------


async def test_before_756_observations_every_day_is_warming_up(db_session: AsyncSession) -> None:
    sessions, closes, vix = _history(n=500)  # short of the 756-observation window
    await _seed_history(db_session, sessions, closes, vix)

    run = await compute_mood(db_session, CLOCK, through=sessions[-1], write=False)

    assert run.results[-1].score is None
    assert run.results[-1].null_reason == "warming_up"


async def test_after_warm_up_but_before_the_first_fold_is_no_weights(
    db_session: AsyncSession,
) -> None:
    sessions, closes, vix = _history()
    await _seed_history(db_session, sessions, closes, vix)
    day = sessions[800]  # past the 756-observation warm-up, before 2020-01-01's fold

    run = await compute_mood(db_session, CLOCK, through=day, write=False)

    assert run.results[-1].score is None
    assert run.results[-1].null_reason == "no_weights"


# --- breadth, end to end, one short fixture -----------------------------------


async def test_a_trading_day_with_no_candles_lists_breadth_as_missing_inputs(
    db_session: AsyncSession,
) -> None:
    """The plan's own property, untested until this fix round (Task 7

    review, finding 4): a trading day with no candles scores without the
    four breadth components, which the job detail reports as
    `missing_inputs` -- never `ComponentScore.status == "missing"`, which
    reads `"unweighted"` whenever a component's weight is 0 regardless of
    whether its value exists, and today that is every breadth component.
    No instrument or candle is ever seeded in `_history`'s own fixture, so
    every day here already is "a trading day with no candles" -- this test
    is the one that actually asserts it.
    """
    sessions, closes, vix = _history(n=800)
    await _seed_history(db_session, sessions, closes, vix)
    day = sessions[-1]

    run = await compute_mood(db_session, CLOCK, through=day, write=True)

    missing_inputs = {c.key for c in run.results[-1].components if c.value is None}
    assert {"ad_fraction", "above_50dma", "above_200dma", "nh_nl"} <= missing_inputs


async def test_breadth_is_computed_stored_and_merged_for_the_composed_range(
    db_session: AsyncSession,
) -> None:
    """The one short fixture that actually exercises `compute_breadth`/

    `store_breadth` through `compute_mood`, per the plan's own trap
    ("breadth on a long fixture is slow in Decimal"). Two instruments, two
    days, both advancing on day 2 -- `ad_fraction` is then exactly 1.0, a
    hand-computable literal, independent of `breadth.py`'s own arithmetic.
    """
    day1, day2 = date(2024, 1, 2), date(2024, 1, 3)
    a = await make_instrument(db_session, symbol="BRDA", isin="INEBRDA01010")
    b = await make_instrument(db_session, symbol="BRDB", isin="INEBRDB01010")

    from paperbull.market_data.candles.models import CandleDaily

    for instrument, c1, c2 in ((a, "100.0000", "110.0000"), (b, "100.0000", "105.0000")):
        for day, close in ((day1, c1), (day2, c2)):
            db_session.add(
                CandleDaily(
                    instrument_id=instrument.id,
                    trade_date=day,
                    open=Decimal(close),
                    high=Decimal(close),
                    low=Decimal(close),
                    close=Decimal(close),
                    prev_close=Decimal(close),
                    volume=1,
                    turnover=Decimal(close),
                    source="test",
                )
            )
    await db_session.flush()
    await upsert_points(
        db_session,
        [
            SeriesPoint(keys.NIFTY_50, day1, Decimal("20000")),
            SeriesPoint(keys.NIFTY_50, day2, Decimal("20100")),
        ],
        source="test",
        clock=CLOCK,
    )
    await db_session.commit()

    run = await compute_mood(db_session, CLOCK, through=day2, start=day2, write=True)

    assert run.results[-1].trade_date == day2
    ad_fraction = next(c for c in run.results[-1].components if c.key == "ad_fraction")
    assert ad_fraction.value == Decimal("1.000000")  # both advanced: 2/2

    stored = await load_series(db_session, [keys.BREADTH_ADV_FRAC], day2, day2)
    assert stored[keys.BREADTH_ADV_FRAC][0].value == Decimal("1.000000")


# --- the dry run's own guard (sabotage table's last row) ----------------------


async def test_a_dry_run_is_refused_even_if_compute_mood_tried_to_write(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run_history`'s `SET TRANSACTION READ ONLY` is the second line of

    defence: even a `compute_mood` that ignored `write=False` outright (the
    fake below) cannot actually write, because Postgres itself refuses the
    insert inside a read-only transaction. This is what the sabotage
    table's last row (removing the `READ ONLY` statement) must break.
    """

    async def fake_compute_mood(session, clock, *, through, start=None, write, refit=False):
        await session.execute(
            text(
                "INSERT INTO mood_weights (effective_from, method, horizon, trained_through, "
                "components, metrics, fitted_at) VALUES "
                "(:d, 'x', 21, NULL, '[]'::jsonb, '{}'::jsonb, :now)"
            ).bindparams(d=date(2099, 1, 1), now=datetime(2099, 1, 1, tzinfo=UTC))
        )
        return MoodRun((), ())

    monkeypatch.setattr(history, "compute_mood", fake_compute_mood)

    with pytest.raises(Exception, match=r"(?i)read-only"):
        await history.run_history(
            db_session, CLOCK, start=date(2020, 1, 1), end=date(2020, 1, 2), write=False
        )


# --- RULING 16: a windowed repair never rewrites a fold ----------------------


async def _stored_state(
    db_session: AsyncSession,
) -> tuple[dict[date, tuple[object, ...]], dict[date, tuple[object, ...]]]:
    db_session.expire_all()
    weights = {
        row.effective_from: (row.components, row.metrics, row.trained_through)
        for row in (await db_session.scalars(select(MoodWeights))).all()
    }
    days = {
        row.trade_date: (row.score, row.regime, row.weights_version, row.null_reason)
        for row in (await db_session.scalars(select(MarketMoodDay))).all()
    }
    return weights, days


async def _stored_then_stale(db_session: AsyncSession) -> list[date]:
    """Store three folds and the eleven sessions around the 2021-01-01 fold,

    then make every stored fold stale: VIX before that fold becomes a
    constant, so a fresh refit of any of the three weights nothing.
    """
    sessions, closes, vix = _history()
    await _seed_history(db_session, sessions, closes, vix)
    boundary = fold_starts(sessions)[-1]
    span = sessions[boundary - 5 : boundary + 6]
    await compute_mood(db_session, CLOCK, through=span[-1], start=span[0], write=True, refit=True)
    await upsert_points(
        db_session,
        [SeriesPoint(keys.INDIA_VIX, d, Decimal("12.00")) for d in sessions[:boundary]],
        source="test",
        clock=CLOCK,
    )
    return span


async def test_a_windowed_repair_rescores_only_its_window_with_the_stored_folds(
    db_session: AsyncSession,
) -> None:
    """M2: `make mood-history START=... WRITE=1` used to refit, rewriting

    every fold while rescoring only `[START, END]`, so the days before START
    kept scores from folds the record no longer held. Now the folds and the
    days before START are untouched, the window is scored with the stored
    folds (VIX weighted 1, so a score, not the fresh refit's
    `all_unweighted`), and the staleness is reported.
    """
    span = await _stored_then_stale(db_session)
    weights_before, days_before = await _stored_state(db_session)
    assert len(weights_before) == 3 and len(days_before) == 11

    run = await history.run_history(db_session, CLOCK, start=span[8], end=span[-1], write=True)

    assert date(2021, 1, 1) in run.stale_folds
    weights_after, days_after = await _stored_state(db_session)
    assert weights_after == weights_before
    assert {d: days_after[d] for d in span[:8]} == {d: days_before[d] for d in span[:8]}
    for day in span[8:]:
        score, _, version, null_reason = days_after[day]
        assert (version, null_reason) == (date(2021, 1, 1), None)
        assert score is not None


async def test_a_full_run_rewrites_the_stale_folds_and_rescores_every_day(
    db_session: AsyncSession,
) -> None:
    """The other half of RULING 16: with no START the run refits, rewrites

    every fold, and rescores every session -- including the days before the
    span, which now read the rewritten folds' `all_unweighted`.
    """
    span = await _stored_then_stale(db_session)
    weights_before, _ = await _stored_state(db_session)

    run = await history.run_history(db_session, CLOCK, start=None, end=span[-1], write=True)

    assert run.stale_folds == ()
    weights_after, days_after = await _stored_state(db_session)
    assert set(weights_after) == set(weights_before)
    assert all(weights_after[k] != weights_before[k] for k in weights_before)
    # Every session from 2016-01-04 through span[-1]: 2021-01-01 is the
    # 1,305th weekday (index 1304) and span[-1] is five sessions later.
    assert len(days_after) == 1310
    for day in (span[0], span[-1]):
        assert days_after[day] == (
            None,
            None,
            date(2021, 1, 1) if day >= date(2021, 1, 1) else date(2020, 7, 1),
            "all_unweighted",
        )


async def test_a_refit_refuses_a_start_and_writes_nothing(db_session: AsyncSession) -> None:
    span = await _stored_then_stale(db_session)
    before = await _stored_state(db_session)

    with pytest.raises(history.RefitNeedsFullRun):
        await history.run_history(
            db_session, CLOCK, start=span[8], end=span[-1], write=True, refit=True
        )

    assert await _stored_state(db_session) == before


def test_the_command_line_refuses_refit_with_a_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "sys.argv", ["history", "--refit", "--start", "2026-11-20", "--end", "2026-12-01"]
    )
    with pytest.raises(SystemExit) as exc:
        history.main()
    assert exc.value.code == 2


def test_a_zero_weight_components_sign_flip_is_not_staleness() -> None:
    """Review L2. Stored ICs for unweighted components sit as close to zero as
    0.000562, so a refit can flip their sign with nothing the score reads
    changing. Only a weight change, or a flip on a weighted component, is
    stale."""
    from datetime import date as _date

    from paperbull.sentiment.mood.fit import ComponentWeight, FoldWeights
    from paperbull.sentiment.mood.service import _fold_signature

    def fold(vix_sign: int, pcr_sign: int, vix_weight: str = "1.000000") -> FoldWeights:
        return FoldWeights(
            effective_from=_date(2026, 7, 1),
            trained_through=_date(2026, 5, 29),
            method="spearman_ic_v1",
            components=(
                ComponentWeight(
                    "vix_level",
                    Decimal("-0.59"),
                    1591,
                    Decimal("0.23"),
                    vix_sign,
                    Decimal(vix_weight),
                    "weighted",
                ),
                ComponentWeight(
                    "pcr",
                    Decimal("0.000562"),
                    1591,
                    Decimal("0.23"),
                    pcr_sign,
                    Decimal("0.000000"),
                    "below_noise_floor",
                ),
            ),
            prior_oos_ic=None,
        )

    assert _fold_signature(fold(-1, 1)) == _fold_signature(fold(-1, -1))
    assert _fold_signature(fold(-1, 1)) != _fold_signature(fold(1, 1))
    assert _fold_signature(fold(-1, 1)) != _fold_signature(fold(-1, 1, vix_weight="0.900000"))
