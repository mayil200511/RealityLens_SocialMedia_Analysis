"""SQLAlchemy engine and request-scoped session factory."""

from collections.abc import Generator

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings


def create_db_engine(settings: Settings | None = None) -> Engine:
    """Build an engine without opening a connection until it is first used."""
    active_settings = settings or get_settings()
    return create_engine(
        active_settings.database_url.get_secret_value(),
        echo=active_settings.database_echo,
        pool_pre_ping=True,
    )


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create sessions bound to the supplied engine (also useful in tests)."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


engine = create_db_engine()
SessionLocal = create_session_factory(engine)


def get_db() -> Generator[Session, None, None]:
    """Yield one session per request and always close it afterward."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
