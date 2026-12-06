"""One-time verification code generation and keyed hashing."""

import hashlib
import hmac
import secrets
from uuid import UUID

from app.core.config import Settings
from app.core.errors import ApiError


class OtpService:
    """Generate six-digit codes and store only a secret-keyed digest."""

    def __init__(self, settings: Settings) -> None:
        self._secret = (
            settings.auth_secret_key.get_secret_value()
            if settings.auth_secret_key is not None
            else None
        )

    def generate(self) -> str:
        return f"{secrets.randbelow(1_000_000):06d}"

    def digest(self, user_id: UUID, code: str, purpose: str = "email-verification") -> str:
        if self._secret is None:
            raise ApiError(503, "auth_not_configured", "Authentication is not configured.")
        message = f"{purpose}:{user_id}:{code}".encode("utf-8")
        return hmac.new(self._secret.encode("utf-8"), message, hashlib.sha256).hexdigest()

    def matches(
        self, user_id: UUID, code: str, expected_digest: str,
        purpose: str = "email-verification",
    ) -> bool:
        return hmac.compare_digest(self.digest(user_id, code, purpose), expected_digest)
