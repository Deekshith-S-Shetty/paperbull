from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def test_database_reachable_with_timescale(db_session: AsyncSession) -> None:
    result = await db_session.execute(
        text("SELECT extname FROM pg_extension WHERE extname = 'timescaledb'")
    )
    assert result.scalar_one() == "timescaledb"


async def test_session_can_round_trip(db_session: AsyncSession) -> None:
    result = await db_session.execute(text("SELECT 1 + 1"))
    assert result.scalar_one() == 2
