"""Validated settings loaded from environment variables and an optional .env file."""

from functools import lru_cache
from collections import Counter
import math
import secrets
from pathlib import Path

from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "RealityLens"
    app_env: Literal["development", "testing", "production"] = "production"
    debug: bool = False
    api_prefix: str = "/api/v1"
    cors_allowed_origins: list[str] = Field(default_factory=lambda: ["http://127.0.0.1:5173"])
    database_url: SecretStr = Field(
        description="Connection string for the dedicated RealityLens database.",
    )
    database_echo: bool = False
    otp_expiry_seconds: int = Field(default=600, gt=0)
    otp_resend_cooldown_seconds: int = Field(default=60, ge=0)
    otp_max_attempts: int = Field(default=5, gt=0)
    login_otp_max_resends: int = Field(default=3, ge=0, le=10)
    auth_secret_key: SecretStr
    access_token_expiry_minutes: int = Field(default=15, gt=0)
    refresh_token_expiry_days: int = Field(default=30, gt=0, le=90)
    auth_cookie_secure: bool = True
    email_backend: Literal["memory", "smtp"] = "smtp"
    smtp_host: str | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_sender: str | None = None
    smtp_use_starttls: bool = True
    youtube_api_key: SecretStr | None = None
    # VADER remains the default; Indic 36M is an explicit local-model opt-in.
    youtube_sentiment_engine: Literal["vader", "indic_36m"] = "vader"
    # Explicit opt-in for API-key-only retrieval of public YouTube data.
    # This does not authorize private data or derived analyses.
    youtube_public_data_enabled: bool = False
    ai_summary_provider: Literal["openrouter"] = "openrouter"
    ai_summary_model: str = "liquid/lfm-3-1.7b:free"
    ai_summary_base_url: str = "https://openrouter.ai/api/v1"
    ai_summary_api_key: SecretStr | None = None
    ai_summary_timeout_seconds: float = Field(default=8.0, gt=0, le=30)
    # Identity is used only to match externally verified approval evidence.
    # These values never grant approval by themselves.
    youtube_api_client_id: str | None = None
    youtube_api_project_id: str | None = None
    youtube_http_timeout_seconds: float = Field(default=15.0, gt=0, le=60)
    youtube_max_response_bytes: int = Field(default=2 * 1024 * 1024, ge=1024, le=8 * 1024 * 1024)
    youtube_search_daily_request_limit: int = Field(default=100, ge=0)
    youtube_other_daily_quota_units_limit: int = Field(default=10_000, ge=0)
    youtube_comment_max_pages_per_video: int = Field(default=5, ge=1, le=100)
    youtube_comment_max_pages_per_job: int = Field(default=50, ge=1, le=1000)
    news_rss_feed_catalog: str | None = None
    news_rss_http_timeout_seconds: float = Field(default=15.0, gt=0, le=60)
    news_rss_max_response_bytes: int = Field(default=2 * 1024 * 1024, ge=1024, le=8 * 1024 * 1024)
    wikipedia_http_timeout_seconds: float = Field(default=15.0, gt=0, le=60)
    wikipedia_max_response_bytes: int = Field(default=2 * 1024 * 1024, ge=1024, le=8 * 1024 * 1024)
    wikipedia_max_context_pages: int = Field(default=3, ge=1, le=5)
    wikipedia_max_context_chars_per_page: int = Field(default=8000, ge=500, le=20000)
    collection_max_source_retries: int = Field(default=2, ge=0, le=2)
    collection_retry_backoff_seconds: float = Field(default=0.25, ge=0, le=5)
    youtube_max_relevant_videos_limit: int = Field(default=20, ge=1, le=20)
    youtube_comments_per_video_limit: int = Field(default=500, ge=1, le=500)
    youtube_max_target_comments_limit: int = Field(default=2000, ge=1, le=2000)
    analysis_job_max_attempts: int = Field(default=2, ge=1, le=5)
    analysis_job_stale_after_seconds: int = Field(default=300, gt=0)
    analysis_job_heartbeat_interval_seconds: float = Field(default=30.0, gt=0)
    analysis_job_heartbeat_shutdown_timeout_seconds: float = Field(default=2.0, gt=0, le=30)
    worker_poll_interval_seconds: float = Field(default=2.0, gt=0, le=60)
    query_understanding_max_subjects: int = Field(default=5, ge=2, le=20)

    @field_validator("auth_secret_key")
    @classmethod
    def validate_auth_secret(cls, value: SecretStr) -> SecretStr:
        secret = value.get_secret_value()
        normalized = secret.strip().casefold()
        placeholders = {
            "replace-with-a-random-secret-of-at-least-32-characters",
            "replace-me",
            "change-me",
            "changeme",
            "your-secret",
            "your-secret-key",
            "test-only-secret-key-with-more-than-32-chars",
        }
        if normalized in placeholders or any(
            marker in normalized for marker in ("replace-with", "your-secret", "example-secret")
        ):
            raise ValueError("Authentication secret must not be an example or placeholder value.")
        if len(secret) < 32:
            raise ValueError("Authentication secret must contain at least 32 characters.")
        counts = Counter(secret)
        entropy_per_character = -sum(
            (count / len(secret)) * math.log2(count / len(secret))
            for count in counts.values()
        )
        if len(counts) < 16 or entropy_per_character < 3.5:
            raise ValueError("Authentication secret must have high character diversity.")
        return value

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr) -> SecretStr:
        database_url = value.get_secret_value().strip()
        if not database_url:
            raise ValueError("Database URL must be configured in the local environment.")
        return SecretStr(database_url)

    @field_validator("youtube_api_key")
    @classmethod
    def validate_youtube_api_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value().strip()
        normalized = raw.casefold()
        placeholders = {"", "your-youtube-api-key", "your_google_api_key", "replace-me", "changeme", "example"}
        if normalized in placeholders or any(marker in normalized for marker in ("replace-with", "your-api-key", "placeholder")):
            raise ValueError("YouTube API key must not be blank or an example value.")
        return SecretStr(raw)

    @field_validator("ai_summary_api_key")
    @classmethod
    def validate_ai_summary_api_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value().strip()
        if not raw or raw.casefold() in {"replace-me", "changeme", "example", "your-openrouter-api-key"}:
            raise ValueError("AI summary API key must not be blank or a placeholder.")
        return SecretStr(raw)

    @field_validator("ai_summary_model")
    @classmethod
    def validate_ai_summary_model(cls, value: str) -> str:
        value = value.strip()
        if not value or len(value) > 200:
            raise ValueError("AI summary model must be a nonempty model identifier.")
        return value

    @field_validator("ai_summary_base_url")
    @classmethod
    def validate_ai_summary_base_url(cls, value: str) -> str:
        from urllib.parse import urlsplit

        value = value.strip().rstrip("/")
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("AI summary base URL must be an HTTPS origin/path without credentials or query data.")
        return value

    @model_validator(mode="after")
    def validate_email_environment(self) -> "Settings":
        if self.app_env == "production" and self.email_backend == "memory":
            raise ValueError("The in-memory email adapter cannot be used in production.")
        if self.analysis_job_heartbeat_interval_seconds >= self.analysis_job_stale_after_seconds:
            raise ValueError("Job heartbeat interval must be shorter than the stale timeout.")
        if "*" in self.cors_allowed_origins:
            raise ValueError("Credentialed authentication requires explicit CORS origins.")
        return self

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[3] / ".env",
        env_file_encoding="utf-8",
        env_prefix="REALITYLENS_",
        case_sensitive=False,
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    """Return one cached settings instance for the process."""
    return Settings()


def generate_auth_secret() -> SecretStr:
    """Generate a high-entropy URL-safe secret without logging or printing it."""
    return SecretStr(secrets.token_urlsafe(48))
