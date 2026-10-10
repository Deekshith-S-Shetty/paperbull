from datetime import date

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.config import Settings, get_settings
from paperbull.market_data.jobs import JobDeps, MarketJob
from paperbull.market_data.nse.http import NseHttp
from paperbull.market_data.yf.adapter import YFinanceAdapter
from paperbull.platform.clock import IST, Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.jobs.runner import JobOutcome, run_job


async def run_scheduled(
    job_name: str,
    job: MarketJob,
    *,
    day: date | None = None,
    settings: Settings | None = None,
    clock: Clock | None = None,
) -> JobOutcome:
    settings = settings or get_settings()
    clock = clock or SystemClock()
    trading_date = day or clock.now().astimezone(IST).date()
    engine = make_engine(settings.database_url)
    # Every scheduled job gets a real Redis client, even the ones that never
    # touch `deps.redis` (most of them) -- cheaper to always build one here
    # than to special-case the two jobs (session_open_fills,
    # exit_date_triggers) that need it for fire_trigger's plan-clearing.
    redis = Redis.from_url(settings.redis_url)
    try:
        async with (
            NseHttp(settings.cache_dir, min_interval=settings.nse_min_interval_seconds) as http,
            NseHttp(
                settings.cache_dir / "assets",
                min_interval=settings.nse_min_interval_seconds,
                headers={"User-Agent": "PaperBull/1.0 (+market data sync)", "Accept": "*/*"},
            ) as assets,
        ):
            deps = JobDeps(
                http=http,
                clock=clock,
                assets=assets,
                yahoo=YFinanceAdapter(clock=clock),
                redis=redis,
            )

            async def call(session: AsyncSession) -> str:
                return await job(session, deps, trading_date)

            return await run_job(make_sessionmaker(engine), clock, job_name, trading_date, call)
    finally:
        await redis.aclose()
        await engine.dispose()
