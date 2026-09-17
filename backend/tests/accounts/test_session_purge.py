from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.accounts.jobs import purge_expired_sessions
from paperbull.accounts.service import AccountsService
from paperbull.platform.clock import FakeClock


async def test_purges_only_expired_sessions(db_session: AsyncSession) -> None:
    clock = FakeClock(datetime(2026, 9, 1, 4, 0, tzinfo=UTC))
    svc = AccountsService(db_session, clock, session_ttl=timedelta(days=14))
    user = await svc.signup("a@example.com", "long enough pw")
    old = await svc.create_session(user)
    clock.advance(timedelta(days=10))
    fresh = await svc.create_session(user)
    await db_session.commit()
    clock.advance(timedelta(days=5))
    assert await purge_expired_sessions(db_session, clock) == "purged=1"
    await db_session.commit()
    assert await svc.resolve_session(old.token) is None
    assert await svc.resolve_session(fresh.token) is not None
