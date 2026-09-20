from dataclasses import asdict
from datetime import date, datetime

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict

from paperbull.api.deps import Authed, ClockDep, DbSession
from paperbull.market_data.sources.router import registry
from paperbull.market_data.status import data_freshness
from paperbull.platform.jobs.runner import latest_runs

router = APIRouter(tags=["system"])


class JobRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    job_name: str
    trading_date: date
    status: str
    attempts: int
    started_at: datetime
    finished_at: datetime | None
    detail: str


class DataFreshnessOut(BaseModel):
    latest_candle_date: date | None
    candles_on_latest_date: int
    instruments: int
    rejected_last_7d: int
    flagged_last_7d: int


class SourceStatusOut(BaseModel):
    capability: str
    source: str
    state: str
    failures: int
    last_error: str | None


class SystemStatusOut(BaseModel):
    server_time: datetime
    jobs: list[JobRunOut]
    data: DataFreshnessOut
    sources: list[SourceStatusOut]


@router.get("/system/status")
async def system_status(db: DbSession, clock: ClockDep, _: Authed) -> SystemStatusOut:
    runs = await latest_runs(db)
    fresh = await data_freshness(db, clock)
    return SystemStatusOut(
        server_time=clock.now(),
        jobs=[JobRunOut.model_validate(run) for run in runs],
        data=DataFreshnessOut(**asdict(fresh)),
        sources=[
            SourceStatusOut(
                capability=s.capability,
                source=s.source,
                state=s.state,
                failures=s.failures,
                last_error=s.last_error,
            )
            for s in registry()
        ],
    )
