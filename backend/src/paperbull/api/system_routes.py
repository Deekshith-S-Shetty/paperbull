from dataclasses import asdict
from datetime import date, datetime

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict

from paperbull.api.deps import AppSettings, Authed, ClockDep, DbSession
from paperbull.market_data.sources.router import registry
from paperbull.market_data.status import data_freshness
from paperbull.platform.jobs.runner import latest_runs

router = APIRouter(tags=["system"])


def _detail(detail: str, *, status: str, expose: bool) -> str:
    """Redact a failed job's detail outside dev; leave everything else alone.

    Only a failed run's detail is exception text (`"NseBlocked: NSE refused
    the request (403) for https://..."`) that can carry a URL or payload
    fragment worth hiding from end users. A successful or skipped run's
    detail is a counter line like "written=2650 rejected=0 ..." -- redacting
    that would just be confusing, and its first segment happens to contain a
    space anyway, so it is excluded from the guard rather than relying on
    that accident.
    """
    if expose or status != "failed" or not detail:
        return detail
    head = detail.split(":", 1)[0].strip()
    # Keep the exception class (useful, non-identifying); drop URLs and payload text.
    return head if head and " " not in head else "error"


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
async def system_status(
    db: DbSession, clock: ClockDep, settings: AppSettings, _: Authed
) -> SystemStatusOut:
    runs = await latest_runs(db)
    fresh = await data_freshness(db, clock)
    jobs = [
        JobRunOut.model_validate(run).model_copy(
            update={
                "detail": _detail(run.detail, status=run.status, expose=settings.expose_job_errors)
            }
        )
        for run in runs
    ]
    return SystemStatusOut(
        server_time=clock.now(),
        jobs=jobs,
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
