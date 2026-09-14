import asyncio
from collections.abc import AsyncIterator

import pytest
from redis.asyncio import Redis

from paperbull.accounts.errors import TooManyAttempts
from paperbull.accounts.rate_limit import LoginRateLimiter, login_key


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[Redis]:
    client = Redis.from_url(redis_url)
    await client.flushdb()
    yield client
    await client.aclose()


def test_login_key_normalises_email() -> None:
    assert login_key(" A@Example.com ", "1.2.3.4") == "ratelimit:login:a@example.com:1.2.3.4"


async def test_blocks_after_max_failures(redis: Redis) -> None:
    limiter = LoginRateLimiter(redis, max_attempts=3, window_seconds=60)
    key = login_key("a@example.com", "1.2.3.4")
    for _ in range(3):
        await limiter.hit(key)
    with pytest.raises(TooManyAttempts, match="Try again in"):
        await limiter.hit(key)


async def test_window_expiry_is_set_on_first_hit(redis: Redis) -> None:
    limiter = LoginRateLimiter(redis, max_attempts=3, window_seconds=60)
    key = login_key("a@example.com", "1.2.3.4")
    await limiter.hit(key)
    ttl = await redis.ttl(key)
    assert 0 < ttl <= 60


async def test_window_expiry_is_not_extended_by_later_hits(redis: Redis) -> None:
    limiter = LoginRateLimiter(redis, max_attempts=3, window_seconds=60)
    key = login_key("a@example.com", "1.2.3.4")
    await limiter.hit(key)
    first_ttl = await redis.ttl(key)
    await limiter.hit(key)
    second_ttl = await redis.ttl(key)
    assert second_ttl <= first_ttl


async def test_reset_clears_failures(redis: Redis) -> None:
    limiter = LoginRateLimiter(redis, max_attempts=1, window_seconds=60)
    key = login_key("a@example.com", "1.2.3.4")
    await limiter.hit(key)
    await limiter.reset(key)
    await limiter.hit(key)  # does not raise


async def test_keys_are_independent(redis: Redis) -> None:
    limiter = LoginRateLimiter(redis, max_attempts=1, window_seconds=60)
    await limiter.hit(login_key("a@example.com", "1.1.1.1"))
    await limiter.hit(login_key("a@example.com", "2.2.2.2"))
    await limiter.hit(login_key("b@example.com", "1.1.1.1"))


async def test_hit_heals_key_without_ttl(redis: Redis) -> None:
    limiter = LoginRateLimiter(redis, max_attempts=3, window_seconds=60)
    key = login_key("a@example.com", "1.2.3.4")
    # Simulate a crash: key exists with count but no TTL
    await redis.set(key, 2)
    # Another hit should heal the missing TTL
    await limiter.hit(key)
    ttl = await redis.ttl(key)
    assert 0 < ttl <= 60
    assert int(await redis.get(key)) == 3


async def test_concurrent_hits_allow_exactly_max_attempts(redis: Redis) -> None:
    limiter = LoginRateLimiter(redis, max_attempts=3, window_seconds=60)
    key = login_key("a@example.com", "1.2.3.4")
    results = await asyncio.gather(*(limiter.hit(key) for _ in range(10)), return_exceptions=True)
    successes = [r for r in results if r is None]
    failures = [r for r in results if isinstance(r, TooManyAttempts)]
    assert len(successes) == 3
    assert len(failures) == 7
