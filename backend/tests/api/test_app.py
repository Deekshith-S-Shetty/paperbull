from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from tests.api.conftest import ApiHarness


async def test_health(api: ApiHarness) -> None:
    resp = await api.client.get("/api/v1/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


async def test_request_id_generated_and_echoed(api: ApiHarness) -> None:
    generated = await api.client.get("/api/v1/health")
    assert len(generated.headers["X-Request-ID"]) == 32
    echoed = await api.client.get("/api/v1/health", headers={"X-Request-ID": "abc123"})
    assert echoed.headers["X-Request-ID"] == "abc123"


async def test_invalid_request_id_is_replaced(api: ApiHarness) -> None:
    too_long = await api.client.get("/api/v1/health", headers={"X-Request-ID": "a" * 200})
    assert too_long.headers["X-Request-ID"] != "a" * 200
    assert len(too_long.headers["X-Request-ID"]) == 32

    with_space = await api.client.get("/api/v1/health", headers={"X-Request-ID": "has a space"})
    assert with_space.headers["X-Request-ID"] != "has a space"
    assert len(with_space.headers["X-Request-ID"]) == 32


async def test_validation_error_envelope(api: ApiHarness) -> None:
    resp = await api.client.post("/api/v1/auth/login", json={"email": "not-an-email"})
    assert resp.status_code == 422
    err = resp.json()["error"]
    assert err["code"] == "validation_error"
    assert err["request_id"] == resp.headers["X-Request-ID"]


async def test_not_found_envelope(api: ApiHarness) -> None:
    resp = await api.client.get("/api/v1/does-not-exist")
    assert resp.status_code == 404
    err = resp.json()["error"]
    assert err["code"] == "not_found"
    assert err["request_id"] == resp.headers["X-Request-ID"]


async def test_method_not_allowed_envelope(api: ApiHarness) -> None:
    resp = await api.client.get("/api/v1/auth/logout")
    assert resp.status_code == 405
    assert resp.json()["error"]["code"] == "method_not_allowed"


async def test_unhandled_error_envelope(api: ApiHarness) -> None:
    app: FastAPI = api.app

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret detail")

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/boom")
    assert resp.status_code == 500
    body = resp.json()
    assert body["error"]["code"] == "internal_error"
    assert "secret detail" not in resp.text


async def test_request_id_with_trailing_newline_is_replaced(api: ApiHarness) -> None:
    resp = await api.client.get("/api/v1/health", headers={"X-Request-ID": "abc123\n"})
    assert resp.headers["X-Request-ID"] != "abc123\n"
    assert len(resp.headers["X-Request-ID"]) == 32
