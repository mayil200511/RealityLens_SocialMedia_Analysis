"""Authenticated analysis job creation, history, and result endpoints."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.api.dependencies import get_analysis_job_service
from app.auth.dependencies import get_current_user
from app.core.errors import ApiError
from app.db.models.user import User
from app.db.session import get_db
from app.repositories.analysis_jobs import AnalysisJobRepository
from app.schemas.analyses import (
    AnalysisJobList,
    AnalysisJobResponse,
    AnalysisResultResponse,
)
from app.schemas.common import ApiResponse
from app.services.analysis_jobs import AnalysisJobService

router = APIRouter(prefix="/analyses", tags=["analyses"])


@router.post("", status_code=status.HTTP_409_CONFLICT)
def create_analysis(
    user: Annotated[User, Depends(get_current_user)],
) -> None:
    del user
    raise ApiError(
        409,
        "analysis_draft_required",
        "Create and review an analysis draft, then use its Start Analysis endpoint.",
    )


@router.get("", response_model=ApiResponse[AnalysisJobList])
def list_analyses(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[AnalysisJobList]:
    jobs = AnalysisJobRepository(db).list_for_user(user.id, limit, offset)
    return ApiResponse(
        data=AnalysisJobList(
            items=[AnalysisJobResponse.model_validate(job, from_attributes=True) for job in jobs],
            limit=limit,
            offset=offset,
        )
    )


@router.get("/{job_id}", response_model=ApiResponse[AnalysisJobResponse])
def get_analysis(
    job_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    service: Annotated[AnalysisJobService, Depends(get_analysis_job_service)],
) -> ApiResponse[AnalysisJobResponse]:
    job = service.get(user.id, job_id)
    return ApiResponse(data=AnalysisJobResponse.model_validate(job, from_attributes=True))


@router.get("/{job_id}/result", response_model=ApiResponse[AnalysisResultResponse])
def get_analysis_result(
    job_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    service: Annotated[AnalysisJobService, Depends(get_analysis_job_service)],
) -> ApiResponse[AnalysisResultResponse]:
    result = service.get_result(user.id, job_id)
    return ApiResponse(
        data=AnalysisResultResponse(
            id=result.id,
            job_id=result.job_id,
            result_data=result.result_json,
            created_at=result.created_at,
        )
    )
