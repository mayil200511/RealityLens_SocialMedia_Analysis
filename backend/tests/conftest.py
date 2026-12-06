"""Shared isolated database and in-memory email fixtures."""

from collections.abc import Generator
import os
import secrets

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# The app object reads settings during import. Give the test process its own
# ephemeral secret so collection never depends on a developer's .env file.
os.environ["REALITYLENS_AUTH_SECRET_KEY"] = secrets.token_urlsafe(48)
os.environ["REALITYLENS_APP_ENV"] = "testing"
os.environ["REALITYLENS_DATABASE_URL"] = "sqlite+pysqlite:///:memory:"

from app.auth.dependencies import get_email_delivery
from app.auth.email import InMemoryEmailDelivery
from app.core.config import Settings, get_settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app


@pytest.fixture
def auth_context() -> Generator[dict, None, None]:
    """Give every test a separate in-memory SQLite database and no-op email transport."""
    settings = Settings(
        _env_file=None,
        database_url="sqlite+pysqlite:///:memory:",
        auth_secret_key=SecretStr(secrets.token_urlsafe(48)),
        app_env="testing",
        email_backend="memory",
        auth_cookie_secure=False,
    )
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    email = InMemoryEmailDelivery()

    def override_db() -> Generator:
        with sessions() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_email_delivery] = lambda: email
    with TestClient(app) as client:
        yield {"client": client, "email": email, "sessions": sessions, "settings": settings}
    app.dependency_overrides.clear()
    Base.metadata.drop_all(engine)
    engine.dispose()
