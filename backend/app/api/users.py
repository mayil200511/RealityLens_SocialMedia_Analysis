"""Protected user profile endpoints."""

from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.dependencies import get_user_settings_service
from app.auth.dependencies import get_current_user
from app.db.models.user import User
from app.schemas.auth import UserResponse
from app.schemas.common import ApiResponse
from app.schemas.user_settings import UserSettingsData, UserSettingsResponse
from app.services.user_settings import UserSettingsService

router = APIRouter(prefix="/users", tags=["users"])


@router.get("/me", response_model=ApiResponse[UserResponse])
def current_user(user: Annotated[User, Depends(get_current_user)]) -> ApiResponse[UserResponse]:
    return ApiResponse(data=UserResponse.model_validate(user, from_attributes=True))


@router.get("/me/settings", response_model=ApiResponse[UserSettingsResponse])
def current_user_settings(
    user: Annotated[User, Depends(get_current_user)],
    service: Annotated[UserSettingsService, Depends(get_user_settings_service)],
) -> ApiResponse[UserSettingsResponse]:
    row, preferences = service.get(user.id)
    return ApiResponse(
        data=UserSettingsResponse(
            user_id=row.user_id,
            preferences=preferences,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
    )


@router.put("/me/settings", response_model=ApiResponse[UserSettingsResponse])
def update_current_user_settings(
    body: UserSettingsData,
    user: Annotated[User, Depends(get_current_user)],
    service: Annotated[UserSettingsService, Depends(get_user_settings_service)],
) -> ApiResponse[UserSettingsResponse]:
    row, preferences = service.update(user.id, body)
    return ApiResponse(
        data=UserSettingsResponse(
            user_id=row.user_id,
            preferences=preferences,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
    )
