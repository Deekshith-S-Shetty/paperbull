import asyncio
import sys
from pathlib import Path

from paperbull.config import get_settings
from paperbull.market_data.calendar.repository import parse_calendar_yaml, upsert_days
from paperbull.platform.db import make_engine, make_sessionmaker


async def seed(path: Path, database_url: str) -> int:
    engine = make_engine(database_url)
    try:
        async with make_sessionmaker(engine)() as session:
            text = await asyncio.to_thread(path.read_text)
            count = await upsert_days(session, parse_calendar_yaml(text))
            await session.commit()
            return count
    finally:
        await engine.dispose()


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: python -m paperbull.market_data.calendar.seed <calendar.yaml>")
    count = asyncio.run(seed(Path(sys.argv[1]), get_settings().database_url))
    print(f"upserted {count} calendar days")


if __name__ == "__main__":
    main()
