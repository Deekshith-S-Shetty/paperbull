from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.api.app import create_app
from paperbull.config import Settings
from paperbull.platform.clock import FakeClock

PASSWORD = "long enough pw"


@dataclass
class ApiHarness:
    client: AsyncClient
    clock: FakeClock
    app: FastAPI


@pytest.fixture
async def api(
    settings: Settings, db_session: AsyncSession, redis_url: str
) -> AsyncIterator[ApiHarness]:
    r = Redis.from_url(redis_url)
    await r.flushdb()
    await r.aclose()
    clock = FakeClock(datetime(2026, 9, 15, 4, 0, tzinfo=UTC))
    app = create_app(settings.model_copy(update={"login_max_attempts": 3}), clock=clock)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield ApiHarness(client, clock, app)
    await app.state.redis.aclose()
    await app.state.engine.dispose()


async def signup(client: AsyncClient, email: str, password: str = PASSWORD) -> dict[str, Any]:
    resp = await client.post("/api/v1/auth/signup", json={"email": email, "password": password})
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body
