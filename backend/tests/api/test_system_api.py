from paperbull.market_data.demo_seed import seed_demo
from tests.api.conftest import ApiHarness, signup


async def test_system_status_requires_login(api: ApiHarness) -> None:
    assert (await api.client.get("/api/v1/system/status")).status_code == 401


async def test_system_status_reports_jobs_and_data(api: ApiHarness) -> None:
    await seed_demo(api.app.state.sessionmaker, api.clock)
    await signup(api.client, "a@example.com")
    resp = await api.client.get("/api/v1/system/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["server_time"].startswith("2026-09-15T04:00")
    [eod] = [job for job in body["jobs"] if job["job_name"] == "eod_ingest"]
    assert (eod["trading_date"], eod["status"], eod["attempts"]) == ("2026-09-11", "succeeded", 1)
    assert body["data"] == {
        "latest_candle_date": "2026-09-11",
        "candles_on_latest_date": 4,
        "instruments": 4,
        "rejected_last_7d": 0,
        "flagged_last_7d": 0,
    }


async def test_system_status_lists_source_health(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    body = (await api.client.get("/api/v1/system/status")).json()
    assert isinstance(body["sources"], list)
    assert all({"capability", "source", "state"} <= set(entry) for entry in body["sources"])
