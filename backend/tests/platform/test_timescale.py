from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def test_timescaledb_extension_created_by_migrations(db_session: AsyncSession) -> None:
    version = await db_session.scalar(
        text("SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
    )
    assert version == "2.30.0"
