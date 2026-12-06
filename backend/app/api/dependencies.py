"""Dependencies for analysis job and user preference services."""

from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.services.analysis_jobs import AnalysisJobService
from app.services.analysis_drafts import AnalysisDraftService
from app.services.user_settings import UserSettingsService
from app.query_understanding.service import QueryUnderstandingService


def get_analysis_job_service(
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AnalysisJobService:
    return AnalysisJobService(db, settings)


def get_analysis_draft_service(
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AnalysisDraftService:
    return AnalysisDraftService(db, settings)


def get_user_settings_service(
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> UserSettingsService:
    return UserSettingsService(db, settings)


def get_query_understanding_service(
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> QueryUnderstandingService:
    return QueryUnderstandingService(db, settings)
