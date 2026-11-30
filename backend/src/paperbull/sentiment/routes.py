"""`GET /market/mood` (Task 8).

**Moved from `market_data/live_routes.py` (R-J).** The market-data tile
(`points`, unchanged in shape and path) stays exactly as it was --
`MarketMood.tsx` already renders it -- because `market_data` owns
`market_series` and the tile is still a direct read of it. The route
itself moves because §2.2 says "modules never query another module's
tables directly", and the mood *score* lives in `market_mood_daily`,
which `sentiment` owns. Leaving the route in `market_data` would make
`market_data` import `sentiment` to reach it, inverting the one
dependency direction this milestone draws (`sentiment` consumes
`market_data`, never the reverse).

**`score` is required-nullable (Task 8 "Produces").** The key is always
present; the value is `null` on a day nothing has been computed for yet
(no `market_mood_daily` row at or before the requested date) -- `None`
in Python, serialised as JSON `null`, never omitted. A *stored* NULL day
(a row exists, but `score.score` itself is null) is a second, narrower
case: `MoodScoreOut` itself is still present, carrying `null_reason` and
an empty `top`, because hiding *why* a day has no score is exactly what
the task brief forbids.

**No second `Decimal`-to-JSON conversion happens here.** `market_mood_daily.components`
is already JSON built by `repository._score_json` (`str()` only, never
`float()`), and `MoodComponentOut`'s own fields are typed `Decimal`, so
pydantic serialises them the same way the rest of this API already does
(`QuoteOut.price` and `MoodPointOut.value` before this task) -- as
strings, never floats, matching this project's Decimal-on-the-wire rule.
"""

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Query
from pydantic import BaseModel

from paperbull.api.deps import Authed, ClockDep, DbSession
from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import load_series
from paperbull.platform.clock import IST
from paperbull.sentiment.mood.components import COMPONENTS
from paperbull.sentiment.mood.models import MarketMoodDay
from paperbull.sentiment.mood.repository import mood_on_or_before
from paperbull.sentiment.mood.score import Regime

router = APIRouter(tags=["sentiment"])

#: Unchanged from `market_data/live_routes.py` -- the tile's own series and
#: labels. Moving the route must not change what it shows.
MOOD_LABELS: dict[str, str] = {
    keys.NIFTY_50: "Nifty 50",
    keys.NIFTY_BANK: "Nifty Bank",
    keys.INDIA_VIX: "India VIX",
    keys.PCR_NIFTY: "Nifty put-call ratio",
    keys.FII_NET: "FII net (₹ cr)",
    keys.DII_NET: "DII net (₹ cr)",
    keys.SP500: "S&P 500",
    keys.USDINR: "USD/INR",
    keys.BRENT: "Brent crude",
}

#: The one place a component's display name is spelled for the API (Task 4's
#: own docstring: "the frontend carries no label table of its own").
_LABELS_BY_KEY: dict[str, str] = {c.key: c.label for c in COMPONENTS}

#: R-M/Task 8: "`regime_label` is the display text ... sent from the server
#: so there is one spelling." Keyed off `Regime`'s own values rather than a
#: second set of literal strings, so a label can never name a regime the
#: enum does not.
_REGIME_LABELS: dict[str, str] = {
    Regime.RISK_OFF.value: "Risk-off",
    Regime.NEUTRAL.value: "Neutral",
    Regime.RISK_ON.value: "Risk-on",
}


class MoodPointOut(BaseModel):
    key: str
    label: str
    value: Decimal
    change_pct: Decimal | None
    trade_date: date


class MoodComponentOut(BaseModel):
    key: str
    label: str
    value: Decimal | None
    percentile: Decimal | None
    adjusted: Decimal | None
    weight: Decimal
    contribution: Decimal | None
    status: str


class MoodScoreOut(BaseModel):
    trade_date: date
    score: Decimal | None
    regime: str | None
    regime_label: str | None
    null_reason: str | None
    weights_version: date | None
    top: list[MoodComponentOut]
    components: list[MoodComponentOut]


class MarketMoodOut(BaseModel):
    as_of: date | None
    points: list[MoodPointOut]
    score: MoodScoreOut | None


def _component_out(d: dict[str, Any]) -> MoodComponentOut:
    """One `market_mood_daily.components` entry, as stored by

    `repository._score_json`, turned into the wire shape. Every numeric
    field there is already a JSON string (or `null`) -- pydantic's
    `Decimal` fields parse that string back losslessly and re-serialise it
    the same way, so this function is the only place that touches the
    stored JSON, and it never passes a value through `float`.
    """
    return MoodComponentOut(
        key=d["key"],
        label=_LABELS_BY_KEY.get(d["key"], d["key"]),
        value=None if d["value"] is None else Decimal(d["value"]),
        percentile=None if d["percentile"] is None else Decimal(d["percentile"]),
        adjusted=None if d["adjusted"] is None else Decimal(d["adjusted"]),
        weight=Decimal(d["weight"]),
        contribution=None if d["contribution"] is None else Decimal(d["contribution"]),
        status=d["status"],
    )


def _contribution_magnitude(c: MoodComponentOut) -> Decimal:
    assert c.contribution is not None  # callers filter first; narrows for mypy
    return abs(c.contribution)


def _top_contributors(components: list[MoodComponentOut], n: int = 3) -> list[MoodComponentOut]:
    """The `n` largest `|contribution|`, signed, largest magnitude first

    (R-L). Both conditions below are checked, not just one: `weight > 0`
    excludes a component the fold never used even if the stored JSON ever
    disagreed with its own `contribution`, and `contribution is not None`
    is what makes the sort possible at all. In the data this API actually
    serves the two conditions always agree (`score.py`'s `_component_status`
    makes `weight == 0` force `contribution = None`), but the route reads
    raw stored JSON, which carries no database constraint tying the two
    together -- so both are asserted here rather than just one.
    """
    contributing = [c for c in components if c.contribution is not None and c.weight > 0]
    contributing.sort(key=_contribution_magnitude, reverse=True)
    return contributing[:n]


def _score_out(row: MarketMoodDay) -> MoodScoreOut:
    components = [_component_out(d) for d in row.components]
    regime = row.regime
    return MoodScoreOut(
        trade_date=row.trade_date,
        score=row.score,
        regime=regime,
        regime_label=None if regime is None else _REGIME_LABELS.get(regime, regime),
        null_reason=row.null_reason,
        weights_version=row.weights_version,
        top=_top_contributors(components),
        components=components,
    )


@router.get("/market/mood")
async def get_mood(
    db: DbSession,
    clock: ClockDep,
    _: Authed,
    date_param: Annotated[date | None, Query(alias="date")] = None,
) -> MarketMoodOut:
    """With no `date`, "as of today" (IST), exactly as the old route did.

    With `date`, the point-in-time read: the tile's series window is
    `[date - 365d, date]` (never a day after it), and the score is the
    `market_mood_daily` row with the greatest `trade_date <= date`
    (`mood_on_or_before`, Task 6) -- the latest row *on or before* it,
    never a later one. A `date` past every stored row is not an error: it
    serves the latest row that exists, and that row's own `trade_date`
    (always present, never omitted) is what lets a caller notice the
    score is from an earlier day than the one it asked for.
    """
    as_of = date_param if date_param is not None else clock.now().astimezone(IST).date()
    series = await load_series(db, list(MOOD_LABELS), as_of - timedelta(days=365), as_of)
    points: list[MoodPointOut] = []
    for key, label in MOOD_LABELS.items():
        rows = series.get(key, [])
        if not rows:
            continue
        last = rows[-1]
        previous = rows[-2] if len(rows) > 1 else None
        change = None
        if previous is not None and previous.value != 0:
            change = ((last.value - previous.value) / previous.value * 100).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        points.append(
            MoodPointOut(
                key=key,
                label=label,
                value=last.value,
                change_pct=change,
                trade_date=last.trade_date,
            )
        )
    mood_row = await mood_on_or_before(db, as_of)
    return MarketMoodOut(
        as_of=max((p.trade_date for p in points), default=None),
        points=points,
        score=None if mood_row is None else _score_out(mood_row),
    )
