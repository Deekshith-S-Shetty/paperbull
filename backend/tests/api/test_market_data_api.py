from datetime import timedelta

from sqlalchemy import select

from paperbull.market_data.demo_seed import seed_demo
from paperbull.market_data.indices import ensure_index_instrument
from paperbull.market_data.instruments.models import Instrument
from paperbull.platform.clock import IST
from tests.api.conftest import ApiHarness, signup


async def _seeded(api: ApiHarness) -> int:
    await seed_demo(api.app.state.sessionmaker, api.clock)
    await signup(api.client, "a@example.com")
    async with api.app.state.sessionmaker() as s:
        reliance = await s.scalar(select(Instrument).where(Instrument.symbol == "RELIANCE"))
        assert reliance is not None
        return reliance.id


async def test_requires_login(api: ApiHarness) -> None:
    resp = await api.client.get("/api/v1/instruments", params={"search": "rel"})
    assert resp.status_code == 401 and resp.json()["error"]["code"] == "not_authenticated"


async def test_search(api: ApiHarness) -> None:
    reliance_id = await _seeded(api)
    resp = await api.client.get("/api/v1/instruments", params={"search": "rel"})
    assert resp.status_code == 200
    assert resp.json() == [
        {
            "id": reliance_id,
            "isin": "INE002A01018",
            "symbol": "RELIANCE",
            "name": "Reliance Industries Limited",
            "series": "EQ",
            "is_sme": False,
            "is_t2t": False,
            "in_equity_master": True,
            "last_traded_on": "2026-09-11",
            "tick_size": None,
            "surveillance": None,
            "is_suspended": False,
            "asset_class": "nse_equity",
        }
    ]


async def test_search_excludes_the_index(api: ApiHarness) -> None:
    """Global Constraint: an index must not appear in instrument search --

    over HTTP, where a frontend autocomplete would actually meet it.
    """
    await _seeded(api)
    async with api.app.state.sessionmaker() as s:
        index = await ensure_index_instrument(s)
        await s.commit()
        assert index.symbol == "NIFTY 50"

    resp = await api.client.get("/api/v1/instruments", params={"search": "nifty"})
    assert resp.status_code == 200
    assert resp.json() == []


async def test_search_requires_query(api: ApiHarness) -> None:
    await _seeded(api)
    resp = await api.client.get("/api/v1/instruments")
    assert resp.status_code == 422 and resp.json()["error"]["code"] == "validation_error"


async def test_instrument_not_found(api: ApiHarness) -> None:
    await _seeded(api)
    resp = await api.client.get("/api/v1/instruments/999999")
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "instrument_not_found"


async def test_candles_default_range(api: ApiHarness) -> None:
    reliance_id = await _seeded(api)
    resp = await api.client.get(f"/api/v1/instruments/{reliance_id}/candles")
    assert resp.status_code == 200
    body = resp.json()
    end = api.clock.now().astimezone(IST).date()
    start = end - timedelta(days=365)
    assert (body["start"], body["end"], body["adjusted"]) == (str(start), str(end), True)
    assert [c["trade_date"] for c in body["candles"]] == ["2026-09-09", "2026-09-10", "2026-09-11"]
    last = body["candles"][-1]
    assert float(last["close"]) == 1257.5 and last["volume"] == 8777736


async def test_candles_invalid_range(api: ApiHarness) -> None:
    reliance_id = await _seeded(api)
    resp = await api.client.get(
        f"/api/v1/instruments/{reliance_id}/candles",
        params={"from": "2026-09-12", "to": "2026-09-01"},
    )
    assert resp.status_code == 422 and resp.json()["error"]["code"] == "invalid_range"
    too_long = await api.client.get(
        f"/api/v1/instruments/{reliance_id}/candles",
        params={"from": "2010-01-01", "to": "2026-09-01"},
    )
    assert too_long.json()["error"]["code"] == "invalid_range"


async def test_candles_interval_defaults_to_daily(api: ApiHarness) -> None:
    reliance_id = await _seeded(api)
    body = (await api.client.get(f"/api/v1/instruments/{reliance_id}/candles")).json()
    assert body["interval"] == "1d"


async def test_candles_rejects_unknown_interval(api: ApiHarness) -> None:
    reliance_id = await _seeded(api)
    resp = await api.client.get(
        f"/api/v1/instruments/{reliance_id}/candles", params={"interval": "1h"}
    )
    assert resp.status_code == 422 and resp.json()["error"]["code"] == "validation_error"
