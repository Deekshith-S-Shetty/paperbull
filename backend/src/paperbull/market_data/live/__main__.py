import asyncio
import logging

from redis.asyncio import Redis

from paperbull.config import get_settings
from paperbull.market_data.live.streamer import StreamerUnhealthy, build_streamer
from paperbull.platform.db import make_engine, make_sessionmaker
from paperbull.platform.logging import configure_logging

log = logging.getLogger(__name__)


async def amain() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    engine = make_engine(settings.database_url)
    redis = Redis.from_url(settings.redis_url)
    try:
        streamer = build_streamer(settings, make_sessionmaker(engine), redis)
        if streamer is None:
            log.info("streamer disabled (PAPERBULL_LIVE_SOURCE=off)")
            return
        log.info("streamer starting (source=%s)", settings.live_source)
        await streamer.run()
    finally:
        await redis.aclose()
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(amain())
    except StreamerUnhealthy as exc:
        # A dependency stayed broken for longer than any loop can ride out.
        # Exit non-zero so the supervisor restarts the container (spec §9.1)
        # instead of leaving a live-looking process that produces nothing.
        log.critical("streamer exiting for a restart: %s", exc)
        raise SystemExit(1) from None
