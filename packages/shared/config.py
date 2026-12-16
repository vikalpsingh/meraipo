from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    openai_api_key: SecretStr = SecretStr("")
    openai_market_model: str = "gpt-6.2-astra"
    x_enabled: bool = False
    x_client_id: str = ""
    x_client_secret: SecretStr = SecretStr("")
    x_redirect_uri: str = ""
    x_expected_user_id: str = ""
    x_monthly_post_limit: int = Field(default=150, ge=1, le=500)
    x_daily_attempt_limit: int = Field(default=1, ge=1, le=3)
    x_max_age_hours: int = Field(default=24, ge=1, le=48)
    environment: str = "development"
    database_url: str = "postgresql+asyncpg://meraipo:meraipo@localhost:5432/meraipo"
    redis_url: str = "redis://localhost:6379/0"
    public_origin: str = "http://localhost:3000"
    demo_mode: bool = False
    email_from: str = "alerts@meraipo.com"
    email_from_name: str = "MeraIPO Alerts"
    ipo_email_sending_enabled: bool = False
    email_batch_size: int = Field(default=20, ge=1, le=100)
    email_max_per_second: float = Field(default=1, gt=0, le=20)
    email_catchup_hours: int = Field(default=4, ge=1, le=12)
    email_ipo_max_age_hours: int = Field(default=48, ge=1, le=72)
    email_max_attempts: int = Field(default=5, ge=1, le=10)
    email_unsubscribe_days: int = Field(default=400, ge=30, le=730)
    email_token_secret: SecretStr = SecretStr("")
    ses_region: str = "ap-south-1"
    ses_configuration_set: str = "meraipo-ipo-alerts"
    ses_sns_topic_arn: str = ""
    email_open_tracking_enabled: bool = False
    email_send_hour_ist: int = Field(default=9, ge=0, le=23)
    email_event_retention_days: int = Field(default=400, ge=90, le=730)
    ga4_property_id: str = ""
    ga4_service_account_file: str = ""
    session_hours: int = 8
    cache_ttl: int = 60
    gmp_ttl_hours: int = 12
    price_ttl_hours: int = 72
    storage_backend: str = "local"
    storage_path: str = "./work/documents"
    s3_bucket: str = ""
    s3_endpoint: str | None = None
    provider_mode: str = "manual"
    ipo_refresh_minutes: int = 240
    results_refresh_minutes: int = 1440
    document_refresh_minutes: int = 1440
    gmp_refresh_minutes: int = 60
    eod_hour_ist: int = 18
    cron_secret: str = ""
    config_encryption_key: SecretStr = SecretStr("")
    market_feeds_json: str = "{}"
    trading_holidays: str = ""
    trading_calendar_year: int = 0
    bhavcopy_sources_json: str = "{}"
    bhavcopy_storage_path: str = "./work/bhavcopies"
    market_scheduler_enabled: bool = False
    exchange_direct_enabled: bool = False
    nse_subscription_categories_enabled: bool = True
    ipo_data_provider: Literal["exchange", "ipoalerts", "ipoweb", "feed"] = "ipoalerts"
    ipoalerts_api_key: SecretStr = SecretStr("")
    ipoweb_sources: list[Literal["nse", "bse", "ipowatch"]] = Field(
        default_factory=lambda: ["nse", "bse", "ipowatch"], min_length=1, max_length=3
    )
    ipoalerts_page_size: int = Field(default=3, ge=1, le=100)
    exchange_sources_json: str = "[]"
    bse_ipo_issues_json: str = "[]"
    market_scheduler_driver: Literal["celery", "vercel"] = "celery"

    @model_validator(mode="after")
    def production_configuration(self):
        if self.ipo_email_sending_enabled:
            from urllib.parse import urlsplit

            origin = urlsplit(self.public_origin)
            if (
                len(self.email_token_secret.get_secret_value()) < 32
                or len(self.config_encryption_key.get_secret_value() or self.cron_secret) < 32
                or not self.email_from
                or not self.ses_configuration_set
                or not self.ses_sns_topic_arn
                or origin.scheme not in ("http", "https")
                or not origin.netloc
                or origin.path not in ("", "/")
                or origin.query
                or origin.fragment
            ):
                raise ValueError(
                    "Email alerts require sender, SES configuration set/topic, stable token/encryption secrets and a public origin"
                )
        if self.environment == "production":
            if self.demo_mode or not self.public_origin.startswith("https://"):
                raise ValueError("Production requires HTTPS and demo_mode=false")
            if not self.database_url.startswith("postgresql+") or any(
                value in self.database_url for value in (":meraipo@", ":local-development-only@")
            ):
                raise ValueError("Production requires PostgreSQL with non-default credentials")
            if not self.redis_url:
                raise ValueError("Production requires shared Redis")
        return self


@lru_cache
def base_settings() -> Settings:
    return Settings()


_runtime_settings: ContextVar[Settings | None] = ContextVar("runtime_settings", default=None)


def settings() -> Settings:
    return _runtime_settings.get() or base_settings()


@contextmanager
def use_settings(value: Settings):
    token = _runtime_settings.set(value)
    try:
        yield value
    finally:
        _runtime_settings.reset(token)
