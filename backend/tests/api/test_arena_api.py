"""`GET /arena`, `GET /arena/strategies/{code}` (M3e Task 8).

**Why this file lives under `tests/api/`, not `tests/recommendations/
test_routes.py` as the plan's own file list names (T8-R10).** Every other
route in this codebase is tested from here, through the `api` fixture
(`tests/api/conftest.py`'s `ApiHarness`) that spins up `create_app` behind
an `httpx.AsyncClient` -- `test_mood_api.py`, `test_trading_api.py`,
`test_auth_api.py`, `test_system_api.py` -- and that fixture is not
importable from `tests/recommendations/` without reaching back across the
test tree. Following the tree's own convention over the plan's literal
path is the "verify every interface against the tree, not the plan" rule
the dispatch states; the plan's path predates this codebase's settled
layout for API-route tests. *Cost if wrong:* a reviewer searching for
"Task 8's route tests" under `tests/recommendations/` finds nothing;
anyone grepping `tests/api/` (where eight sibling route-test files already
live) finds this immediately.

Every expected figure is a literal computed by hand from the fixture,
never read back from `routes.py` -- test-discipline.md's own rule.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.platform.clock import FakeClock
from paperbull.recommendations.arena.repository import (
    BacktestRow,
    StrategyRow,
    append_champion,
    upsert_backtest,
    upsert_strategies,
)
from tests.api.conftest import ApiHarness, signup
from tests.recommendations.arena_fixtures import ist
from tests.recommendations.test_live import D0, D1, D2, _booked, _fill, _model, _snap

CLOCK = FakeClock(datetime(2026, 12, 12, 18, 0, tzinfo=UTC))
START = date(2022, 1, 3)
END = date(2026, 12, 9)

ZERO = Decimal("0")


async def _seed_strategy(
    db: AsyncSession,
    code: str,
    horizon: str,
    *,
    cagr: str,
    drawdown: str,
    turnover: str = "1.0000000000",
    cost_drag: str = "0.0050000000",
    trades: int = 5,
    final_selection_empty: bool = False,
    calendar_returns: list[dict[str, Any]] | None = None,
    declines: list[dict[str, Any]] | None = None,
    equity_curve: list[tuple[date, Decimal]] | None = None,
    window_kind: str = "oos",
    oos_start: date = START,
    oos_end: date = END,
) -> int:
    await upsert_strategies(
        db,
        [
            StrategyRow(
                code=code,
                name=f"{code} display name",
                horizon=horizon,
                rebalance="monthly",
                description=f"{code} description",
                is_ml=False,
                enabled=True,
            )
        ],
        clock=CLOCK,
    )
    return await upsert_backtest(
        db,
        BacktestRow(
            strategy_code=code,
            window_kind=window_kind,
            data_snapshot_date=oos_end,
            oos_start=oos_start,
            oos_end=oos_end,
            cagr=Decimal(cagr),
            max_drawdown=Decimal(drawdown),
            recovery_days=10,
            recovered=True,
            volatility=ZERO,
            sharpe=ZERO,
            hit_rate=ZERO,
            avg_win=ZERO,
            avg_loss=ZERO,
            turnover=Decimal(turnover),
            cost_drag=Decimal(cost_drag),
            trades=trades,
            final_selection_empty=final_selection_empty,
            calendar_returns=calendar_returns or [{"year": 2022, "return": -0.1, "partial": True}],
            declines=declines or [{"reason": "dont_chase", "held_positive": False, "count": 3}],
            equity_curve=equity_curve
            or [(oos_start, Decimal("1000000.00")), (oos_end, Decimal("1100000.00"))],
        ),
        clock=CLOCK,
    )


async def _champion(
    db: AsyncSession,
    *,
    horizon: str,
    ranking: str,
    code: str | None,
    since: date | None,
    backtest_id: int | None,
    holds_cash: str = "false",
) -> None:
    await append_champion(
        db,
        horizon=horizon,
        ranking=ranking,
        strategy_code=code,
        since=since,
        decided_at=CLOCK.now(),
        basis="walk_forward",
        backtest_id=backtest_id,
        rationale=(
            {"holds_cash": holds_cash, "cagr": "0"} if code is not None else {"reason": "none"}
        ),
    )


# ------------------------------------------------------------------------- auth --


async def test_401_without_a_session(api: ApiHarness) -> None:
    resp = await api.client.get("/api/v1/arena")
    assert resp.status_code == 401
    resp2 = await api.client.get("/api/v1/arena/strategies/nifty200_mom30")
    assert resp2.status_code == 401


# --------------------------------------------------------------------- empty state --


async def test_empty_database_gives_empty_rows_and_curves(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "empty@example.com")
    resp = await api.client.get("/api/v1/arena")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body == {
        "mode": "backtest",
        "ranking": "default",
        "window": {"kind": "oos", "start": "2022-01-03", "end": None},
        "rows": [],
        "curves": {"base_date": None, "series": [], "benchmark": []},
        "extended": {
            "window": {"kind": "extended", "start": "2018-01-01", "end": None},
            "rows": [],
        },
    }


# -------------------------------------------------------------------- query guards --


async def test_an_invalid_query_parameter_is_422(api: ApiHarness) -> None:
    await signup(api.client, "guard@example.com")
    for params in (
        {"horizon": "nonsense"},
        {"ranking": "nonsense"},
        {"mode": "nonsense"},
    ):
        resp = await api.client.get("/api/v1/arena", params=params)
        assert resp.status_code == 422, (params, resp.text)


# -------------------------------------------------------------------- backtest mode --


async def test_rows_are_ranked_by_cagr_within_their_own_slot(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    """Three positional entrants, one long-term, one benchmark. Rank is

    computed **within** each horizon slot: the long-term entrant is rank 1
    in its own slot even though its CAGR (0.09) is lower than the top
    positional entrant's (0.15)."""
    await signup(api.client, "rank@example.com")
    await _seed_strategy(db_session, "midcap150_mom50", "positional", cagr="0.15", drawdown="0.28")
    await _seed_strategy(db_session, "nifty200_mom30", "positional", cagr="0.11", drawdown="0.34")
    await _seed_strategy(db_session, "clenow_momentum", "positional", cagr="0.04", drawdown="0.16")
    await _seed_strategy(db_session, "lowvol50", "long_term", cagr="0.09", drawdown="0.15")
    await _seed_strategy(db_session, "nifty50_bh", "benchmark", cagr="0.08", drawdown="0.16")
    await db_session.commit()

    resp = await api.client.get("/api/v1/arena")
    assert resp.status_code == 200, resp.text
    rows = {r["code"]: r for r in resp.json()["rows"]}
    assert rows["midcap150_mom50"]["rank"] == 1
    assert rows["nifty200_mom30"]["rank"] == 2
    assert rows["clenow_momentum"]["rank"] == 3
    assert rows["lowvol50"]["rank"] == 1  # its own slot, alone
    assert rows["nifty50_bh"]["rank"] is None


async def test_an_over_limit_entrant_is_listed_with_constraint_met_false(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    """Sabotage witness ("hide over-limit rows"): §5.7's default view never

    removes an entrant whose drawdown exceeds 25 %, it only flags it."""
    await signup(api.client, "overlimit@example.com")
    await _seed_strategy(db_session, "midcap150_mom50", "positional", cagr="0.15", drawdown="0.28")
    await _seed_strategy(db_session, "clenow_momentum", "positional", cagr="0.04", drawdown="0.16")
    await db_session.commit()

    resp = await api.client.get("/api/v1/arena")
    rows = {r["code"]: r for r in resp.json()["rows"]}
    assert set(rows) == {"midcap150_mom50", "clenow_momentum"}
    assert rows["midcap150_mom50"]["constraint_met"] is False
    assert rows["midcap150_mom50"]["max_drawdown"] == "0.2800000000"
    assert rows["clenow_momentum"]["constraint_met"] is True


async def test_the_champion_marker_is_read_from_strategy_champions_never_recomputed(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    """Sabotage witness ("recompute the champion in the route"): the

    stored champion names `clenow_momentum`, not `midcap150_mom50`, even
    though the latter's CAGR is higher -- hysteresis retained the
    incumbent, which a route that compared CAGRs itself could never
    reproduce from this response alone."""
    await signup(api.client, "champ@example.com")
    await _seed_strategy(db_session, "midcap150_mom50", "positional", cagr="0.15", drawdown="0.10")
    bt_id = await _seed_strategy(
        db_session, "clenow_momentum", "positional", cagr="0.04", drawdown="0.16"
    )
    await _champion(
        db_session,
        horizon="positional",
        ranking="default",
        code="clenow_momentum",
        since=date(2026, 6, 1),
        backtest_id=bt_id,
        holds_cash="false",
    )
    await db_session.commit()

    resp = await api.client.get("/api/v1/arena")
    rows = {r["code"]: r for r in resp.json()["rows"]}
    assert rows["clenow_momentum"]["is_champion"] is True
    assert rows["clenow_momentum"]["champion_since"] == "2026-06-01"
    assert rows["midcap150_mom50"]["is_champion"] is False
    assert rows["midcap150_mom50"]["champion_since"] is None


async def test_the_champions_own_holds_cash_is_read_from_the_stored_rationale(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    """The stored backtest says `final_selection_empty=False` (it traded),

    but the champion's own rationale says `holds_cash=true` -- R-F's
    cash-sitting champion. The champion's row must show the rationale's
    figure, not the backtest's own."""
    await signup(api.client, "cash@example.com")
    bt_id = await _seed_strategy(
        db_session,
        "lowvol50",
        "long_term",
        cagr="0.0",
        drawdown="0.05",
        final_selection_empty=False,
    )
    await _champion(
        db_session,
        horizon="long_term",
        ranking="default",
        code="lowvol50",
        since=date(2026, 1, 1),
        backtest_id=bt_id,
        holds_cash="true",
    )
    await db_session.commit()

    resp = await api.client.get("/api/v1/arena")
    rows = {r["code"]: r for r in resp.json()["rows"]}
    assert rows["lowvol50"]["holds_cash"] is True


async def test_a_champions_holds_cash_string_is_read_as_a_real_bool_not_a_truthy_string(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    """Review `task-8-review.md`, Finding 2: `_champion_flag` must read the

    rationale's `"true"`/`"false"` *strings* correctly, not just
    truthily -- `bool("false")` is `True` in Python, so a weakened
    `bool(value)` (the reviewer's own sabotage) would show *every*
    champion as holding cash, which no prior test could catch: every
    champion fixture before this one used `holds_cash="true"` only.

    Two champions here, each with its backtest's own `final_selection_
    empty` the *opposite* of its rationale's `holds_cash`, so the only way
    either assertion can pass is if the champion override is read, and
    read as the real boolean its string spells -- an accidental agreement
    with the backtest's own figure is ruled out in both directions.
    """
    await signup(api.client, "boolcash@example.com")
    bt_false = await _seed_strategy(
        db_session,
        "lowvol50",
        "long_term",
        cagr="0.05",
        drawdown="0.10",
        final_selection_empty=True,  # opposite of the rationale below
    )
    await _champion(
        db_session,
        horizon="long_term",
        ranking="default",
        code="lowvol50",
        since=date(2026, 1, 1),
        backtest_id=bt_false,
        holds_cash="false",
    )
    bt_true = await _seed_strategy(
        db_session,
        "clenow_momentum",
        "positional",
        cagr="0.04",
        drawdown="0.16",
        final_selection_empty=False,  # opposite of the rationale below
    )
    await _champion(
        db_session,
        horizon="positional",
        ranking="default",
        code="clenow_momentum",
        since=date(2026, 1, 1),
        backtest_id=bt_true,
        holds_cash="true",
    )
    await db_session.commit()

    resp = await api.client.get("/api/v1/arena")
    rows = {r["code"]: r for r in resp.json()["rows"]}
    assert rows["lowvol50"]["holds_cash"] is False
    assert rows["clenow_momentum"]["holds_cash"] is True


async def test_the_benchmark_is_listed_unranked_and_never_champion(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "bench@example.com")
    await _seed_strategy(db_session, "nifty50_bh", "benchmark", cagr="0.50", drawdown="0.05")
    await db_session.commit()

    resp = await api.client.get("/api/v1/arena")
    rows = resp.json()["rows"]
    assert len(rows) == 1
    assert rows[0]["is_benchmark"] is True
    assert rows[0]["rank"] is None
    assert rows[0]["is_champion"] is False


async def test_horizon_filter_always_keeps_the_benchmark(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "filter@example.com")
    await _seed_strategy(db_session, "lowvol50", "long_term", cagr="0.09", drawdown="0.15")
    await _seed_strategy(db_session, "nifty200_mom30", "positional", cagr="0.11", drawdown="0.34")
    await _seed_strategy(db_session, "nifty50_bh", "benchmark", cagr="0.08", drawdown="0.16")
    await db_session.commit()

    resp = await api.client.get("/api/v1/arena", params={"horizon": "positional"})
    codes = {r["code"] for r in resp.json()["rows"]}
    assert codes == {"nifty200_mom30", "nifty50_bh"}


async def test_the_ranking_toggle_selects_a_different_champion(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "toggle@example.com")
    bt_default = await _seed_strategy(
        db_session, "clenow_momentum", "positional", cagr="0.04", drawdown="0.16"
    )
    bt_max = await _seed_strategy(
        db_session, "midcap150_mom50", "positional", cagr="0.15", drawdown="0.28"
    )
    await _champion(
        db_session,
        horizon="positional",
        ranking="default",
        code="clenow_momentum",
        since=date(2026, 1, 1),
        backtest_id=bt_default,
    )
    await _champion(
        db_session,
        horizon="positional",
        ranking="max_return",
        code="midcap150_mom50",
        since=date(2026, 1, 1),
        backtest_id=bt_max,
    )
    await db_session.commit()

    default_resp = await api.client.get("/api/v1/arena", params={"ranking": "default"})
    max_resp = await api.client.get("/api/v1/arena", params={"ranking": "max_return"})
    default_rows = {r["code"]: r for r in default_resp.json()["rows"]}
    max_rows = {r["code"]: r for r in max_resp.json()["rows"]}
    assert default_rows["clenow_momentum"]["is_champion"] is True
    assert default_rows["midcap150_mom50"]["is_champion"] is False
    assert max_rows["midcap150_mom50"]["is_champion"] is True
    assert max_rows["clenow_momentum"]["is_champion"] is False


async def test_curves_share_one_base_date_across_every_entrant_and_the_benchmark(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    """Both curves start on the same OOS date here, so this pins the easy

    case (both indexed to exactly 100 at the common start) but does **not**
    discriminate a shared base from a per-curve one -- every backtest-mode
    curve starts on the identical `oos_start`, so "shared" and "each
    curve's own first point" coincide. See the live-mode test below for
    the fixture that actually tells the two apart."""
    await signup(api.client, "curves@example.com")
    await _seed_strategy(
        db_session,
        "nifty200_mom30",
        "positional",
        cagr="0.11",
        drawdown="0.34",
        equity_curve=[(START, Decimal("1000000.00")), (END, Decimal("2000000.00"))],
    )
    await _seed_strategy(
        db_session,
        "nifty50_bh",
        "benchmark",
        cagr="0.08",
        drawdown="0.16",
        equity_curve=[(START, Decimal("20000.00")), (END, Decimal("30000.00"))],
    )
    await db_session.commit()

    resp = await api.client.get("/api/v1/arena")
    curves = resp.json()["curves"]
    assert curves["base_date"] == "2022-01-03"
    assert curves["series"][0]["points"][0] == {"date": "2022-01-03", "value": "100.0000"}
    assert curves["series"][0]["points"][1] == {"date": "2026-12-09", "value": "200.0000"}
    assert curves["benchmark"][0] == {"date": "2022-01-03", "value": "100.0000"}
    assert curves["benchmark"][1] == {"date": "2026-12-09", "value": "150.0000"}


async def test_curves_base_is_the_shared_date_not_each_curves_own_first_point(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    """Sabotage witness ("per-curve base"): two live portfolios launched a

    day apart. `A` has a point on D0 that `B` does not, so the shared base
    (T8-R7: the *latest* first date, so every curve has reached it) is D1,
    not D0 -- `A`'s own first point. A per-curve-base implementation would
    read `A`'s D0 as 100 (it is `A`'s own first point); the shared-base
    implementation reads `A`'s D1 value as 100 instead, which makes `A`'s
    D0 point 1,000,000 / 1,010,000 * 100 = 99.0099, never 100 -- the
    literal this test pins.
    """
    await signup(api.client, "sharedbase@example.com")
    for code, horizon in (("sb_a", "positional"), ("sb_b", "long_term")):
        await upsert_strategies(
            db_session,
            [
                StrategyRow(
                    code=code,
                    name=code,
                    horizon=horizon,
                    rebalance="monthly",
                    description="d",
                    is_ml=False,
                    enabled=True,
                )
            ],
            clock=CLOCK,
        )
    pid_a = await _model(db_session, "sb_a", D0)
    pid_b = await _model(db_session, "sb_b", D1)
    for day, total in ((D0, "1000000.00"), (D1, "1010000.00"), (D2, "1020000.00")):
        await _snap(db_session, pid_a, day, total)
    await _booked(db_session, pid_a, D0, D1, D2)
    for day, total in ((D1, "500000.00"), (D2, "550000.00")):
        await _snap(db_session, pid_b, day, total)
    await _booked(db_session, pid_b, D1, D2)
    await db_session.commit()

    resp = await api.client.get("/api/v1/arena", params={"mode": "live"})
    curves = resp.json()["curves"]
    assert curves["base_date"] == "2026-01-06"  # D1, the later of the two launches
    series = {s["code"]: {p["date"]: p["value"] for p in s["points"]} for s in curves["series"]}
    assert series["sb_a"]["2026-01-05"] == "99.0099"  # not "100.0000" (D0 is A's own first point)
    assert series["sb_a"]["2026-01-06"] == "100.0000"
    assert series["sb_b"]["2026-01-06"] == "100.0000"
    assert series["sb_b"]["2026-01-07"] == "110.0000"


async def test_a_zero_ratio_at_full_scale_never_serialises_in_scientific_notation(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    """`nifty50_bh`'s real stored row has `cost_drag`/`turnover` at exactly

    zero, `NUMERIC(16,10)` -- `Decimal("0E-10").__str__()` is scientific
    notation, which `str(Decimal)`-on-the-wire would leak without the
    `Ratio` annotated type's `PlainSerializer`."""
    await signup(api.client, "zero@example.com")
    await _seed_strategy(
        db_session,
        "nifty50_bh",
        "benchmark",
        cagr="0.08",
        drawdown="0.16",
        turnover="0E-10",
        cost_drag="0E-10",
    )
    await db_session.commit()

    resp = await api.client.get("/api/v1/arena")
    row = resp.json()["rows"][0]
    assert row["turnover"] == "0.0000000000"
    assert row["cost_drag"] == "0.0000000000"
    assert "E" not in row["turnover"]
    assert "E" not in row["cost_drag"]


async def test_the_extended_window_rows_are_never_marked_champion(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "extended@example.com")
    await _seed_strategy(
        db_session,
        "nifty200_mom30",
        "positional",
        cagr="0.11",
        drawdown="0.34",
        window_kind="oos",
    )
    await _seed_strategy(
        db_session,
        "nifty200_mom30",
        "positional",
        cagr="0.16",
        drawdown="0.39",
        window_kind="extended",
        oos_start=date(2018, 1, 1),
    )
    await db_session.commit()

    resp = await api.client.get("/api/v1/arena")
    extended = resp.json()["extended"]
    assert extended["window"] == {"kind": "extended", "start": "2018-01-01", "end": "2026-12-09"}
    assert len(extended["rows"]) == 1
    assert extended["rows"][0]["is_champion"] is False
    assert extended["rows"][0]["cagr"] == "0.1600000000"


# ------------------------------------------------------------------------ live mode --


async def test_live_mode_structurally_zeroes_trades_and_turnover(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    """T7-R12, restated at the wire: a live row's `trades`/`turnover` are

    never real measurements, so the route must not read them off a
    `BacktestResult`-shaped structure that would report them as zero
    anyway for the wrong reason (no trades *recorded*, as opposed to none
    *tracked*)."""
    await signup(api.client, "live1@example.com")
    await upsert_strategies(
        db_session,
        [
            StrategyRow(
                code="live_a",
                name="Live A",
                horizon="positional",
                rebalance="monthly",
                description="d",
                is_ml=False,
                enabled=True,
            )
        ],
        clock=CLOCK,
    )
    pid = await _model(db_session, "live_a", D0)
    inst = await _make_instrument(db_session)
    await _fill(
        db_session, pid, inst, day=D1, side="buy", qty="100",
        price="101.00", reference_open="100.00", charges="100.00",
    )  # fmt: skip
    for day, total in ((D0, "1000000.00"), (D1, "999800.00"), (D2, "999730.00")):
        await _snap(db_session, pid, day, total)
    await _booked(db_session, pid, D0, D1, D2)
    await db_session.commit()

    resp = await api.client.get("/api/v1/arena", params={"mode": "live"})
    assert resp.status_code == 200, resp.text
    rows = {r["code"]: r for r in resp.json()["rows"]}
    row = rows["live_a"]
    assert row["trades"] == 0
    assert row["turnover"] == "0.0000000000"
    assert row["cagr"] is None  # fewer than 12 live months
    assert row["live_months"] == 0
    assert row["return_since_launch"] == "-0.0002700000"
    assert Decimal(row["cost_drag"]) > 0


async def _make_instrument(db: AsyncSession) -> int:
    from tests.recommendations.arena_fixtures import make_instrument

    return await make_instrument(db)


async def test_live_mode_cagr_appears_at_twelve_whole_months(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "live2@example.com")
    await upsert_strategies(
        db_session,
        [
            StrategyRow(
                code="live_b",
                name="Live B",
                horizon="long_term",
                rebalance="monthly",
                description="d",
                is_ml=False,
                enabled=True,
            )
        ],
        clock=CLOCK,
    )
    pid = await _model(db_session, "live_b", date(2026, 1, 5))
    for day, total in ((date(2026, 1, 5), "1000000.00"), (date(2027, 1, 5), "1100000.00")):
        await _snap(db_session, pid, day, total)
    await _booked(db_session, pid, date(2026, 1, 5), date(2027, 1, 5))
    await db_session.commit()

    resp = await api.client.get("/api/v1/arena", params={"mode": "live"})
    row = next(r for r in resp.json()["rows"] if r["code"] == "live_b")
    assert row["live_months"] == 12
    expected_cagr = 1.1**252 - 1  # one period, annualised at 252
    assert abs(Decimal(row["cagr"]) - Decimal(str(expected_cagr))) < Decimal("0.0001")


# -------------------------------------------------------------- /arena/strategies/{code} --


async def test_unknown_strategy_code_is_404(api: ApiHarness) -> None:
    await signup(api.client, "notfound@example.com")
    resp = await api.client.get("/api/v1/arena/strategies/does_not_exist")
    assert resp.status_code == 404


async def test_strategy_detail_carries_both_windows_calendar_returns_and_declines(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "detail@example.com")
    await _seed_strategy(
        db_session,
        "lowvol50",
        "long_term",
        cagr="0.10",
        drawdown="0.15",
        window_kind="oos",
        calendar_returns=[
            {"year": 2022, "return": -0.0992, "partial": True},
            {"year": 2023, "return": 0.4885, "partial": False},
        ],
        declines=[
            {"reason": "below_one_share", "held_positive": False, "count": 1},
            {"reason": "dont_chase", "held_positive": False, "count": 5},
        ],
    )
    await _seed_strategy(
        db_session,
        "lowvol50",
        "long_term",
        cagr="0.11",
        drawdown="0.26",
        window_kind="extended",
        oos_start=date(2018, 1, 1),
    )
    await db_session.commit()

    resp = await api.client.get("/api/v1/arena/strategies/lowvol50")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["code"] == "lowvol50"
    assert body["description"] == "lowvol50 description"
    assert body["is_benchmark"] is False
    kinds = {w["window_kind"] for w in body["windows"]}
    assert kinds == {"oos", "extended"}
    oos_window = next(w for w in body["windows"] if w["window_kind"] == "oos")
    assert oos_window["calendar_returns"] == [
        {"year": 2022, "return_pct": "-0.0992000000", "partial": True},
        {"year": 2023, "return_pct": "0.4885000000", "partial": False},
    ]
    assert oos_window["declines"] == [
        {"reason": "below_one_share", "held_positive": False, "count": 1},
        {"reason": "dont_chase", "held_positive": False, "count": 5},
    ]
    assert body["live"] is None
    assert body["holdings"] == []
    assert body["latest_rebalance"] is None


async def test_strategy_detail_includes_holdings_and_the_latest_rebalances_not_taken(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    from paperbull.recommendations.arena.models import ModelSignal
    from paperbull.trading.models import Holding
    from tests.recommendations.arena_fixtures import make_instrument

    await signup(api.client, "holdings@example.com")
    await upsert_strategies(
        db_session,
        [
            StrategyRow(
                code="live_c",
                name="Live C",
                horizon="positional",
                rebalance="weekly",
                description="d",
                is_ml=False,
                enabled=True,
            )
        ],
        clock=CLOCK,
    )
    pid = await _model(db_session, "live_c", D0)
    held_inst = await make_instrument(db_session, symbol="HELD")
    declined_inst = await make_instrument(db_session, symbol="DECL")
    db_session.add(
        Holding(
            portfolio_id=pid,
            instrument_id=held_inst,
            qty=Decimal("10"),
            avg_cost=Decimal("100.00"),
            opened_at=ist(D0, 9, 15),
            updated_at=ist(D0, 9, 15),
        )
    )
    db_session.add(
        ModelSignal(
            portfolio_id=pid,
            signal_date=D2,
            fill_date=D2,
            instrument_id=declined_inst,
            side="buy",
            qty=Decimal("5"),
            whole_position=False,
            reason="entry",
            status="declined",
            decline_reason="dont_chase",
            held_at_decline=None,
            created_at=CLOCK.now(),
            resolved_at=CLOCK.now(),
        )
    )
    await db_session.flush()
    await _snap(db_session, pid, D0, "1000000.00")
    await _booked(db_session, pid, D0)
    await db_session.commit()

    resp = await api.client.get("/api/v1/arena/strategies/live_c")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["holdings"] == [
        {
            "instrument_id": held_inst,
            "symbol": "HELD",
            "name": "HELD",
            "qty": "10.00000000",
            "avg_cost": "100.0000",
        }
    ]
    assert body["latest_rebalance"]["signal_date"] == "2026-01-07"
    signal = body["latest_rebalance"]["signals"][0]
    assert signal["symbol"] == "DECL"
    assert signal["status"] == "declined"
    assert signal["decline_reason"] == "dont_chase"


# -------------------------------------------------------------------- real-data shapes --
#
# A copy of a *subset* of real rows read read-only from `paperbull`
# (2026-12-12, `SET TRANSACTION READ ONLY`, rolled back): 3 of the real
# `strategies` (7 total), 3 of the real `strategy_backtests` (13 total),
# and 2 of the real `strategy_champions` (6 total). Not the full table --
# seeded so this test exercises real stored shapes and real literals,
# not a shape this task's own fixtures happened to construct.
#
# **Only the `positional`/`default` champion row below is real**
# (`clenow_momentum`, since 2026-12-12). The `positional`/`max_return`
# champion row is a *fabricated* pairing (`nifty200_mom30`), built only to
# exercise the ranking toggle against a second, different code -- it is
# **not** what `paperbull` actually stores there. The real max-return
# positional champion is `midcap150_mom50` (CAGR 15.2344 %, drawdown
# 27.97 %, over the 25 % limit, `constraint_met: false` -- a champion the
# default view would exclude but max-return doesn't gate on drawdown at
# all). `test_the_ranking_toggle_selects_a_different_champion` already
# covers the toggle's mechanics on its own, clearly-synthetic fixture;
# this test's fabricated max-return row only needs to be *labelled* as
# such, not removed (review `task-8-review.md`, Finding 1).


async def test_real_data_shapes_from_paperbull_are_served_correctly(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "realdata@example.com")

    nifty_bt = await _seed_strategy(
        db_session,
        "nifty200_mom30",
        "positional",
        cagr="0.1121763794",
        drawdown="0.3427007551",
        turnover="3.0136189625",
        cost_drag="0.0048449564",
        trades=206,
        final_selection_empty=False,
        calendar_returns=[
            {"year": 2022, "return": -0.09916274000000003, "partial": True},
            {"year": 2023, "return": 0.48854356890166817, "partial": False},
        ],
        declines=[
            {"count": 1, "reason": "below_one_share", "held_positive": False},
            {"count": 5, "reason": "dont_chase", "held_positive": False},
        ],
    )
    clenow_bt = await _seed_strategy(
        db_session,
        "clenow_momentum",
        "positional",
        cagr="0.0125454843",
        drawdown="0.1668044999",
        turnover="7.5697316320",
        cost_drag="0.0182333630",
        trades=760,
        final_selection_empty=False,
    )
    await _seed_strategy(
        db_session,
        "nifty50_bh",
        "benchmark",
        cagr="0.0835066151",
        drawdown="0.1646593584",
        turnover="0E-10",
        cost_drag="0E-10",
        trades=0,
        final_selection_empty=True,
    )
    await _champion(
        db_session,
        horizon="positional",
        ranking="default",
        code="clenow_momentum",
        since=date(2026, 12, 12),
        backtest_id=clenow_bt,
        holds_cash="false",
    )
    # Fabricated: the real max_return positional champion is
    # `midcap150_mom50` (15.2344 %, 27.97 % drawdown), not `nifty200_mom30`
    # -- see this section's header comment.
    await _champion(
        db_session,
        horizon="positional",
        ranking="max_return",
        code="nifty200_mom30",
        since=date(2026, 12, 12),
        backtest_id=nifty_bt,
        holds_cash="false",
    )
    await db_session.commit()

    resp = await api.client.get(
        "/api/v1/arena", params={"horizon": "positional", "ranking": "default"}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    rows = {r["code"]: r for r in body["rows"]}
    assert set(rows) == {"nifty200_mom30", "clenow_momentum", "nifty50_bh"}

    # clenow_momentum has the lower CAGR but is the stored default-view champion
    assert rows["clenow_momentum"]["cagr"] == "0.0125454843"
    assert rows["clenow_momentum"]["max_drawdown"] == "0.1668044999"
    assert rows["clenow_momentum"]["is_champion"] is True
    assert rows["clenow_momentum"]["rank"] == 2  # behind nifty200_mom30 on raw CAGR

    assert rows["nifty200_mom30"]["cagr"] == "0.1121763794"
    assert rows["nifty200_mom30"]["constraint_met"] is False  # 34.27 % > 25 %
    assert rows["nifty200_mom30"]["is_champion"] is False
    assert rows["nifty200_mom30"]["rank"] == 1

    assert rows["nifty50_bh"]["is_benchmark"] is True
    assert rows["nifty50_bh"]["rank"] is None
    assert rows["nifty50_bh"]["is_champion"] is False
    assert rows["nifty50_bh"]["turnover"] == "0.0000000000"
    assert rows["nifty50_bh"]["cost_drag"] == "0.0000000000"

    detail_resp = await api.client.get("/api/v1/arena/strategies/nifty200_mom30")
    assert detail_resp.status_code == 200, detail_resp.text
    detail = detail_resp.json()
    oos = next(w for w in detail["windows"] if w["window_kind"] == "oos")
    assert oos["calendar_returns"][0] == {
        "year": 2022,
        "return_pct": "-0.0991627400",
        "partial": True,
    }
    assert oos["declines"] == [
        {"count": 1, "reason": "below_one_share", "held_positive": False},
        {"count": 5, "reason": "dont_chase", "held_positive": False},
    ]

    max_return_resp = await api.client.get(
        "/api/v1/arena", params={"horizon": "positional", "ranking": "max_return"}
    )
    max_rows = {r["code"]: r for r in max_return_resp.json()["rows"]}
    assert max_rows["nifty200_mom30"]["is_champion"] is True
    assert max_rows["clenow_momentum"]["is_champion"] is False


# -------------------------------------------------------------- vectorbt isolation --


def test_the_arena_api_starts_without_vectorbt() -> None:
    """The live API on port 8000 runs this working tree with `--reload`,

    in a container with no `vectorbt`. Importing `paperbull.api.app`
    (which now wires `recommendations.arena.routes` in) must never need
    it, directly or transitively. Run in a fresh interpreter -- matching
    `test_the_worker_and_beat_start_without_vectorbt`
    (`tests/worker/test_worker.py`) -- so this suite's own prior imports
    of `vectorbt` cannot mask a real failure.
    """
    import subprocess
    import sys

    code = "import sys; sys.modules['vectorbt'] = None\nimport paperbull.api.app\n"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-2000:]


# ------------------------------- M3e Task 11: the router's restated rules --


def test_the_routers_restated_constants_match_the_rule_and_the_cycle() -> None:
    """F5, T11-R5. `routes.py` restates two constants as literals so that it
    never imports `vectorbt` (T8-R10). This suite has `vectorbt`, so it can
    import the originals and hold the copies to them: a change to either side
    alone fails here instead of making the leaderboard's badge, or its
    window, disagree with the rule that chose the champion."""
    from paperbull.recommendations.arena import backtests, routes
    from paperbull.research import champion

    assert Decimal(str(champion.DRAWDOWN_LIMIT)) == routes.DRAWDOWN_LIMIT
    assert routes.RANKING_WINDOW_CHOICES == backtests.RANKING_WINDOW_CHOICES


def _live_stats_with_drawdown(drawdown: float) -> Any:
    from paperbull.recommendations.arena.live_stats import LiveRowStats

    return LiveRowStats(
        curve=(),
        live_months=0,
        return_since_launch=None,
        cagr=None,
        max_drawdown=drawdown,
        recovery_days=None,
        recovered=None,
        volatility=None,
        sharpe=None,
        cost_drag=0.0,
        holds_cash=False,
    )


def test_the_live_badge_reads_a_drawdown_of_exactly_25_percent_as_the_rule_does() -> None:
    """F5, T11-R5. `score_curve` reports a drawdown of exactly 25 % as
    0.2500000000000001; `research.champion.within_drawdown_limit` rounds to
    10 places first and counts it as met. Compared unrounded, the live badge
    said `false`. One step of the 10th place above the limit is still over."""
    from paperbull.recommendations.arena.models import Strategy
    from paperbull.recommendations.arena.routes import _live_row
    from paperbull.research.champion import within_drawdown_limit

    strategy = Strategy(code="t11", name="t11", horizon="positional")
    for drawdown, met in ((0.2500000000000001, True), (0.25000000006, False)):
        assert within_drawdown_limit(drawdown) is met
        row = _live_row(strategy, _live_stats_with_drawdown(drawdown), None)
        assert row.constraint_met is met
