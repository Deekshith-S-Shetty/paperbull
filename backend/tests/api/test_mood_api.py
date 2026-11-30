"""`GET /market/mood` (Task 8): the tile (moved verbatim from

`test_live_api.py`, substance unchanged -- proof the move did not regress
it) plus the new `score` block the route gains.

Fixtures build `MoodResult`/`ComponentScore` by hand and write them with
`upsert_days`/`upsert_weights` (the same pattern `tests/sentiment/
test_mood_repository.py` uses), rather than running the real walk-forward
fit -- this is an API-shape test, not a composition test, and Task 5/6
already own the literals for IC, the noise floor and the renormalised
weighted mean.
"""

from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import SeriesPoint, upsert_points
from paperbull.platform.clock import FakeClock
from paperbull.sentiment.mood.components import COMPONENTS
from paperbull.sentiment.mood.fit import ComponentWeight, FoldWeights
from paperbull.sentiment.mood.repository import upsert_days, upsert_weights
from paperbull.sentiment.mood.score import ComponentScore, MoodResult, Regime
from tests.api.conftest import ApiHarness, signup

CLOCK = FakeClock(datetime(2026, 11, 30, 10, 0, tzinfo=UTC))

_KEYS = [c.key for c in COMPONENTS]


def _component(key: str, *, weight: str, contribution: str | None, status: str) -> ComponentScore:
    scored = contribution is not None
    return ComponentScore(
        key=key,
        value=Decimal("1") if scored else None,
        percentile=Decimal("0.5") if scored else None,
        adjusted=Decimal("0.5") if scored else None,
        weight=Decimal(weight),
        contribution=None if contribution is None else Decimal(contribution),
        status=status,
    )


def _idle_components() -> tuple[ComponentScore, ...]:
    return tuple(_component(k, weight="0", contribution=None, status="unweighted") for k in _KEYS)


def _day(
    trade_date: date,
    *,
    score: str | None,
    regime: Regime | None,
    null_reason: str | None,
    weights_version: date | None = None,
    components: tuple[ComponentScore, ...] | None = None,
) -> MoodResult:
    return MoodResult(
        trade_date,
        None if score is None else Decimal(score),
        regime,
        components if components is not None else _idle_components(),
        weights_version,
        null_reason,
    )


# --- moved unchanged from test_live_api.py (proves the move did not regress the tile) ------


async def test_market_mood_returns_latest_points_with_change(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "a@example.com")
    await upsert_points(
        db_session,
        [
            SeriesPoint(keys.NIFTY_50, date(2026, 9, 10), Decimal("23253.30")),
            SeriesPoint(keys.NIFTY_50, date(2026, 9, 11), Decimal("23358.90")),
            SeriesPoint(keys.INDIA_VIX, date(2026, 9, 11), Decimal("12.29")),
        ],
        source="nse",
        clock=api.clock,
    )
    body = (await api.client.get("/api/v1/market/mood")).json()
    points = {p["key"]: p for p in body["points"]}
    assert body["as_of"] == "2026-09-11"
    assert points[keys.NIFTY_50]["change_pct"] == "0.45"
    assert points[keys.INDIA_VIX]["change_pct"] is None
    assert points[keys.NIFTY_50]["label"] == "Nifty 50"


async def test_a_negative_market_flow_is_served_with_its_sign(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    """The Market Mood tile reads the same `market_series` table the Nifty 50

    benchmark does, and a net FII *outflow* is a legitimately negative
    figure in it -- so the follow-up review's F1 guard against a
    non-positive *index level* must be scoped to index levels and nowhere
    near this. A blanket positivity rule on the table would blank the two
    flow rows on every selling day, which would be a worse defect than the
    one it fixed. Asserted on the served figure, including the change
    percentage computed off a negative previous day.
    """
    await signup(api.client, "a@example.com")
    await upsert_points(
        db_session,
        [
            SeriesPoint(keys.FII_NET, date(2026, 9, 10), Decimal("-1000.00")),
            SeriesPoint(keys.FII_NET, date(2026, 9, 11), Decimal("-1468.58")),
            SeriesPoint(keys.DII_NET, date(2026, 9, 11), Decimal("1019.69")),
        ],
        source="nse",
        clock=api.clock,
    )
    body = (await api.client.get("/api/v1/market/mood")).json()
    points = {p["key"]: p for p in body["points"]}
    assert Decimal(points[keys.FII_NET]["value"]) == Decimal("-1468.58")
    assert Decimal(points[keys.DII_NET]["value"]) == Decimal("1019.69")
    assert points[keys.FII_NET]["change_pct"] == "46.86"


# --- new: auth, same as the old route ------------------------------------------------------


async def test_mood_requires_auth(api: ApiHarness) -> None:
    assert (await api.client.get("/api/v1/market/mood")).status_code == 401


# --- new: the tile did not gain a shape it cannot fill ------------------------------------


async def test_score_is_null_when_nothing_has_been_computed(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "a@example.com")
    await upsert_points(
        db_session,
        [SeriesPoint(keys.NIFTY_50, date(2026, 1, 11), Decimal("23000.00"))],
        source="nse",
        clock=api.clock,
    )
    body = (await api.client.get("/api/v1/market/mood?date=2026-01-11")).json()
    assert "score" in body  # required-nullable: the key is always present
    assert body["score"] is None
    assert body["points"][0]["key"] == keys.NIFTY_50


# --- new: date is a point-in-time read, never a later row (the plan's named trap) ---------


async def test_date_is_a_point_in_time_read_never_a_later_row(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "a@example.com")
    earlier = _day(date(2026, 1, 5), score="55.00", regime=Regime.NEUTRAL, null_reason=None)
    later = _day(date(2026, 1, 8), score="20.00", regime=Regime.RISK_OFF, null_reason=None)
    assert await upsert_days(db_session, [earlier, later], clock=CLOCK) == 2

    # 2026-01-06/07 is a weekend gap between the two stored rows. A date
    # that names neither must read the earlier one, never the later.
    mid = (await api.client.get("/api/v1/market/mood?date=2026-01-06")).json()
    assert mid["score"]["trade_date"] == "2026-01-05"
    assert mid["score"]["score"] == "55.00"

    on_later = (await api.client.get("/api/v1/market/mood?date=2026-01-08")).json()
    assert on_later["score"]["trade_date"] == "2026-01-08"
    assert on_later["score"]["score"] == "20.00"

    before_either = (await api.client.get("/api/v1/market/mood?date=2026-01-04")).json()
    assert before_either["score"] is None


async def test_date_bounds_the_tiles_points_too_never_a_later_series_row(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "a@example.com")
    await upsert_points(
        db_session,
        [
            SeriesPoint(keys.NIFTY_50, date(2026, 1, 9), Decimal("23000.00")),
            # Dated after the requested date -- must never be served as "latest".
            SeriesPoint(keys.NIFTY_50, date(2026, 1, 12), Decimal("24000.00")),
        ],
        source="nse",
        clock=api.clock,
    )
    body = (await api.client.get("/api/v1/market/mood?date=2026-01-10")).json()
    points = {p["key"]: p for p in body["points"]}
    assert points[keys.NIFTY_50]["trade_date"] == "2026-01-09"
    assert body["as_of"] == "2026-01-09"


async def test_a_future_date_serves_the_latest_row_without_500(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "a@example.com")
    await upsert_days(
        db_session,
        [_day(date(2026, 1, 8), score="20.00", regime=Regime.RISK_OFF, null_reason=None)],
        clock=CLOCK,
    )
    resp = await api.client.get("/api/v1/market/mood?date=2099-01-01")
    assert resp.status_code == 200
    body = resp.json()
    # The served row's own `trade_date` is 2026-01-08, not the requested
    # 2099-01-01 -- the one fact that lets a caller notice the score is
    # stale rather than presenting an old score as today's.
    assert body["score"]["trade_date"] == "2026-01-08"


# --- new: a NULL score is served with its reason, never hidden ---------------------------


async def test_a_null_score_day_serves_its_reason_and_an_empty_top(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "a@example.com")
    await upsert_days(
        db_session,
        [_day(date(2026, 1, 9), score=None, regime=None, null_reason="warming_up")],
        clock=CLOCK,
    )
    body = (await api.client.get("/api/v1/market/mood?date=2026-01-09")).json()
    score = body["score"]
    assert score is not None  # the row exists, so the block itself is present
    assert score["score"] is None
    assert score["regime"] is None
    assert score["regime_label"] is None
    assert score["null_reason"] == "warming_up"
    assert score["top"] == []
    assert len(score["components"]) == len(COMPONENTS)


# --- new: top -- ordered by |contribution|, capped at 3, unweighted excluded --------------


async def test_top_orders_by_absolute_contribution_caps_at_three_and_excludes_unweighted(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "a@example.com")
    specs: dict[str, tuple[str, str]] = {
        _KEYS[0]: ("0.5", "-20.00"),  # largest magnitude, negative -- must rank first
        _KEYS[1]: ("0.3", "15.00"),
        _KEYS[2]: ("0.1", "5.00"),
        _KEYS[3]: ("0.1", "3.00"),  # 4th largest -- must be cut by the cap at 3
        # Contrived on purpose: weight 0 (unweighted) but a non-null
        # contribution. Real `compose()` output never pairs these (weight
        # 0 always forces contribution None, per `score.py`'s own
        # `_component_status`) -- but the route reads raw stored JSON with
        # no database constraint tying the two together, so this fixture
        # is the only way to tell "excludes by weight" apart from
        # "excludes by contribution is None", which real data cannot.
        _KEYS[4]: ("0", "99.00"),
    }
    components = tuple(
        _component(k, weight=specs[k][0], contribution=specs[k][1], status="scored")
        if k in specs
        else _component(k, weight="0", contribution=None, status="unweighted")
        for k in _KEYS
    )
    await upsert_days(
        db_session,
        [
            _day(
                date(2026, 1, 10),
                score="48.00",
                regime=Regime.NEUTRAL,
                null_reason=None,
                components=components,
            )
        ],
        clock=CLOCK,
    )

    body = (await api.client.get("/api/v1/market/mood?date=2026-01-10")).json()
    top = body["score"]["top"]
    assert [t["key"] for t in top] == [_KEYS[0], _KEYS[1], _KEYS[2]]
    assert [t["contribution"] for t in top] == ["-20.00", "15.00", "5.00"]
    assert _KEYS[4] not in [t["key"] for t in top]
    assert _KEYS[3] not in [t["key"] for t in top]  # cut by the cap, not merely low-ranked

    # Decimals travel as strings, never floats (Global Constraints; Task 8's
    # own trap: "money and score values must not pass through float on the wire").
    assert isinstance(body["score"]["score"], str)
    assert isinstance(top[0]["contribution"], str)
    assert isinstance(top[0]["weight"], str)
    assert isinstance(body["score"]["components"][0]["weight"], str)


# --- new: regime_label is server-spelled text, one spelling ------------------------------


async def test_regime_label_is_sent_from_the_server(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "a@example.com")
    await upsert_days(
        db_session,
        [
            _day(date(2026, 2, 2), score="20.00", regime=Regime.RISK_OFF, null_reason=None),
            _day(date(2026, 2, 3), score="50.00", regime=Regime.NEUTRAL, null_reason=None),
            _day(date(2026, 2, 4), score="80.00", regime=Regime.RISK_ON, null_reason=None),
        ],
        clock=CLOCK,
    )
    off = (await api.client.get("/api/v1/market/mood?date=2026-02-02")).json()
    neutral = (await api.client.get("/api/v1/market/mood?date=2026-02-03")).json()
    on = (await api.client.get("/api/v1/market/mood?date=2026-02-04")).json()
    assert (off["score"]["regime"], off["score"]["regime_label"]) == ("risk_off", "Risk-off")
    assert (neutral["score"]["regime"], neutral["score"]["regime_label"]) == ("neutral", "Neutral")
    assert (on["score"]["regime"], on["score"]["regime_label"]) == ("risk_on", "Risk-on")


# --- new: weights_version is served as the fold the day was actually composed with -------


async def test_weights_version_is_served_as_the_fold_the_day_was_composed_with(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "a@example.com")
    components = tuple(
        ComponentWeight(
            "vix_level", Decimal("0.6"), 300, Decimal("0.3"), -1, Decimal("1"), "weighted"
        )
        if k == "vix_level"
        else ComponentWeight(k, None, 0, None, 0, Decimal("0"), "insufficient_history")
        for k in _KEYS
    )
    fold = FoldWeights(
        date(2022, 1, 3), date(2021, 6, 1), "ic_negvol21_v1", components, Decimal("0.42")
    )
    await upsert_weights(db_session, [fold], clock=CLOCK)
    await upsert_days(
        db_session,
        [
            _day(
                date(2026, 1, 11),
                score="30.00",
                regime=Regime.RISK_OFF,
                null_reason=None,
                weights_version=date(2022, 1, 3),
            )
        ],
        clock=CLOCK,
    )
    body = (await api.client.get("/api/v1/market/mood?date=2026-01-11")).json()
    assert body["score"]["weights_version"] == "2022-01-03"


# --- new: component labels come from the Task 4 registry, not the raw key ----------------


async def test_component_labels_come_from_the_registry(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "a@example.com")
    await upsert_days(
        db_session,
        [_day(date(2026, 1, 12), score="50.00", regime=Regime.NEUTRAL, null_reason=None)],
        clock=CLOCK,
    )
    body = (await api.client.get("/api/v1/market/mood?date=2026-01-12")).json()
    by_key = {c["key"]: c for c in body["score"]["components"]}
    assert by_key["vix_level"]["label"] == "India VIX level"
    assert by_key["nifty_vs_200dma"]["label"] == "Nifty 50 vs its 200-day average"


async def test_component_values_are_served_digit_for_digit_never_through_float(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    """Every numeric component field arrives as the exact stored string. The
    value is a real stored `vix_5d` (29 significant digits): a float round
    trip would turn it into -0.06932285004133978 (catalogue B, the assertion
    must be able to see the difference, so it compares strings)."""
    await signup(api.client, "a@example.com")
    detailed = ComponentScore(
        key="vix_5d",
        value=Decimal("-0.06932285004133977700162206416"),
        percentile=Decimal("0.123457"),
        adjusted=Decimal("0.876543"),
        weight=Decimal("0.000000"),
        contribution=None,
        status="unweighted",
    )
    components = tuple(
        detailed
        if c.key == "vix_5d"
        else _component(c.key, weight="0", contribution=None, status="unweighted")
        for c in COMPONENTS
    )
    await upsert_days(
        db_session,
        [
            _day(
                date(2026, 1, 12),
                score="50.00",
                regime=Regime.NEUTRAL,
                null_reason=None,
                components=components,
            )
        ],
        clock=CLOCK,
    )
    body = (await api.client.get("/api/v1/market/mood?date=2026-01-12")).json()
    served = {c["key"]: c for c in body["score"]["components"]}["vix_5d"]
    assert (served["value"], served["percentile"], served["adjusted"], served["weight"]) == (
        "-0.06932285004133977700162206416",
        "0.123457",
        "0.876543",
        "0.000000",
    )
