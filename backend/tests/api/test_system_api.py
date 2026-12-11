from datetime import UTC, date, datetime

from sqlalchemy.ext.asyncio import async_sessionmaker

from paperbull.market_data.demo_seed import seed_demo
from paperbull.platform.jobs.models import JobRun
from tests.api.conftest import ApiHarness, signup


async def record_failed_job(sessionmaker: async_sessionmaker, job_name: str, detail: str) -> None:
    async with sessionmaker() as session, session.begin():
        session.add(
            JobRun(
                job_name=job_name,
                trading_date=date(2026, 9, 11),
                status="failed",
                attempts=1,
                started_at=datetime(2026, 9, 11, 18, 30, tzinfo=UTC),
                finished_at=None,
                detail=detail,
            )
        )


async def test_system_status_requires_login(api: ApiHarness) -> None:
    assert (await api.client.get("/api/v1/system/status")).status_code == 401


async def test_system_status_reports_jobs_and_data(api: ApiHarness) -> None:
    await seed_demo(api.app.state.sessionmaker, api.clock)
    await signup(api.client, "a@example.com")
    resp = await api.client.get("/api/v1/system/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["server_time"].startswith(api.clock.now().strftime("%Y-%m-%dT%H:%M"))
    [eod] = [job for job in body["jobs"] if job["job_name"] == "eod_ingest"]
    assert (eod["trading_date"], eod["status"], eod["attempts"]) == ("2026-09-11", "succeeded", 1)
    assert body["data"] == {
        "latest_candle_date": "2026-09-11",
        "candles_on_latest_date": 4,
        "instruments": 4,
        "rejected_last_7d": 0,
        "flagged_last_7d": 0,
    }


async def test_system_status_does_not_claim_source_health(api: ApiHarness) -> None:
    """The `sources` field is gone rather than always empty.

    No SourceRouter is ever constructed in the API process -- the EOD one lives
    in the Celery worker and the streamer's in the streamer -- so the field
    rendered `[]` in every deployment while its test asserted only
    `isinstance(..., list)` and therefore passed vacuously. Cross-process
    source health is deferred to M2.
    """
    await signup(api.client, "a@example.com")
    body = (await api.client.get("/api/v1/system/status")).json()
    assert "sources" not in body
    assert {"server_time", "jobs", "data"} <= set(body)


async def test_job_errors_are_redacted_outside_dev(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    api.app.state.settings.env = "prod"
    await record_failed_job(
        api.app.state.sessionmaker,
        "instruments_sync",
        "NseBlocked: NSE refused the request (403) for https://www.nseindia.com/api/x",
    )

    body = (await api.client.get("/api/v1/system/status")).json()
    row = next(job for job in body["jobs"] if job["job_name"] == "instruments_sync")
    assert row["detail"] == "NseBlocked"
    assert "nseindia" not in row["detail"]


async def test_job_errors_are_not_redacted_in_dev(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    detail = "NseBlocked: NSE refused the request (403) for https://www.nseindia.com/api/x"
    await record_failed_job(api.app.state.sessionmaker, "instruments_sync", detail)

    body = (await api.client.get("/api/v1/system/status")).json()
    row = next(job for job in body["jobs"] if job["job_name"] == "instruments_sync")
    assert row["detail"] == detail


async def test_successful_job_detail_is_never_redacted(api: ApiHarness) -> None:
    await seed_demo(api.app.state.sessionmaker, api.clock)
    await signup(api.client, "a@example.com")
    api.app.state.settings.env = "prod"

    body = (await api.client.get("/api/v1/system/status")).json()
    [eod] = [job for job in body["jobs"] if job["job_name"] == "eod_ingest"]
    assert eod["status"] == "succeeded"
    assert eod["detail"].startswith("written=")


async def test_a_model_portfolio_needing_a_person_is_shown_in_prod_too(api: ApiHarness) -> None:
    """M3e T6-R17: the runner's non-retryable stop keeps its class and its
    `needs_replay=N` count through production redaction, and nothing else."""
    await signup(api.client, "a@example.com")
    api.app.state.settings.env = "prod"
    await record_failed_job(
        api.app.state.sessionmaker,
        "arena_models",
        "ArenaNeedsReplay: needs_replay=2 sessions=0 through=2026-01-08 "
        "STOP[lowvol50@2026-01-07]: catch-up of 2026-01-07 crosses a split on instrument 9",
    )
    body = (await api.client.get("/api/v1/system/status")).json()
    row = next(job for job in body["jobs"] if job["job_name"] == "arena_models")
    assert row["detail"] == "ArenaNeedsReplay needs_replay=2"
