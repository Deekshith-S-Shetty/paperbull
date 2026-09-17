from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.accounts.service import AccountsService
from paperbull.platform.clock import Clock


async def purge_expired_sessions(session: AsyncSession, clock: Clock) -> str:
    # session_ttl is irrelevant for purging; expiry is stored per session row.
    purged = await AccountsService(session, clock, timedelta(0)).purge_expired_sessions()
    return f"purged={purged}"
