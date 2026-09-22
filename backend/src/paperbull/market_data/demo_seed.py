import asyncio
from datetime import date
from functools import partial
from pathlib import Path

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from paperbull.config import get_settings
from paperbull.market_data.calendar.repository import parse_calendar_yaml, upsert_days
from paperbull.market_data.candles.ingest import ingest_day
from paperbull.market_data.instruments.service import InstrumentsService
from paperbull.market_data.jobs import EOD_SOURCE
from paperbull.market_data.live.seed import seed_live_demo
from paperbull.market_data.nse.parsers import ParsedBhavcopy, parse_equity_list, parse_udiff
from paperbull.platform.clock import Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.jobs.runner import JobOutcome, run_job

BACKEND_ROOT = Path(__file__).resolve().parents[3]
DEMO_DIR = BACKEND_ROOT / "data" / "demo"
CALENDAR_FILE = BACKEND_ROOT / "data" / "nse_calendar_2026.yaml"
MASTER_AS_OF = date(2026, 9, 11)


def _read_demo_files() -> tuple[str, str, list[str]]:
    bhavcopies = [p.read_text() for p in sorted(DEMO_DIR.glob("BhavCopy_NSE_CM_*.csv"))]
    return CALENDAR_FILE.read_text(), (DEMO_DIR / "EQUITY_L.csv").read_text(), bhavcopies


async def _ingest(session: AsyncSession, *, clock: Clock, day: date, parsed: ParsedBhavcopy) -> str:
    return (await ingest_day(session, clock, day, parsed, {}, EOD_SOURCE)).summary()


async def seed_demo(sm: async_sessionmaker[AsyncSession], clock: Clock) -> list[JobOutcome]:
    calendar_text, master_text, bhavcopies = await asyncio.to_thread(_read_demo_files)
    async with sm() as session:
        await upsert_days(session, parse_calendar_yaml(calendar_text))
        await InstrumentsService(session, clock).sync_equity_master(
            parse_equity_list(master_text), MASTER_AS_OF
        )
        await session.commit()
    outcomes: list[JobOutcome] = []
    for text in bhavcopies:
        parsed = parse_udiff(text)
        day = parsed.rows[0].trade_date
        outcomes.append(
            await run_job(
                sm, clock, "eod_ingest", day, partial(_ingest, clock=clock, day=day, parsed=parsed)
            )
        )
    return outcomes


async def _main() -> list[JobOutcome]:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    redis = Redis.from_url(settings.redis_url)
    try:
        sm = make_sessionmaker(engine)
        clock = SystemClock()
        outcomes = await seed_demo(sm, clock)
        # Also seed a few replay ticks, so a freshly seeded dev database shows
        # prices in the UI without a streamer running. Marked delayed/replay
        # -- never live -- since these ticks never touched a broker.
        await seed_live_demo(settings, sm, redis, clock)
        return outcomes
    finally:
        await redis.aclose()
        await engine.dispose()


def main() -> None:
    for outcome in asyncio.run(_main()):
        print(f"{outcome.trading_date} {outcome.status} {outcome.detail}")


if __name__ == "__main__":
    main()
