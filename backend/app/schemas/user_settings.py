"""User-specific analysis preferences and validation schemas."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


SUPPORTED_OPTIONAL_ANALYSIS_PREFERENCES = {
    "topic_identification": "topic_analysis",
    "aspect_based_sentiment": "aspect_based_sentiment",
    "trend_analysis": "trend_analysis",
}


class YoutubeSamplingPreferences(BaseModel):
    """Video limit applies independently to each confirmed subject."""

    model_config = ConfigDict(extra="forbid")

    max_relevant_videos: int = Field(default=5, ge=1)
    comments_per_video: int = Field(default=100, ge=1)
    max_target_comments: int = Field(default=500, ge=1)


class OptionalTechniquePreferences(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keyword_extraction: bool = False
    topic_identification: bool = False
    aspect_based_sentiment: bool = False
    emotion_analysis: bool = False
    trend_analysis: bool = False
    text_similarity: bool = False

    def enabled_techniques(self) -> list[str]:
        return [name for name, enabled in self.model_dump().items() if enabled]


class AnalysisPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sentiment_enabled: bool = True
    engagement_enabled: bool = True
    optional_techniques: OptionalTechniquePreferences = Field(
        default_factory=OptionalTechniquePreferences
    )


class UserSettingsData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    youtube_sampling: YoutubeSamplingPreferences = Field(
        default_factory=YoutubeSamplingPreferences
    )
    analysis: AnalysisPreferences = Field(default_factory=AnalysisPreferences)

    @model_validator(mode="after")
    def check_target_against_sampling(self) -> "UserSettingsData":
        sampling = self.youtube_sampling
        if sampling.max_target_comments > (
            sampling.max_relevant_videos * sampling.comments_per_video
        ):
            raise ValueError(
                "Maximum target comments cannot exceed videos multiplied by comments per video."
            )
        return self


def unavailable_enabled_analysis_preferences(preferences: UserSettingsData) -> list[str]:
    return [
        name for name, enabled in preferences.analysis.optional_techniques.model_dump().items()
        if enabled and name not in SUPPORTED_OPTIONAL_ANALYSIS_PREFERENCES
    ]


class UserSettingsResponse(BaseModel):
    user_id: UUID
    preferences: UserSettingsData
    created_at: datetime
    updated_at: datetime
