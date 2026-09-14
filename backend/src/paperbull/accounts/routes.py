import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, EmailStr, Field

from paperbull.accounts.errors import InvalidCredentials
from paperbull.accounts.models import User
from paperbull.accounts.rate_limit import LoginRateLimiter, login_key
from paperbull.accounts.service import IssuedSession, SessionContext
from paperbull.api.deps import (
    SESSION_COOKIE,
    Accounts,
    AppSettings,
    DbSession,
    current_session,
    get_login_limiter,
    require_csrf,
)
from paperbull.config import Settings

router = APIRouter(prefix="/auth", tags=["auth"])


class Credentials(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)


class UserOut(BaseModel):
    id: uuid.UUID
    email: str


class AuthOut(BaseModel):
    user: UserOut
    csrf_token: str


def _auth_out(user: User, csrf_token: str) -> AuthOut:
    return AuthOut(user=UserOut(id=user.id, email=user.email), csrf_token=csrf_token)


def _set_session_cookie(response: Response, issued: IssuedSession, settings: Settings) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        issued.token,
        expires=issued.expires_at,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )


@router.post("/signup", status_code=201)
async def signup(
    body: Credentials, response: Response, db: DbSession, accounts: Accounts, settings: AppSettings
) -> AuthOut:
    user = await accounts.signup(body.email, body.password)
    issued = await accounts.create_session(user)
    await db.commit()
    _set_session_cookie(response, issued, settings)
    return _auth_out(user, issued.csrf_token)


@router.post("/login")
async def login(
    body: Credentials,
    request: Request,
    response: Response,
    db: DbSession,
    accounts: Accounts,
    settings: AppSettings,
    limiter: Annotated[LoginRateLimiter, Depends(get_login_limiter)],
) -> AuthOut:
    key = login_key(body.email, request.client.host if request.client else "unknown")
    await limiter.check(key)
    try:
        user = await accounts.authenticate(body.email, body.password)
    except InvalidCredentials:
        await limiter.record_failure(key)
        raise
    await limiter.reset(key)
    issued = await accounts.create_session(user)
    await db.commit()
    _set_session_cookie(response, issued, settings)
    return _auth_out(user, issued.csrf_token)


@router.get("/me")
async def me(ctx: Annotated[SessionContext, Depends(current_session)]) -> AuthOut:
    return _auth_out(ctx.user, ctx.csrf_token)


@router.post("/logout", status_code=204)
async def logout(
    response: Response,
    db: DbSession,
    accounts: Accounts,
    ctx: Annotated[SessionContext, Depends(require_csrf)],
) -> Response:
    await accounts.revoke_session(ctx.token_hash)
    await db.commit()
    response.status_code = 204
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response
