"""Focused JWT claim/signature checks using local-only token encoding."""

from datetime import datetime, timedelta, timezone
import secrets
from uuid import uuid4

import jwt
import pytest
from pydantic import SecretStr

from app.auth.tokens import TokenService
from app.core.config import Settings
from app.core.errors import ApiError


SECRET = secrets.token_urlsafe(48)


@pytest.fixture
def tokens() -> TokenService:
    return TokenService(
        Settings(
            _env_file=None,
            auth_secret_key=SecretStr(SECRET),
        )
    )


def claims(**overrides: object) -> dict[str, object]:
    now = datetime.now(timezone.utc)
    values: dict[str, object] = {
        "sub": str(uuid4()),
        "type": "access",
        "iat": now,
        "exp": now + timedelta(minutes=15),
    }
    values.update(overrides)
    return values


def signed(payload: dict[str, object], secret: str = SECRET, algorithm: str = "HS256") -> str:
    return jwt.encode(payload, secret, algorithm=algorithm)


def test_valid_access_token_is_accepted_and_keeps_15_minute_expiry(tokens: TokenService) -> None:
    user_id = uuid4()
    encoded = tokens.create_access_token(user_id)
    payload = jwt.decode(encoded, SECRET, algorithms=["HS256"])
    assert tokens.decode_access_token(encoded) == user_id
    assert payload["exp"] - payload["iat"] == 900


def test_token_without_exp_is_rejected(tokens: TokenService) -> None:
    payload = claims()
    payload.pop("exp")
    with pytest.raises(ApiError, match="invalid or expired"):
        tokens.decode_access_token(signed(payload))


def test_expired_token_is_rejected(tokens: TokenService) -> None:
    now = datetime.now(timezone.utc)
    with pytest.raises(ApiError, match="invalid or expired"):
        tokens.decode_access_token(
            signed(claims(iat=now - timedelta(minutes=20), exp=now - timedelta(seconds=1)))
        )


def test_invalid_signature_is_rejected(tokens: TokenService) -> None:
    with pytest.raises(ApiError, match="invalid or expired"):
        tokens.decode_access_token(signed(claims(), secret="different-secret-that-is-also-long-enough"))


def test_only_hs256_algorithm_is_accepted(tokens: TokenService) -> None:
    with pytest.raises(ApiError, match="invalid or expired"):
        tokens.decode_access_token(signed(claims(), algorithm="HS512"))


def test_wrong_token_type_is_rejected(tokens: TokenService) -> None:
    with pytest.raises(ApiError, match="invalid or expired"):
        tokens.decode_access_token(signed(claims(type="refresh")))


def test_missing_subject_is_rejected(tokens: TokenService) -> None:
    payload = claims()
    payload.pop("sub")
    with pytest.raises(ApiError, match="invalid or expired"):
        tokens.decode_access_token(signed(payload))


@pytest.mark.parametrize(
    "overrides",
    [
        {"sub": 42},
        {"sub": "not-a-uuid"},
        {"exp": "not-a-number"},
        {"exp": True},
        {"iat": "not-a-number"},
    ],
)
def test_malformed_claims_are_rejected(tokens: TokenService, overrides: dict[str, object]) -> None:
    with pytest.raises(ApiError, match="invalid or expired"):
        tokens.decode_access_token(signed(claims(**overrides)))
