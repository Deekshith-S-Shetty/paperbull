from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.testclient import TestClient

from paperbull.api.app import create_app
from paperbull.config import Settings
from paperbull.platform.clock import FakeClock

PASSWORD = "long enough pw"


def _harness_clock_start() -> datetime:
    """Pick a "now" for the fake clock that stays valid forever.

    Two invariants must hold: (1) it sits inside an NSE trading session --
    09:15-15:30 IST on a trading day -- so order-fill tests can rely on
    "market is open" behaving correctly, and (2) it is close enough to real
    wall-clock time that session cookies (Settings.session_ttl_days) issued
    against it are still unexpired when httpx's cookie jar checks them.

    A hardcoded date can only satisfy #2 for as long as session_ttl_days
    allows (see the incident this fixed: a clock hardcoded to 2026-09-15
    quietly expired every test cookie once real time passed 2026-09-29).
    Anchoring to the real date -- stepped back to the most recent weekday --
    satisfies both permanently. The test trading calendar is normally empty,
    so any weekday counts as a trading day; no holiday logic is needed.
    """
    today = datetime.now(UTC).date()
    while today.weekday() >= 5:  # Saturday=5, Sunday=6 -> step back to Friday
        today -= timedelta(days=1)
    return datetime(today.year, today.month, today.day, 4, 0, tzinfo=UTC)  # 09:30 IST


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
    clock = FakeClock(_harness_clock_start())
    app = create_app(settings.model_copy(update={"login_max_attempts": 3}), clock=clock)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield ApiHarness(client, clock, app)
    await app.state.redis.aclose()
    await app.state.engine.dispose()


@pytest.fixture
def ws_client(api: ApiHarness) -> Iterator[TestClient]:
    """A synchronous client, the only way to open a WebSocket against the app.

    Starlette drives the app on its own event loop in a background thread, so
    *everything* a WebSocket test asks of the app -- signing in included --
    must go through this client: the app's Postgres and Redis pools cannot be
    shared with the pytest event loop without their connections breaking.
    """
    with TestClient(api.app, base_url="http://testserver") as client:
        yield client


def sync_signup(client: TestClient, email: str, password: str = PASSWORD) -> None:
    resp = client.post("/api/v1/auth/signup", json={"email": email, "password": password})
    assert resp.status_code == 201, resp.text


async def signup(client: AsyncClient, email: str, password: str = PASSWORD) -> dict[str, Any]:
    resp = await client.post("/api/v1/auth/signup", json={"email": email, "password": password})
    assert resp.status_code == 201, resp.text
    body: dict[str, Any] = resp.json()
    return body
