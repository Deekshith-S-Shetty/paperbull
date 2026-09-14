from redis.asyncio import Redis

from paperbull.accounts.errors import TooManyAttempts


def login_key(email: str, client_ip: str) -> str:
    return f"ratelimit:login:{email.strip().lower()}:{client_ip}"


class LoginRateLimiter:
    def __init__(self, redis: Redis, max_attempts: int, window_seconds: int) -> None:
        self._redis = redis
        self._max = max_attempts
        self._window = window_seconds

    async def check(self, key: str) -> None:
        failures = int(await self._redis.get(key) or 0)
        if failures >= self._max:
            retry_in = max(int(await self._redis.ttl(key)), 1)
            raise TooManyAttempts(f"Too many login attempts. Try again in {retry_in} seconds.")

    async def record_failure(self, key: str) -> None:
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, self._window, nx=True)
            await pipe.execute()

    async def reset(self, key: str) -> None:
        await self._redis.delete(key)
