from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from redis.asyncio import Redis

from paperbull.accounts.routes import router as auth_router
from paperbull.api.errors import register_error_handlers
from paperbull.api.middleware import RequestIdMiddleware
from paperbull.api.system_routes import router as system_router
from paperbull.config import Settings, get_settings
from paperbull.market_data.live_routes import router as live_router
from paperbull.market_data.routes import router as market_data_router
from paperbull.market_data.ws import router as ws_router
from paperbull.platform.clock import Clock, SystemClock
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.logging import configure_logging
from paperbull.recommendations.arena.routes import router as arena_router
from paperbull.sentiment.routes import router as sentiment_router
from paperbull.trading.routes import router as trading_router


def create_app(settings: Settings | None = None, clock: Clock | None = None) -> FastAPI:
    settings = settings or get_settings()
    if settings.env != "test":
        configure_logging(settings.log_level)
    engine = make_engine(settings.database_url)
    redis = Redis.from_url(settings.redis_url)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await redis.aclose()
        await engine.dispose()

    app = FastAPI(title="PaperBull", lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessionmaker = make_sessionmaker(engine)
    app.state.redis = redis
    app.state.clock = clock or SystemClock()

    app.add_middleware(RequestIdMiddleware)
    register_error_handlers(app)

    api = APIRouter(prefix="/api/v1")

    @api.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    api.include_router(auth_router)
    api.include_router(market_data_router)
    api.include_router(live_router)
    api.include_router(sentiment_router)
    api.include_router(ws_router)
    api.include_router(system_router)
    api.include_router(trading_router)
    api.include_router(arena_router)
    app.include_router(api)
    return app
