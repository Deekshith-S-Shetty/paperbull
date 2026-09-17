from dataclasses import asdict
from datetime import date, datetime

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict

from paperbull.api.deps import Authed, ClockDep, DbSession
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


class SystemStatusOut(BaseModel):
    server_time: datetime
    jobs: list[JobRunOut]
    data: DataFreshnessOut


@router.get("/system/status")
async def system_status(db: DbSession, clock: ClockDep, _: Authed) -> SystemStatusOut:
    runs = await latest_runs(db)
    fresh = await data_freshness(db, clock)
    return SystemStatusOut(
        server_time=clock.now(),
        jobs=[JobRunOut.model_validate(run) for run in runs],
        data=DataFreshnessOut(**asdict(fresh)),
    )
