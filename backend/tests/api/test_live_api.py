from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.live.store import FeedStatus, Quote, TickStore
from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import SeriesPoint, upsert_points
from tests.api.conftest import ApiHarness, signup

NOW = datetime(2026, 9, 11, 9, 45, tzinfo=UTC)


def quote(instrument_id: int) -> Quote:
    return Quote(
        instrument_id=instrument_id,
        last_price=Decimal("1257.5"),
        close_price=Decimal("1274.0"),
        volume=8777736,
        ts=NOW,
        source="upstox_ws",
        mode="live",
    )


# No shared instrument factory exists yet in this test package (there is no
# tests/api/factories.py) -- this is the minimal local stand-in for the
# brief's `make_instrument` helper, scoped to this test module.
async def make_instrument(session: AsyncSession, *, symbol: str, isin: str) -> Instrument:
    instrument = Instrument(
        isin=isin,
        symbol=symbol,
        name=symbol,
        series="EQ",
        symbol_as_of=NOW.date(),
        created_at=NOW,
        updated_at=NOW,
    )
    session.add(instrument)
    await session.flush()
    await session.commit()
    return instrument


async def test_quotes_require_auth(api: ApiHarness) -> None:
    assert (await api.client.get("/api/v1/quotes?instrument_ids=1")).status_code == 401


async def test_quotes_return_cached_prices_and_register_interest(
    api: ApiHarness, db_session: AsyncSession, redis_client: Redis
) -> None:
    """Only ids that name a real instrument reach the shared interest set.

    `pb:interest` is global and the streamer key-maps every member on every
    poll, so the route used to let any authenticated client grow it without
    bound with fresh random ids.
    """
    await signup(api.client, "a@example.com")
    real = await make_instrument(db_session, symbol="RELIANCE", isin="INE002A01018")
    other = await make_instrument(db_session, symbol="INFY", isin="INE009A01021")
    store = TickStore(redis_client, api.clock)
    await store.publish([quote(real.id)])

    bogus = other.id + 10_000
    body = (
        await api.client.get(f"/api/v1/quotes?instrument_ids={real.id},{other.id},{bogus}")
    ).json()
    assert [q["instrument_id"] for q in body["quotes"]] == [real.id]
    assert body["quotes"][0]["price"] == "1257.5000"
    assert body["quotes"][0]["change_pct"] == "-1.30"
    assert body["feed"]["state"] == "off"  # nothing is streaming in tests
    assert await store.interested() == {real.id, other.id}  # the unknown id is not registered


async def test_quotes_for_only_unknown_ids_register_nothing(
    api: ApiHarness, redis_client: Redis
) -> None:
    await signup(api.client, "a@example.com")
    response = await api.client.get("/api/v1/quotes?instrument_ids=987654,987655")
    assert response.status_code == 200
    assert response.json()["quotes"] == []
    assert await TickStore(redis_client, api.clock).interested() == set()


async def test_quotes_reject_oversized_requests(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    ids = ",".join(str(i) for i in range(1, 202))
    assert (await api.client.get(f"/api/v1/quotes?instrument_ids={ids}")).status_code == 422


async def test_quotes_reject_ids_that_are_not_integers(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    response = await api.client.get("/api/v1/quotes?instrument_ids=1,RELIANCE")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"


async def test_quotes_reject_ids_that_are_not_positive(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    for ids in ("1,-5", "0"):
        response = await api.client.get(f"/api/v1/quotes?instrument_ids={ids}")
        assert response.status_code == 422, ids
        assert response.json()["error"]["code"] == "invalid_request"


async def test_quotes_serve_a_repeated_id_once(
    api: ApiHarness, db_session: AsyncSession, redis_client: Redis
) -> None:
    await signup(api.client, "a@example.com")
    inst = await make_instrument(db_session, symbol="RELIANCE", isin="INE002A01018")
    await TickStore(redis_client, api.clock).publish([quote(inst.id)])
    ids = f"{inst.id},{inst.id},{inst.id}"
    body = (await api.client.get(f"/api/v1/quotes?instrument_ids={ids}")).json()
    assert [q["instrument_id"] for q in body["quotes"]] == [inst.id]


async def test_single_quote_registers_interest_and_serves_the_cached_price(
    api: ApiHarness, db_session: AsyncSession, redis_client: Redis
) -> None:
    await signup(api.client, "a@example.com")
    inst = await make_instrument(db_session, symbol="RELIANCE", isin="INE002A01018")
    store = TickStore(redis_client, api.clock)

    # Interest is registered even before a price exists -- that is what makes
    # the streamer subscribe, so the next poll has something to serve.
    not_yet = await api.client.get(f"/api/v1/instruments/{inst.id}/quote")
    assert not_yet.status_code == 404
    assert await store.interested() == {inst.id}

    await store.publish([quote(inst.id)])
    body = (await api.client.get(f"/api/v1/instruments/{inst.id}/quote")).json()
    assert body["instrument_id"] == inst.id
    assert body["price"] == "1257.5000" and body["change_pct"] == "-1.30"
    assert body["mode"] == "live" and body["source"] == "upstox_ws"


async def test_single_quote_404s_for_an_unknown_instrument(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    response = await api.client.get("/api/v1/instruments/9999/quote")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "instrument_not_found"


async def test_feed_endpoint_reports_status_and_token_expiry(
    api: ApiHarness, redis_client: Redis
) -> None:
    await signup(api.client, "a@example.com")
    api.clock.set(NOW)
    api.app.state.settings.upstox_token_expires_on = date(2026, 10, 1)
    await TickStore(redis_client, api.clock).set_status(
        FeedStatus("delayed", "yfinance", "delayed", NOW, "quotes=2", True)
    )
    body = (await api.client.get("/api/v1/market/feed")).json()
    assert body["state"] == "delayed" and body["delayed"] is True
    assert body["upstox_token_expires_on"] == "2026-10-01"
    assert body["upstox_token_days_left"] == 20
    assert "token" not in str(body).lower().replace("upstox_token_", "")


async def test_feed_reports_stale_when_the_streamer_stops_writing(
    api: ApiHarness, redis_client: Redis
) -> None:
    await signup(api.client, "a@example.com")
    stale_since = NOW - timedelta(seconds=200)
    await TickStore(redis_client, api.clock).set_status(
        FeedStatus("live", "upstox_ws", "live", stale_since, "subscribed=3", True)
    )
    api.clock.set(NOW)
    body = (await api.client.get("/api/v1/market/feed")).json()
    assert body["state"] == "stale" and body["delayed"] is True
    assert body["detail"] == "no update for 200s"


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


async def test_minute_candles_are_served_and_capped(
    api: ApiHarness, db_session: AsyncSession
) -> None:
    await signup(api.client, "a@example.com")
    inst = await make_instrument(db_session, symbol="RELIANCE", isin="INE002A01018")
    response = await api.client.get(
        f"/api/v1/instruments/{inst.id}/candles?interval=1m&from=2026-09-11&to=2026-09-11"
    )
    assert response.status_code == 200 and response.json()["interval"] == "1m"

    too_wide = await api.client.get(
        f"/api/v1/instruments/{inst.id}/candles?interval=1m&from=2026-09-01&to=2026-09-30"
    )
    assert too_wide.status_code == 422
