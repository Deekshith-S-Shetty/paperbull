import asyncio
import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import delete, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from paperbull.accounts.errors import EmailAlreadyRegistered, InvalidCredentials, WeakPassword
from paperbull.accounts.models import User, UserSession
from paperbull.accounts.passwords import DUMMY_HASH, hash_password, needs_rehash, verify_password
from paperbull.platform.clock import Clock

MIN_PASSWORD_LENGTH = 10


@dataclass(frozen=True)
class IssuedSession:
    token: str
    csrf_token: str
    expires_at: datetime


@dataclass(frozen=True)
class SessionContext:
    user: User
    csrf_token: str
    token_hash: str


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _normalise_email(email: str) -> str:
    return email.strip().lower()


class AccountsService:
    def __init__(self, db: AsyncSession, clock: Clock, session_ttl: timedelta) -> None:
        self._db: AsyncSession = db
        self._clock = clock
        self._ttl = session_ttl

    async def signup(self, email: str, password: str) -> User:
        email = _normalise_email(email)
        if len(password) < MIN_PASSWORD_LENGTH:
            raise WeakPassword(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
        if await self._find_by_email(email) is not None:
            raise EmailAlreadyRegistered("An account with this email already exists")
        password_hash = await asyncio.to_thread(hash_password, password)
        user = User(
            id=uuid.uuid4(),
            email=email,
            password_hash=password_hash,
            created_at=self._clock.now(),
        )
        try:
            async with self._db.begin_nested():
                self._db.add(user)
                await self._db.flush()
        except IntegrityError as exc:  # concurrent signup with same email
            raise EmailAlreadyRegistered("An account with this email already exists") from exc
        return user

    async def authenticate(self, email: str, password: str) -> User:
        user = await self._find_by_email(_normalise_email(email))
        if user is None:
            await asyncio.to_thread(verify_password, DUMMY_HASH, password)
            raise InvalidCredentials("Incorrect email or password")
        if not await asyncio.to_thread(verify_password, user.password_hash, password):
            raise InvalidCredentials("Incorrect email or password")
        if needs_rehash(user.password_hash):
            user.password_hash = await asyncio.to_thread(hash_password, password)
        return user

    async def create_session(self, user: User) -> IssuedSession:
        token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(32)
        now = self._clock.now()
        expires_at = now + self._ttl
        self._db.add(
            UserSession(
                token_hash=hash_token(token),
                user_id=user.id,
                csrf_token=csrf_token,
                created_at=now,
                expires_at=expires_at,
            )
        )
        await self._db.flush()
        return IssuedSession(token, csrf_token, expires_at)

    async def resolve_session(self, token: str) -> SessionContext | None:
        token_hash = hash_token(token)
        row = (
            await self._db.execute(
                select(UserSession, User)
                .join(User, User.id == UserSession.user_id)
                .where(UserSession.token_hash == token_hash)
            )
        ).first()
        if row is None:
            return None
        session, user = row._tuple()
        if session.expires_at <= self._clock.now():
            await self.revoke_session(token_hash)
            return None
        return SessionContext(user, session.csrf_token, token_hash)

    async def revoke_session(self, token_hash: str) -> None:
        await self._db.execute(delete(UserSession).where(UserSession.token_hash == token_hash))

    async def purge_expired_sessions(self) -> int:
        result = cast(
            "CursorResult[Any]",
            await self._db.execute(
                delete(UserSession).where(UserSession.expires_at <= self._clock.now())
            ),
        )
        return result.rowcount or 0

    async def _find_by_email(self, email: str) -> User | None:
        stmt = select(User).where(User.email == email)
        coro = self._db.scalar(stmt)
        return await coro
