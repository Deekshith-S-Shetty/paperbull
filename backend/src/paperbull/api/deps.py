import hmac
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Annotated

from fastapi import Depends, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.accounts.errors import CsrfFailed, NotAuthenticated
from paperbull.accounts.rate_limit import LoginRateLimiter
from paperbull.accounts.service import AccountsService, SessionContext
from paperbull.config import Settings
from paperbull.market_data.live.store import TickStore
from paperbull.platform.clock import Clock

SESSION_COOKIE = "pb_session"
CSRF_HEADER = "X-CSRF-Token"


def get_app_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_clock(request: Request) -> Clock:
    clock: Clock = request.app.state.clock
    return clock


def get_redis(request: Request) -> Redis:
    return request.app.state.redis


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.sessionmaker() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


DbSession = Annotated[AsyncSession, Depends(get_db)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]
ClockDep = Annotated[Clock, Depends(get_clock)]
RedisDep = Annotated[Redis, Depends(get_redis)]


def get_accounts(db: DbSession, clock: ClockDep, settings: AppSettings) -> AccountsService:
    return AccountsService(db, clock, timedelta(days=settings.session_ttl_days))


def get_login_limiter(
    redis: Annotated[Redis, Depends(get_redis)], settings: AppSettings
) -> LoginRateLimiter:
    return LoginRateLimiter(redis, settings.login_max_attempts, settings.login_window_seconds)


Accounts = Annotated[AccountsService, Depends(get_accounts)]


async def current_session(request: Request, accounts: Accounts) -> SessionContext:
    token = request.cookies.get(SESSION_COOKIE)
    ctx = await accounts.resolve_session(token) if token else None
    if ctx is None:
        raise NotAuthenticated("Please log in")
    return ctx


Authed = Annotated[SessionContext, Depends(current_session)]


async def require_csrf(request: Request, ctx: Authed) -> SessionContext:
    sent = request.headers.get(CSRF_HEADER, "")
    if not hmac.compare_digest(sent, ctx.csrf_token):
        raise CsrfFailed("Missing or invalid CSRF token")
    return ctx


def get_tick_store(
    redis: Annotated[Redis, Depends(get_redis)],
    clock: ClockDep,
    settings: AppSettings,
) -> TickStore:
    return TickStore(
        redis,
        clock,
        quote_ttl_seconds=settings.live_quote_ttl_seconds,
        interest_ttl_seconds=settings.live_interest_ttl_seconds,
    )


TickStoreDep = Annotated[TickStore, Depends(get_tick_store)]
