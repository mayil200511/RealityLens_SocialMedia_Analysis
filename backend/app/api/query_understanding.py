"""Authenticated query interpretation and user correction endpoints."""

from typing import Annotated
from fastapi import APIRouter, Depends

from app.api.dependencies import get_query_understanding_service
from app.auth.dependencies import get_current_user
from app.db.models.user import User
from app.schemas.common import ApiResponse
from app.schemas.query_understanding import (
    QueryConfirmationRequest,
    QueryConfirmationResponse,
    QueryInterpretation,
    QueryUnderstandingRequest,
)
from app.query_understanding.service import QueryUnderstandingService

router = APIRouter(prefix="/query-understanding", tags=["query-understanding"])


@router.post("", response_model=ApiResponse[QueryInterpretation])
def understand_query(
    body: QueryUnderstandingRequest,
    user: Annotated[User, Depends(get_current_user)],
    service: Annotated[QueryUnderstandingService, Depends(get_query_understanding_service)],
) -> ApiResponse[QueryInterpretation]:
    return ApiResponse(data=service.understand(body, user.id))


@router.post("/confirm", response_model=ApiResponse[QueryConfirmationResponse])
def confirm_interpretation(
    body: QueryConfirmationRequest,
    user: Annotated[User, Depends(get_current_user)],
    service: Annotated[QueryUnderstandingService, Depends(get_query_understanding_service)],
) -> ApiResponse[QueryConfirmationResponse]:
    """Accept caller edits without creating an analysis job or starting collection."""
    return ApiResponse(data=service.confirm(body, user.id))
