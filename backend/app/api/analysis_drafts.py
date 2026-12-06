"""Authenticated analysis draft creation and configuration review endpoints."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, status

from app.api.dependencies import get_analysis_draft_service
from app.auth.dependencies import get_current_user
from app.db.models.user import User
from app.schemas.analyses import (
    AnalysisDraftCreateRequest,
    AnalysisDraftResponse,
    AnalysisDraftStartRequest,
    AnalysisDraftStartResponse,
    AnalysisDraftUpdateRequest,
)
from app.schemas.common import ApiResponse
from app.services.analysis_drafts import AnalysisDraftService

router = APIRouter(prefix="/analysis-drafts", tags=["analysis-drafts"])


@router.post("", response_model=ApiResponse[AnalysisDraftResponse], status_code=status.HTTP_201_CREATED)
def create_analysis_draft(
    body: AnalysisDraftCreateRequest,
    user: Annotated[User, Depends(get_current_user)],
    service: Annotated[AnalysisDraftService, Depends(get_analysis_draft_service)],
) -> ApiResponse[AnalysisDraftResponse]:
    return ApiResponse(data=service.create(user.id, body.configuration))


@router.get("/{draft_id}", response_model=ApiResponse[AnalysisDraftResponse])
def get_analysis_draft(
    draft_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    service: Annotated[AnalysisDraftService, Depends(get_analysis_draft_service)],
) -> ApiResponse[AnalysisDraftResponse]:
    return ApiResponse(data=service.get(user.id, draft_id))


@router.put("/{draft_id}", response_model=ApiResponse[AnalysisDraftResponse])
def update_analysis_draft(
    draft_id: UUID,
    body: AnalysisDraftUpdateRequest,
    user: Annotated[User, Depends(get_current_user)],
    service: Annotated[AnalysisDraftService, Depends(get_analysis_draft_service)],
) -> ApiResponse[AnalysisDraftResponse]:
    return ApiResponse(data=service.update(user.id, draft_id, body))


@router.post(
    "/{draft_id}/start",
    response_model=ApiResponse[AnalysisDraftStartResponse],
    status_code=status.HTTP_202_ACCEPTED,
)
def start_analysis_draft(
    draft_id: UUID,
    body: AnalysisDraftStartRequest,
    user: Annotated[User, Depends(get_current_user)],
    service: Annotated[AnalysisDraftService, Depends(get_analysis_draft_service)],
) -> ApiResponse[AnalysisDraftStartResponse]:
    return ApiResponse(
        data=service.start(user.id, draft_id, body.expected_revision)
    )
