"""Email adapter policy and SMTP behavior with no real network access."""

import smtplib
import ssl
from unittest.mock import MagicMock, call

import pytest
from pydantic import SecretStr
from fastapi import status

from app.auth.email import InMemoryEmailDelivery, SmtpEmailDelivery, create_email_delivery
from app.core.config import Settings, generate_auth_secret
from app.core.errors import ApiError


def settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "auth_secret_key": generate_auth_secret(),
        "app_env": "testing",
        "email_backend": "smtp",
        "smtp_host": "smtp.invalid",
        "smtp_port": 587,
        "smtp_username": "test-user",
        "smtp_password": SecretStr("smtp-password-for-tests"),
        "smtp_sender": "noreply@example.test",
        "smtp_use_starttls": True,
    }
    values.update(overrides)
    return Settings(**values)


def mock_smtp(monkeypatch: pytest.MonkeyPatch, client: MagicMock) -> MagicMock:
    connection = MagicMock()
    connection.__enter__.return_value = client
    connection.__exit__.return_value = False
    smtp_factory = MagicMock(return_value=connection)
    monkeypatch.setattr("app.auth.email.smtplib.SMTP", smtp_factory)
    return smtp_factory


def test_memory_adapter_is_available_in_development_and_testing() -> None:
    assert isinstance(
        create_email_delivery(settings(app_env="development", email_backend="memory")),
        InMemoryEmailDelivery,
    )
    assert isinstance(
        create_email_delivery(settings(app_env="testing", email_backend="memory")),
        InMemoryEmailDelivery,
    )


def test_production_rejects_memory_adapter() -> None:
    production_settings = settings(app_env="production")
    invalid_settings = production_settings.model_copy(update={"email_backend": "memory"})
    with pytest.raises(ApiError) as error:
        create_email_delivery(invalid_settings)
    assert error.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


def test_smtp_rejects_disabled_starttls() -> None:
    with pytest.raises(ApiError, match="STARTTLS must be enabled"):
        SmtpEmailDelivery(settings(smtp_use_starttls=False))


def test_smtp_sends_only_after_starttls_and_authenticates(monkeypatch: pytest.MonkeyPatch) -> None:
    client = MagicMock()
    smtp_factory = mock_smtp(monkeypatch, client)
    adapter = SmtpEmailDelivery(settings())

    adapter.send_verification_code("ada@example.test", "123456", 600)

    smtp_factory.assert_called_once_with("smtp.invalid", 587, timeout=10)
    assert client.method_calls[0][0] == "starttls"
    tls_context = client.starttls.call_args.kwargs["context"]
    assert tls_context.check_hostname is True
    assert tls_context.verify_mode == ssl.CERT_REQUIRED
    assert client.method_calls[1] == call.login("test-user", "smtp-password-for-tests")
    assert client.method_calls[2][0] == "send_message"
    assert "123456" in client.send_message.call_args.args[0].get_content()


def test_smtp_authentication_failure_propagates_without_logging(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = MagicMock()
    client.login.side_effect = smtplib.SMTPAuthenticationError(
        535, b"credentials rejected: smtp-password-for-tests"
    )
    mock_smtp(monkeypatch, client)
    adapter = SmtpEmailDelivery(settings())

    with pytest.raises(smtplib.SMTPAuthenticationError):
        adapter.send_verification_code("ada@example.test", "123456", 600)

    assert "smtp-password-for-tests" not in caplog.text
    assert "123456" not in caplog.text


def test_smtp_delivery_failure_propagates_without_logging(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = MagicMock()
    client.send_message.side_effect = smtplib.SMTPDataError(
        554, b"temporary delivery error: smtp-password-for-tests"
    )
    mock_smtp(monkeypatch, client)
    adapter = SmtpEmailDelivery(settings())

    with pytest.raises(smtplib.SMTPDataError):
        adapter.send_verification_code("ada@example.test", "654321", 600)

    assert "smtp-password-for-tests" not in caplog.text
    assert "654321" not in caplog.text
