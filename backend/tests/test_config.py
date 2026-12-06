"""Configuration validation tests that do not use a database."""

from pydantic import SecretStr
import pytest
from pydantic import ValidationError
from pathlib import Path

from app.core.config import Settings, generate_auth_secret, get_settings


def test_settings_accept_explicit_values() -> None:
    settings = Settings(
        app_name="Test RealityLens",
        api_prefix="/test/v1",
        database_url="sqlite+pysqlite:///:memory:",
        auth_secret_key=generate_auth_secret(),
    )
    assert settings.app_name == "Test RealityLens"
    assert settings.database_url == SecretStr("sqlite+pysqlite:///:memory:")
    assert settings.otp_expiry_seconds == 600
    assert settings.otp_resend_cooldown_seconds == 60
    assert settings.otp_max_attempts == 5
    assert settings.access_token_expiry_minutes == 15
    assert settings.refresh_token_expiry_days == 30
    assert settings.auth_cookie_secure is True
    assert settings.login_otp_max_resends == 3


def test_credentialed_auth_rejects_wildcard_cors_origins() -> None:
    with pytest.raises(ValidationError, match="explicit CORS origins"):
        Settings(
            _env_file=None,
            auth_secret_key=generate_auth_secret(),
            cors_allowed_origins=["*"],
        )


def test_settings_reject_invalid_boolean() -> None:
    with pytest.raises(ValueError):
        Settings(debug="sometimes")


def test_auth_secret_is_required() -> None:
    with pytest.raises(ValidationError, match="auth_secret_key"):
        Settings(_env_file=None, auth_secret_key=None)


def test_database_url_is_required_and_nonblank(monkeypatch) -> None:
    monkeypatch.delenv("REALITYLENS_DATABASE_URL", raising=False)
    with pytest.raises(ValidationError, match="database_url"):
        Settings(_env_file=None, auth_secret_key=generate_auth_secret())
    with pytest.raises(ValidationError, match="Database URL must be configured"):
        Settings(_env_file=None, auth_secret_key=generate_auth_secret(), database_url=" ")


def test_default_env_file_is_anchored_to_project_root() -> None:
    expected = Path(__file__).resolve().parents[2] / ".env"
    assert Settings.model_config["env_file"] == expected


@pytest.mark.parametrize(
    "secret",
    [
        "replace-with-a-random-secret-of-at-least-32-characters",
        "your-secret-key-for-development-please",
        "a-short-secret",
        "a" * 48,
        "weak-password-weak-password-weak-password-",
    ],
)
def test_auth_secret_rejects_placeholders_and_weak_values(secret: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, auth_secret_key=SecretStr(secret))


def test_generated_auth_secret_is_random_long_and_redacted() -> None:
    first = generate_auth_secret()
    second = generate_auth_secret()
    assert len(first.get_secret_value()) >= 32
    assert first != second
    assert first.get_secret_value() not in repr(first)


def test_settings_reject_invalid_memory_email_environment() -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            auth_secret_key=generate_auth_secret(),
            app_env="production",
            email_backend="memory",
        )


def test_job_heartbeat_interval_must_be_shorter_than_stale_timeout() -> None:
    with pytest.raises(ValidationError, match="heartbeat interval"):
        Settings(
            _env_file=None,
            auth_secret_key=generate_auth_secret(),
            analysis_job_stale_after_seconds=10,
            analysis_job_heartbeat_interval_seconds=10,
        )


def test_query_understanding_subject_limit_is_configurable() -> None:
    settings = Settings(
        _env_file=None,
        auth_secret_key=generate_auth_secret(),
        query_understanding_max_subjects=3,
    )
    assert settings.query_understanding_max_subjects == 3


def test_get_settings_is_cached() -> None:
    get_settings.cache_clear()


def test_youtube_api_key_is_optional_secret_and_redacted() -> None:
    settings = Settings(_env_file=None, auth_secret_key=generate_auth_secret(), youtube_api_key="test-youtube-key-123")
    assert settings.youtube_api_key == SecretStr("test-youtube-key-123")
    assert "test-youtube-key-123" not in repr(settings)


@pytest.mark.parametrize("key", ["", "your-youtube-api-key", "replace-with-key", "placeholder"])
def test_youtube_api_key_rejects_blank_and_placeholder_values(key: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, auth_secret_key=generate_auth_secret(), youtube_api_key=key)


def test_youtube_http_bounds_are_validated() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, auth_secret_key=generate_auth_secret(), youtube_http_timeout_seconds=61)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, auth_secret_key=generate_auth_secret(), youtube_max_response_bytes=100)
    assert get_settings() is get_settings()
    get_settings.cache_clear()


def test_youtube_sentiment_engine_is_explicit_and_defaults_to_vader():
    assert Settings(_env_file=None, auth_secret_key=generate_auth_secret()).youtube_sentiment_engine == "vader"
    assert Settings(
        _env_file=None, auth_secret_key=generate_auth_secret(), youtube_sentiment_engine="indic_36m",
    ).youtube_sentiment_engine == "indic_36m"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, auth_secret_key=generate_auth_secret(), youtube_sentiment_engine="auto")


def test_summary_settings_are_optional_and_keep_the_provider_key_secret():
    settings = Settings(
        _env_file=None,
        auth_secret_key=generate_auth_secret(),
        ai_summary_api_key="mock-openrouter-key",
    )
    assert settings.ai_summary_provider == "openrouter"
    assert settings.ai_summary_model == "liquid/lfm-3-1.7b:free"
    assert settings.ai_summary_api_key == SecretStr("mock-openrouter-key")
    assert "mock-openrouter-key" not in repr(settings)


@pytest.mark.parametrize("url", [
    "http://openrouter.test/v1", "https://user:pass@openrouter.test/v1",
    "https://openrouter.test/v1?key=secret", "not-a-url",
])
def test_summary_base_url_rejects_insecure_or_credential_bearing_values(url):
    with pytest.raises(ValidationError, match="AI summary base URL"):
        Settings(_env_file=None, auth_secret_key=generate_auth_secret(), ai_summary_base_url=url)
