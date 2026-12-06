"""User-facing analysis job operations; processing happens in the worker."""

from uuid import UUID

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import ApiError
from app.db.models.analysis_job import AnalysisJob
from app.db.models.analysis_result import AnalysisResult
from app.repositories.analysis_jobs import AnalysisJobRepository


class AnalysisJobService:
    def __init__(self, db: Session, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self.repository = AnalysisJobRepository(db)

    def get(self, user_id: UUID, job_id: UUID) -> AnalysisJob:
        job = self.repository.get_for_user(job_id, user_id)
        if job is None:
            raise ApiError(404, "analysis_not_found", "Analysis job was not found.")
        return job

    def list(self, user_id: UUID, limit: int, offset: int) -> list[AnalysisJob]:
        return self.repository.list_for_user(user_id, limit, offset)

    def get_result(self, user_id: UUID, job_id: UUID) -> AnalysisResult:
        job = self.get(user_id, job_id)
        result = self.repository.get_result_for_user(job_id, user_id)
        if result is None:
            code = "analysis_failed" if job.status == "failed" else "analysis_result_not_ready"
            message = (
                "Analysis job failed; no result is available."
                if job.status == "failed"
                else "Analysis result is not ready."
            )
            raise ApiError(409, code, message)
        return result
