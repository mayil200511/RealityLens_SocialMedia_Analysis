"""Import all models here so metadata and Alembic see the full schema."""

from app.db.models.analysis_job import AnalysisJob
from app.db.models.analysis_draft import AnalysisDraft
from app.db.models.analysis_result import AnalysisResult
from app.db.models.auth_session import AuthSession
from app.db.models.email_verification import EmailVerification
from app.db.models.login_challenge import LoginChallenge
from app.db.models.user import User
from app.db.models.user_settings import UserSettings
from app.db.models.youtube_quota_usage import YouTubeQuotaUsage

__all__ = [
    "AnalysisJob",
    "AnalysisDraft",
    "AnalysisResult",
    "AuthSession",
    "EmailVerification",
    "LoginChallenge",
    "User",
    "UserSettings",
    "YouTubeQuotaUsage",
]
