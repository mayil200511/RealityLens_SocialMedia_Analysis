"""Helpers for protected-route tests that need a real server-side session row."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.auth.tokens import TokenService
from app.db.models.auth_session import AuthSession


def attach_auth_session(db, settings, user_id):
    session_id = uuid4()
    db.add(AuthSession(
        user_id=user_id,
        session_id=session_id,
        refresh_token_hash="a" * 64,
        csrf_token_hash="b" * 64,
        refresh_expires_at=datetime.now(timezone.utc) + timedelta(days=30),
        generation=1,
    ))
    return TokenService(settings).create_access_token(user_id, session_id)
