import pytest

from paperbull.config import Settings


def test_defaults_are_dev_friendly(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("PAPERBULL_ENV", "PAPERBULL_DATABASE_URL", "PAPERBULL_REDIS_URL"):
        monkeypatch.delenv(key, raising=False)
    s = Settings()
    assert s.env == "dev"
    assert s.database_url.startswith("postgresql+asyncpg://")
    assert s.session_ttl_days == 14
    assert s.cookie_secure is False
    assert s.login_max_attempts == 5
    assert s.login_window_seconds == 900


def test_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAPERBULL_ENV", "test")
    monkeypatch.setenv("PAPERBULL_DATABASE_URL", "postgresql+asyncpg://u:p@db:5432/x")
    s = Settings()
    assert s.env == "test"
    assert s.sync_database_url == "postgresql+psycopg://u:p@db:5432/x"
