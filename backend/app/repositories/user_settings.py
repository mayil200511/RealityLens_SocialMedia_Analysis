"""Persistence operations for per-user analysis preferences."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.user_settings import UserSettings
from app.schemas.user_settings import UserSettingsData


class UserSettingsRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def get_or_create(self, user_id: UUID) -> UserSettings:
        settings = self.db.scalar(
            select(UserSettings).where(UserSettings.user_id == user_id)
        )
        if settings is None:
            settings = UserSettings(user_id=user_id, preferences={})
            self.db.add(settings)
            self.db.commit()
            self.db.refresh(settings)
        return settings

    def update(self, user_id: UUID, preferences: UserSettingsData) -> UserSettings:
        settings = self.get_or_create(user_id)
        settings.preferences = preferences.model_dump(mode="json")
        self.db.commit()
        self.db.refresh(settings)
        return settings
