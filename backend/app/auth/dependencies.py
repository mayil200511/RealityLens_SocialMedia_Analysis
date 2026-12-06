"""FastAPI dependencies shared by authentication and protected routes."""

from typing import Annotated
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.email import EmailDelivery, create_email_delivery
from app.auth.tokens import TokenService
from app.core.config import Settings, get_settings
from app.core.errors import ApiError
from app.db.models.user import User
from app.db.models.auth_session import AuthSession
from app.db.session import get_db
from app.services.auth import AuthService

bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class AuthenticatedSession:
    user: User
    session: AuthSession


def get_email_delivery(settings: Annotated[Settings, Depends(get_settings)]) -> EmailDelivery:
    return create_email_delivery(settings)


def get_auth_service(
    db: Annotated[Session, Depends(get_db)],
    email_delivery: Annotated[EmailDelivery, Depends(get_email_delivery)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AuthService:
    return AuthService(db, email_delivery, settings)


def get_current_auth_session(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AuthenticatedSession:
    if credentials is None:
        raise ApiError(401, "not_authenticated", "Authentication is required.")
    user_id, session_id = TokenService(settings).decode_access_token_identity(credentials.credentials)
    if session_id is None:
        raise ApiError(401, "not_authenticated", "Authentication is required.")
    auth_session = db.scalar(
        select(AuthSession).where(
            AuthSession.user_id == user_id,
            AuthSession.session_id == session_id,
        )
    )
    now = datetime.now(timezone.utc)
    expires_at = auth_session.refresh_expires_at if auth_session is not None else None
    if (
        auth_session is None
        or auth_session.revoked_at is not None
        or expires_at is None
        or (expires_at.replace(tzinfo=timezone.utc) if expires_at.tzinfo is None else expires_at) <= now
    ):
        raise ApiError(401, "not_authenticated", "Authentication is required.")
    user = db.scalar(select(User).where(User.id == user_id))
    if user is None or not user.is_verified:
        raise ApiError(401, "not_authenticated", "Authentication is required.")
    return AuthenticatedSession(user=user, session=auth_session)


def get_current_user(
    authenticated: Annotated[AuthenticatedSession, Depends(get_current_auth_session)],
) -> User:
    return authenticated.user
