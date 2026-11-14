"""
Ledger Configuration.
All tunables controlled via environment variables or .env file.
"""

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── Environment ──────────────────────────────────────────────
    app_env: Literal["production", "development", "testing"] = "development"
    app_version: str = "1.0.0"
    debug: bool = False

    # ── Server ───────────────────────────────────────────────────
    host: str = "127.0.0.1"
    port: int = 8084

    # ── Database ─────────────────────────────────────────────────
    db_host: str = "localhost"
    db_port: int = 3306
    db_name: str = "ledger"
    db_user: str = "ledger_api"
    db_password: str = ""
    db_pool_size: int = 5
    db_max_overflow: int = 5

    # ── Redis ────────────────────────────────────────────────────
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_db: int = 5

    # ── Plaid ────────────────────────────────────────────────────
    plaid_client_id: str = ""
    plaid_secret: str = ""
    plaid_env: Literal["sandbox", "production"] = "production"
    plaid_max_items: int = 10
    plaid_history_days: int = 730

    # ── Encryption (for Plaid access tokens) ─────────────────────
    plaid_encryption_key: str = ""

    # ── Sync ─────────────────────────────────────────────────────
    sync_interval_hours: int = 6
    sync_initial_delay_seconds: int = 100
    sync_batch_size: int = 500

    # ── Dashboard Auth ───────────────────────────────────────────
    admin_username: str = "admin"
    admin_password_hash: str = ""

    # ── Display ──────────────────────────────────────────────────
    display_timezone: str = "US/Eastern"

    @property
    def database_url(self) -> URL:
        # A URL object, not an interpolated string: a password containing
        # "@", "/", ":" or "%" would otherwise change the parsed host.
        # Pass it to create_engine as is; str(URL) masks the password.
        return URL.create(
            "mysql+pymysql",
            username=self.db_user,
            password=self.db_password,
            host=self.db_host,
            port=self.db_port,
            database=self.db_name,
            query={"charset": "utf8mb4"},
        )

    @property
    def plaid_host(self) -> str:
        from plaid import Environment
        return {
            "sandbox": Environment.Sandbox,
            "production": Environment.Production,
        }[self.plaid_env]


@lru_cache
def get_settings() -> Settings:
    return Settings()
