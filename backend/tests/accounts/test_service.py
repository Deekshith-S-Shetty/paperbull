from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.accounts.errors import EmailAlreadyRegistered, InvalidCredentials, WeakPassword
from paperbull.accounts.service import AccountsService, hash_token
from paperbull.platform.clock import FakeClock

START = datetime(2026, 9, 15, 4, 0, tzinfo=UTC)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(START)


@pytest.fixture
def svc(db_session: AsyncSession, clock: FakeClock) -> AccountsService:
    return AccountsService(db_session, clock, session_ttl=timedelta(days=14))


async def test_signup_normalises_email(svc: AccountsService) -> None:
    user = await svc.signup("  Trader@Example.COM ", "long enough pw")
    assert user.email == "trader@example.com"
    assert user.created_at == START
    assert user.password_hash.startswith("$argon2id$")


async def test_signup_rejects_short_password(svc: AccountsService) -> None:
    with pytest.raises(WeakPassword):
        await svc.signup("a@example.com", "short")


async def test_signup_rejects_duplicate_email(svc: AccountsService) -> None:
    await svc.signup("a@example.com", "long enough pw")
    with pytest.raises(EmailAlreadyRegistered):
        await svc.signup("A@example.com", "another long pw")


async def test_authenticate(svc: AccountsService) -> None:
    await svc.signup("a@example.com", "long enough pw")
    assert (await svc.authenticate("A@EXAMPLE.com", "long enough pw")).email == "a@example.com"
    with pytest.raises(InvalidCredentials):
        await svc.authenticate("a@example.com", "wrong password")
    with pytest.raises(InvalidCredentials):
        await svc.authenticate("nobody@example.com", "long enough pw")


async def test_session_lifecycle(
    svc: AccountsService, db_session: AsyncSession, clock: FakeClock
) -> None:
    user = await svc.signup("a@example.com", "long enough pw")
    issued = await svc.create_session(user)
    await db_session.commit()
    assert issued.expires_at == START + timedelta(days=14)
    assert len(issued.token) >= 40 and len(issued.csrf_token) >= 40

    ctx = await svc.resolve_session(issued.token)
    assert ctx is not None
    assert ctx.user.id == user.id
    assert ctx.csrf_token == issued.csrf_token
    assert ctx.token_hash == hash_token(issued.token)

    assert await svc.resolve_session("not-a-real-token") is None

    await svc.revoke_session(ctx.token_hash)
    await db_session.commit()
    assert await svc.resolve_session(issued.token) is None


async def test_expired_session_is_rejected_and_deleted(
    svc: AccountsService, db_session: AsyncSession, clock: FakeClock
) -> None:
    user = await svc.signup("a@example.com", "long enough pw")
    issued = await svc.create_session(user)
    await db_session.commit()
    clock.advance(timedelta(days=14, seconds=1))
    assert await svc.resolve_session(issued.token) is None
    await db_session.commit()
    clock.set(START)
    assert await svc.resolve_session(issued.token) is None  # row was deleted
