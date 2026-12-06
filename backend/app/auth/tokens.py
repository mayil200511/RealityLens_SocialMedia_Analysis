"""Short-lived signed JWT access token creation and validation."""

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import jwt
from jwt.exceptions import InvalidTokenError

from app.core.config import Settings
from app.core.errors import ApiError


class TokenService:
    """Issue and validate HS256 access tokens using a configured secret."""

    algorithm = "HS256"

    def __init__(self, settings: Settings) -> None:
        self._secret = (
            settings.auth_secret_key.get_secret_value()
            if settings.auth_secret_key is not None
            else None
        )
        self.expiry = timedelta(minutes=settings.access_token_expiry_minutes)

    def _require_secret(self) -> str:
        if self._secret is None:
            raise ApiError(503, "auth_not_configured", "Authentication is not configured.")
        return self._secret

    def create_access_token(self, user_id: UUID, session_id: UUID | None = None) -> str:
        now = datetime.now(timezone.utc)
        return jwt.encode(
            {
                "sub": str(user_id),
                "sid": str(session_id or uuid4()),
                "jti": str(uuid4()),
                "iat": now,
                "exp": now + self.expiry,
                "type": "access",
            },
            self._require_secret(),
            algorithm=self.algorithm,
        )

    def decode_access_token(self, token: str) -> UUID:
        user_id, _session_id = self.decode_access_token_identity(token, require_session=False)
        return user_id

    def decode_access_token_identity(
        self, token: str, *, require_session: bool = True
    ) -> tuple[UUID, UUID | None]:
        try:
            payload = jwt.decode(
                token,
                self._require_secret(),
                algorithms=[self.algorithm],
                options={"require": ["exp", "iat", "sub", "type"]},
            )
            if payload.get("type") != "access":
                raise InvalidTokenError("Unexpected token type")
            if not isinstance(payload["sub"], str) or not payload["sub"]:
                raise InvalidTokenError("Invalid subject claim")
            session_id = None
            if require_session:
                if not isinstance(payload.get("sid"), str) or not payload["sid"]:
                    raise InvalidTokenError("Missing session claim")
                session_id = UUID(payload["sid"])
                if not isinstance(payload.get("jti"), str) or not payload["jti"]:
                    raise InvalidTokenError("Missing token identifier")
                UUID(payload["jti"])
            elif payload.get("sid") is not None:
                if not isinstance(payload["sid"], str):
                    raise InvalidTokenError("Invalid session claim")
                session_id = UUID(payload["sid"])
            for claim in ("exp", "iat"):
                value = payload[claim]
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise InvalidTokenError(f"Invalid {claim} claim")
            return UUID(payload["sub"]), session_id
        except ApiError:
            raise
        except (InvalidTokenError, KeyError, TypeError, ValueError) as exc:
            raise ApiError(401, "invalid_token", "Access token is invalid or expired.") from exc
