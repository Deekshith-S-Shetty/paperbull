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
        await limiter.check(key)
        await limiter.record_failure(key)
    with pytest.raises(TooManyAttempts, match="Try again in"):
        await limiter.check(key)


async def test_window_expiry_is_set_on_first_failure(redis: Redis) -> None:
    limiter = LoginRateLimiter(redis, max_attempts=3, window_seconds=60)
    key = login_key("a@example.com", "1.2.3.4")
    await limiter.record_failure(key)
    await limiter.record_failure(key)
    ttl = await redis.ttl(key)
    assert 0 < ttl <= 60


async def test_reset_clears_failures(redis: Redis) -> None:
    limiter = LoginRateLimiter(redis, max_attempts=1, window_seconds=60)
    key = login_key("a@example.com", "1.2.3.4")
    await limiter.record_failure(key)
    await limiter.reset(key)
    await limiter.check(key)  # does not raise


async def test_keys_are_independent(redis: Redis) -> None:
    limiter = LoginRateLimiter(redis, max_attempts=1, window_seconds=60)
    await limiter.record_failure(login_key("a@example.com", "1.1.1.1"))
    await limiter.check(login_key("a@example.com", "2.2.2.2"))
    await limiter.check(login_key("b@example.com", "1.1.1.1"))


async def test_record_failure_heals_key_without_ttl(redis: Redis) -> None:
    limiter = LoginRateLimiter(redis, max_attempts=3, window_seconds=60)
    key = login_key("a@example.com", "1.2.3.4")
    # Simulate a crash: key exists with count but no TTL
    await redis.set(key, 2)
    # Record another failure, which should heal the missing TTL
    await limiter.record_failure(key)
    # Verify the count increased and TTL was set
    ttl = await redis.ttl(key)
    assert 0 < ttl <= 60
    assert int(await redis.get(key)) == 3
