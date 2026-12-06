"""Business rules for user preferences and application sampling limits."""

from uuid import UUID

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import ApiError
from app.db.models.user_settings import UserSettings
from app.repositories.user_settings import UserSettingsRepository
from app.schemas.user_settings import UserSettingsData, unavailable_enabled_analysis_preferences


class UserSettingsService:
    def __init__(self, db: Session, settings: Settings) -> None:
        self.repository = UserSettingsRepository(db)
        self.limits = settings

    def get(self, user_id: UUID) -> tuple[UserSettings, UserSettingsData]:
        row = self.repository.get_or_create(user_id)
        preferences = UserSettingsData.model_validate(row.preferences or {})
        self.validate_limits(preferences)
        return row, preferences

    def update(
        self, user_id: UUID, preferences: UserSettingsData
    ) -> tuple[UserSettings, UserSettingsData]:
        self.validate_limits(preferences)
        row = self.repository.update(user_id, preferences)
        return row, preferences

    def validate_limits(self, preferences: UserSettingsData) -> None:
        unavailable = unavailable_enabled_analysis_preferences(preferences)
        if unavailable:
            raise ApiError(
                422,
                "analysis_unavailable",
                "Enabled analysis preferences are not supported: " + ", ".join(unavailable) + ".",
            )
        sampling = preferences.youtube_sampling
        hard_limits = (5, 100, 500)
        requested = (
            sampling.max_relevant_videos,
            sampling.comments_per_video,
            sampling.max_target_comments,
        )
        if any(value > maximum for value, maximum in zip(requested, hard_limits)):
            raise ApiError(
                422,
                "sampling_limit_exceeded",
                "Requested sampling preferences exceed YouTube per-subject and job-wide limits.",
            )
        configured_limits = (
            (sampling.max_relevant_videos, self.limits.youtube_max_relevant_videos_limit),
            (sampling.comments_per_video, self.limits.youtube_comments_per_video_limit),
            (sampling.max_target_comments, self.limits.youtube_max_target_comments_limit),
        )
        if any(value > maximum for value, maximum in configured_limits):
            raise ApiError(
                422,
                "sampling_limit_exceeded",
                "Requested sampling preferences exceed application safety limits.",
            )
