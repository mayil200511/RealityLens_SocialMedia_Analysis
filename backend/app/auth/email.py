"""Email delivery interface, safe in-memory adapter, and optional SMTP adapter."""

from dataclasses import dataclass
from email.message import EmailMessage
import smtplib
import ssl
from typing import Protocol

from app.core.config import Settings
from app.core.errors import ApiError


class EmailDelivery(Protocol):
    def send_verification_code(self, email: str, code: str, expires_in_seconds: int) -> None:
        """Deliver an OTP without logging or persisting it in application storage."""


@dataclass(frozen=True)
class VerificationEmail:
    email: str
    code: str
    expires_in_seconds: int


class InMemoryEmailDelivery:
    """Safe test adapter; messages live only in memory and are never sent."""

    def __init__(self) -> None:
        self.messages: list[VerificationEmail] = []

    def send_verification_code(self, email: str, code: str, expires_in_seconds: int) -> None:
        self.messages.append(VerificationEmail(email, code, expires_in_seconds))


class SmtpEmailDelivery:
    """SMTP adapter configured only with values supplied by the application owner."""

    def __init__(self, settings: Settings) -> None:
        required = (settings.smtp_host, settings.smtp_sender)
        if not all(required):
            raise ApiError(
                503,
                "email_delivery_not_configured",
                "SMTP host and sender must be configured before email delivery is enabled.",
            )
        if not settings.smtp_use_starttls:
            raise ApiError(
                503,
                "email_delivery_not_configured",
                "SMTP STARTTLS must be enabled for verification email delivery.",
            )
        if bool(settings.smtp_username) != bool(settings.smtp_password):
            raise ApiError(
                503,
                "email_delivery_not_configured",
                "SMTP username and password must be configured together.",
            )
        self._host = settings.smtp_host
        self._port = settings.smtp_port
        self._username = settings.smtp_username
        self._password = (
            settings.smtp_password.get_secret_value()
            if settings.smtp_password is not None
            else None
        )
        self._sender = settings.smtp_sender
        self._use_starttls = settings.smtp_use_starttls

    def send_verification_code(self, email: str, code: str, expires_in_seconds: int) -> None:
        message = EmailMessage()
        message["Subject"] = "RealityLens email verification"
        message["From"] = self._sender
        message["To"] = email
        message.set_content(
            f"Your RealityLens verification code is {code}. "
            f"It expires in {expires_in_seconds // 60} minutes."
        )
        with smtplib.SMTP(self._host, self._port, timeout=10) as client:
            if self._use_starttls:
                client.starttls(context=ssl.create_default_context())
            if self._username and self._password:
                client.login(self._username, self._password)
            client.send_message(message)


def create_email_delivery(settings: Settings) -> EmailDelivery:
    """Select configured email delivery and prevent memory mode in production."""
    if settings.email_backend == "smtp":
        return SmtpEmailDelivery(settings)
    if settings.app_env not in {"development", "testing"}:
        raise ApiError(
            503,
            "email_delivery_not_configured",
            "The in-memory email adapter is available only in development or testing.",
        )
    return InMemoryEmailDelivery()
