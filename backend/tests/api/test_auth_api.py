import time
from datetime import timedelta

from tests.api.conftest import PASSWORD, ApiHarness, signup


async def test_signup_sets_http_only_cookie_and_returns_csrf(api: ApiHarness) -> None:
    resp = await api.client.post(
        "/api/v1/auth/signup", json={"email": "Trader@Example.com", "password": PASSWORD}
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["user"]["email"] == "trader@example.com"
    assert len(body["csrf_token"]) >= 40
    cookie = resp.headers["set-cookie"].lower()
    assert "pb_session=" in cookie and "httponly" in cookie and "samesite=lax" in cookie


async def test_me_requires_session(api: ApiHarness) -> None:
    resp = await api.client.get("/api/v1/auth/me")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "not_authenticated"


async def test_me_returns_user_and_csrf(api: ApiHarness) -> None:
    created = await signup(api.client, "a@example.com")
    resp = await api.client.get("/api/v1/auth/me")
    assert resp.status_code == 200
    assert resp.json() == created


async def test_duplicate_signup_conflict(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    resp = await api.client.post(
        "/api/v1/auth/signup", json={"email": "a@example.com", "password": PASSWORD}
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "email_taken"


async def test_weak_password(api: ApiHarness) -> None:
    resp = await api.client.post(
        "/api/v1/auth/signup", json={"email": "a@example.com", "password": "short"}
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "weak_password"


async def test_login_and_logout_flow(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    api.client.cookies.clear()

    login = await api.client.post(
        "/api/v1/auth/login", json={"email": "a@example.com", "password": PASSWORD}
    )
    assert login.status_code == 200
    csrf = login.json()["csrf_token"]

    no_csrf = await api.client.post("/api/v1/auth/logout")
    assert no_csrf.status_code == 403
    assert no_csrf.json()["error"]["code"] == "csrf_failed"

    logout = await api.client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf})
    assert logout.status_code == 204
    assert (await api.client.get("/api/v1/auth/me")).status_code == 401


async def test_wrong_password_then_rate_limited(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    api.client.cookies.clear()
    bad = {"email": "a@example.com", "password": "wrong password!"}
    for _ in range(3):
        resp = await api.client.post("/api/v1/auth/login", json=bad)
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "invalid_credentials"
    good = {"email": "a@example.com", "password": PASSWORD}
    blocked = await api.client.post("/api/v1/auth/login", json=good)
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "too_many_attempts"


async def test_successful_login_resets_failures(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    bad = {"email": "a@example.com", "password": "wrong password!"}
    good = {"email": "a@example.com", "password": PASSWORD}
    for _ in range(2):
        await api.client.post("/api/v1/auth/login", json=bad)
    assert (await api.client.post("/api/v1/auth/login", json=good)).status_code == 200
    for _ in range(2):
        await api.client.post("/api/v1/auth/login", json=bad)
    assert (await api.client.post("/api/v1/auth/login", json=good)).status_code == 200


async def test_session_expires(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    api.clock.advance(timedelta(days=14, seconds=1))
    assert (await api.client.get("/api/v1/auth/me")).status_code == 401


async def test_session_cookie_survives_real_wall_clock_time(api: ApiHarness) -> None:
    """Regression for the harness's fake clock drifting away from real time.

    The session cookie's `expires` is computed from the *fake* clock
    (`session_ttl_days` after it), but httpx's cookie jar discards cookies
    against *real* wall-clock time. A harness clock hardcoded to a fixed
    calendar date eventually falls more than `session_ttl_days` behind real
    time, at which point every cookie is issued already-expired from the
    jar's point of view and every authenticated request in the suite starts
    401ing -- silently, since each test looks like an auth bug rather than a
    stale fixture. This must keep passing no matter when CI happens to run.
    """
    await signup(api.client, "a@example.com")

    session_cookies = [c for c in api.client.cookies.jar if c.name == "pb_session"]
    assert len(session_cookies) == 1, "signup must set exactly one pb_session cookie"
    [cookie] = session_cookies
    assert cookie.expires is not None
    assert cookie.expires > time.time(), "session cookie must not be expired against real time"

    resp = await api.client.get("/api/v1/auth/me")
    assert resp.status_code == 200
    assert "pb_session" in api.client.cookies
