"""Runtime settings, read from FEEDFORGE_* environment variables.

The defaults point at the local development cluster created by
scripts/setup_db.sql. They are loopback dev passwords, not secrets.
"""

from __future__ import annotations

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

_LOCAL = "127.0.0.1:5432/feedforge_v2"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FEEDFORGE_", extra="ignore")

    app_dsn: str = f"postgresql+psycopg://feedforge_app:feedforge_app_dev@{_LOCAL}"
    owner_dsn: str = f"postgresql+psycopg://feedforge_owner:feedforge_owner_dev@{_LOCAL}"
    worker_dsn: str = f"postgresql+psycopg://feedforge_worker:feedforge_worker_dev@{_LOCAL}"

    pool_size: int = 5
    max_overflow: int = 5

    # Tenants live at <slug>.<base domain>. Anything else is rejected.
    base_domains: tuple[str, ...] = ("feedforge.test",)
    # Client addresses allowed to set X-Forwarded-Host (the reverse proxy).
    trusted_proxies: tuple[str, ...] = ()

    secret_key: SecretStr = SecretStr("dev-only-insecure-secret-change-me")
    admin_token: SecretStr = SecretStr("dev-only-admin-token")
    token_ttl_seconds: int = 3600

    max_feed_bytes: int = 50 * 1024 * 1024
    fetch_timeout_seconds: float = 10.0

    storage_base_url: str = "https://storage.invalid"
    max_upload_bytes: int = 5 * 1024**3
