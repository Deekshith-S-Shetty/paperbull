from pathlib import Path

import pytest

from paperbull.config import Settings


def test_defaults_are_dev_friendly(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("PAPERBULL_ENV", "PAPERBULL_DATABASE_URL", "PAPERBULL_REDIS_URL"):
        monkeypatch.delenv(key, raising=False)
    s = Settings(_env_file=None)
    assert s.env == "dev"
    assert s.database_url.startswith("postgresql+asyncpg://")
    assert s.session_ttl_days == 14
    assert s.cookie_secure is False
    assert s.login_max_attempts == 5
    assert s.login_window_seconds == 900


def test_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAPERBULL_ENV", "test")
    monkeypatch.setenv("PAPERBULL_DATABASE_URL", "postgresql+asyncpg://u:p@db:5432/x")
    s = Settings(_env_file=None)
    assert s.env == "test"
    assert s.sync_database_url == "postgresql+psycopg://u:p@db:5432/x"


def test_explicit_env_file_is_honoured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAPERBULL_SESSION_TTL_DAYS", raising=False)
    env_path = tmp_path / ".env"
    env_path.write_text("PAPERBULL_SESSION_TTL_DAYS=7\n")
    s = Settings(_env_file=env_path)
    assert s.session_ttl_days == 7


def test_empty_upstox_token_expires_on_uses_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty PAPERBULL_UPSTOX_TOKEN_EXPIRES_ON should not crash Settings (env_ignore_empty)."""
    monkeypatch.setenv("PAPERBULL_UPSTOX_TOKEN_EXPIRES_ON", "")
    monkeypatch.setenv("PAPERBULL_UPSTOX_ACCESS_TOKEN", "")
    s = Settings(_env_file=None)
    assert s.upstox_token_expires_on is None
    assert s.upstox_enabled is False
