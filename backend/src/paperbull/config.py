from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

# config.py -> paperbull -> src -> backend -> repo root
_REPO_ROOT_ENV_FILE = Path(__file__).resolve().parents[3] / ".env"
_BACKEND_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PAPERBULL_",
        env_file=(_REPO_ROOT_ENV_FILE, ".env"),
        env_ignore_empty=True,
        extra="ignore",
    )

    env: Literal["dev", "test", "prod"] = "dev"
    database_url: str = "postgresql+asyncpg://paperbull:paperbull@localhost:5432/paperbull"
    redis_url: str = "redis://localhost:6379/0"
    session_ttl_days: int = 14
    cookie_secure: bool = False
    login_max_attempts: int = 5
    login_window_seconds: int = 900
    log_level: str = "INFO"
    cache_dir: Path = _BACKEND_ROOT / "var" / "cache"
    nse_min_interval_seconds: float = 0.5
    # Off until the ISIN-successions milestone's Task 5 has dry-run and
    # reviewed the first real write (controller ruling, 2026-12-05). The
    # worker runs from the working tree, so without this gate the nightly
    # jobs would start storing successions and re-pointing corporate actions
    # in the live database the moment Task 2's wiring was saved.
    successions_live: bool = False
    # Off until the controller has run the reviewed first write of the
    # ISIN-successions Task 3b ingest (`make corporate-actions-history
    # WRITE=1`). Gates two nightly writes: fetching NSE's `mf` (ETF) and `sme`
    # corporate-action feeds in `sync_corporate_actions`, and the linker's
    # third pass (a lone listing found by issuer prefix and symbol). Separate
    # from `successions_live` because neither depends on a succession.
    extended_actions_live: bool = False
    # Off until the controller launches the Arena's model portfolios (M3e
    # O5, Task 6 fix round). Gates every Arena write the beat schedules:
    # the nightly model-portfolio runner (23:50, the 07:15 catch-up and the
    # tail of the 08:45 corporate-actions job), the semiannual backtest
    # cycle and the monthly champion re-evaluation (Task 7). The Beat
    # entries are committed; with this off each returns
    # "skipped: arena_models_live off" and writes nothing. Launch is
    # `make arena-launch WRITE=1` plus `PAPERBULL_ARENA_MODELS_LIVE=true`.
    arena_models_live: bool = False
    # M3e R-D: the Arena's ranking window. The owner decided "2022" on
    # 2026-12-09, on the ISIN-successions milestone's clean figures (the
    # M3e rulings note). `"2022"` means `RANKING_WINDOW_CHOICES["2022"]`
    # (2022-01-03) is `oos` (the window every champion is chosen on) and
    # `"2018"` (2018-01-01) is `extended` (display only); the other string
    # value swaps the two. `None` would mean undecided, and
    # `recommendations/arena/backtests.py`'s `--write` refuses in that
    # state (Task 5) -- but the decision is made, so the default is set to
    # it rather than left `None` for a test fixture to discover.
    arena_ranking_window: Literal["2022", "2018"] | None = "2022"
    celery_broker_url: str = "redis://localhost:6379/1"
    upstox_access_token: str = ""
    upstox_base_url: str = "https://api.upstox.com"
    upstox_token_expires_on: date | None = None
    upstox_rate_per_second: int = 10
    upstox_rate_per_minute: int = 120
    upstox_rate_per_half_hour: int = 800
    live_quote_ttl_seconds: int = 900
    live_interest_ttl_seconds: int = 300
    live_source: Literal["auto", "replay", "off"] = "auto"
    live_poll_interval_seconds: float = 3.0
    stream_stale_after_seconds: int = 90

    @property
    def sync_database_url(self) -> str:
        return self.database_url.replace("+asyncpg", "+psycopg", 1)

    @property
    def upstox_enabled(self) -> bool:
        return bool(self.upstox_access_token)

    @property
    def expose_job_errors(self) -> bool:
        return self.env != "prod"


@lru_cache
def get_settings() -> Settings:
    return Settings()
