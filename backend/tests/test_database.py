"""Database wiring tests using isolated SQLite in-memory databases only."""

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.base import Base
from app.db.models import AnalysisJob, User
from app.db.session import create_db_engine, create_session_factory


def test_engine_uses_supplied_disposable_sqlite_url() -> None:
    settings = Settings(database_url="sqlite+pysqlite:///:memory:")
    engine = create_db_engine(settings)
    try:
        assert engine.dialect.name == "sqlite"
        assert engine.url.database == ":memory:"
    finally:
        engine.dispose()


def test_metadata_creates_and_session_opens_disposable_schema() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    SessionFactory = create_session_factory(engine)
    try:
        with SessionFactory() as session:
            assert isinstance(session, Session)
            assert {"users", "analysis_jobs", "analysis_results"}.issubset(
                set(Base.metadata.tables)
            )
            assert User.__tablename__ == "users"
            assert AnalysisJob.__tablename__ == "analysis_jobs"
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()
