"""Validated analysis job requests and API representations."""

from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.query_understanding import (
    ComparisonRelationship,
    QueryIntent,
    QuerySubject,
)
from app.schemas.user_settings import YoutubeSamplingPreferences


class AnalysisSource(StrEnum):
    YOUTUBE = "youtube"
    NEWS_RSS = "news_rss"
    WIKIPEDIA = "wikipedia"


class OptionalTechnique(StrEnum):
    KEYWORD_EXTRACTION = "keyword_extraction"
    TOPIC_IDENTIFICATION = "topic_identification"
    ASPECT_BASED_SENTIMENT = "aspect_based_sentiment"
    EMOTION_ANALYSIS = "emotion_analysis"
    TREND_ANALYSIS = "trend_analysis"
    MULTILINGUAL_SENTIMENT_ANALYSIS = "multilingual_sentiment_analysis"
    TEXT_SIMILARITY = "text_similarity"


class JobStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    AWAITING_EXECUTION = "awaiting_execution"


class ConfirmedInterpretationSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    original_query: str = Field(min_length=1, max_length=2000)
    intent: QueryIntent
    subjects: list[QuerySubject] = Field(min_length=1, max_length=20)
    comparison_relationships: list[ComparisonRelationship] = Field(
        default_factory=list, max_length=100
    )
    context: str | None = Field(default=None, max_length=500)
    aspects: list[str] = Field(default_factory=list, max_length=20)
    time_period: str | None = Field(default=None, max_length=100)
    interpretation_version: str = Field(min_length=1, max_length=32)

    @field_validator("original_query", "interpretation_version")
    @classmethod
    def trim_required_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Value cannot be blank.")
        return cleaned

    @model_validator(mode="after")
    def validate_subject_relationships(self) -> "ConfirmedInterpretationSnapshot":
        names = [subject.name.casefold() for subject in self.subjects]
        if len(names) != len(set(names)):
            raise ValueError("Confirmed subjects must be unique.")
        if self.intent == QueryIntent.UNKNOWN:
            raise ValueError("A confirmed interpretation must have a known intent.")
        if self.intent == QueryIntent.COMPARISON and len(names) < 2:
            raise ValueError("A comparison requires at least two subjects.")
        known = set(names)
        for relation in self.comparison_relationships:
            first = relation.first_subject.casefold()
            second = relation.second_subject.casefold()
            if first not in known or second not in known or first == second:
                raise ValueError("Comparison relationships must reference distinct confirmed subjects.")
        return self


class ConfirmedSourceConfiguration(BaseModel):
    """Sources fixed by the product; only Wikipedia background context is optional."""

    model_config = ConfigDict(extra="forbid")

    youtube_required: Literal[True] = True
    news_rss_required: Literal[True] = True
    wikipedia_background_context: bool = False


class ConfirmedOptionalAnalysis(StrEnum):
    TOPIC_ANALYSIS = "topic_analysis"
    ASPECT_BASED_SENTIMENT = "aspect_based_sentiment"
    TREND_ANALYSIS = "trend_analysis"
    MULTILINGUAL_SENTIMENT_ANALYSIS = "multilingual_sentiment_analysis"


class ConfirmedAnalysisSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sentiment_enabled: bool = True
    engagement_enabled: bool = True
    optional_analyses: list[ConfirmedOptionalAnalysis] = Field(
        default_factory=list, max_length=4
    )

    @field_validator("optional_analyses")
    @classmethod
    def unique_optional_analyses(
        cls, value: list[ConfirmedOptionalAnalysis]
    ) -> list[ConfirmedOptionalAnalysis]:
        if len(value) != len(set(value)):
            raise ValueError("Optional analyses must be unique.")
        return value


class ConfirmedAnalysisConfiguration(BaseModel):
    """Canonical versioned interpretation and execution configuration snapshot."""

    model_config = ConfigDict(extra="forbid")

    configuration_version: Literal[1] = 1
    interpretation: ConfirmedInterpretationSnapshot
    sources: ConfirmedSourceConfiguration = Field(
        default_factory=ConfirmedSourceConfiguration
    )
    youtube_sampling: YoutubeSamplingPreferences = Field(
        default_factory=YoutubeSamplingPreferences
    )
    analyses: ConfirmedAnalysisSelection = Field(
        default_factory=ConfirmedAnalysisSelection
    )

    @model_validator(mode="after")
    def validate_sampling_product(self) -> "ConfirmedAnalysisConfiguration":
        sampling = self.youtube_sampling
        max_subjects = min(len(self.interpretation.subjects), 5)
        if sampling.max_target_comments > (
            max_subjects * sampling.max_relevant_videos * sampling.comments_per_video
        ):
            raise ValueError(
                "Maximum target comments cannot exceed the per-subject sampling product."
            )
        return self

    def validate_application_limits(self, settings) -> "ConfirmedAnalysisConfiguration":
        sampling = self.youtube_sampling
        if len(self.interpretation.subjects) > 5 or sampling.max_relevant_videos > 5:
            raise ValueError("YouTube sampling is limited to five subjects and five videos per subject.")
        if (
            sampling.max_relevant_videos > settings.youtube_max_relevant_videos_limit
            or sampling.comments_per_video > settings.youtube_comments_per_video_limit
            or sampling.max_target_comments > settings.youtube_max_target_comments_limit
        ):
            raise ValueError("Sampling configuration exceeds application safety limits.")
        return self

    def validate_complete_execution_snapshot(self) -> "ConfirmedAnalysisConfiguration":
        required = {"interpretation", "sources", "youtube_sampling", "analyses"}
        if not required.issubset(self.model_fields_set):
            raise ValueError("Confirmed job configuration must include every execution section.")
        if not {"sentiment_enabled", "engagement_enabled", "optional_analyses"}.issubset(
            self.analyses.model_fields_set
        ):
            raise ValueError("Confirmed job configuration must include every analysis selection.")
        return self


class AnalysisDraftCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    configuration: ConfirmedAnalysisConfiguration


class AnalysisDraftUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    configuration: ConfirmedAnalysisConfiguration

    @model_validator(mode="after")
    def require_complete_replacement(self) -> "AnalysisDraftUpdateRequest":
        configuration = self.configuration
        required_sections = {"interpretation", "sources", "youtube_sampling", "analyses"}
        if not required_sections.issubset(configuration.model_fields_set):
            raise ValueError("Draft updates must include the complete configuration.")
        if "wikipedia_background_context" not in configuration.sources.model_fields_set:
            raise ValueError("Draft updates must include the Wikipedia context selection.")
        if not {
            "max_relevant_videos",
            "comments_per_video",
            "max_target_comments",
        }.issubset(configuration.youtube_sampling.model_fields_set):
            raise ValueError("Draft updates must include all YouTube sampling values.")
        if "optional_analyses" not in configuration.analyses.model_fields_set:
            raise ValueError("Draft updates must include the complete optional analysis selection.")
        if not {"sentiment_enabled", "engagement_enabled"}.issubset(
            configuration.analyses.model_fields_set
        ):
            raise ValueError("Draft updates must include each required analysis selection.")
        return self


class AnalysisDraftStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)


class AnalysisDraftStartResponse(BaseModel):
    job_id: UUID
    status: Literal[JobStatus.PENDING]


class AnalysisDraftResponse(BaseModel):
    id: UUID
    revision: int
    created_at: datetime
    expires_at: datetime
    configuration: ConfirmedAnalysisConfiguration


class AnalysisJobCreate(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    confirmed_query: str | None = Field(default=None, max_length=2000)
    selected_sources: list[AnalysisSource] = Field(
        default_factory=lambda: [AnalysisSource.YOUTUBE], min_length=1, max_length=3
    )
    selected_techniques: list[OptionalTechnique] | None = Field(default=None, max_length=6)

    @field_validator("query")
    @classmethod
    def clean_query(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Query cannot be blank.")
        return value

    @field_validator("confirmed_query")
    @classmethod
    def clean_confirmed_query(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Confirmed query cannot be blank.")
        return cleaned

    @model_validator(mode="after")
    def ensure_unique_options(self) -> "AnalysisJobCreate":
        if len(set(self.selected_sources)) != len(self.selected_sources):
            raise ValueError("Selected sources must be unique.")
        if self.selected_techniques is not None and len(set(self.selected_techniques)) != len(
            self.selected_techniques
        ):
            raise ValueError("Selected techniques must be unique.")
        return self


class AnalysisJobResponse(BaseModel):
    id: UUID
    user_id: UUID
    query: str
    confirmed_query: str | None
    source_config: dict
    technique_config: dict
    status: JobStatus
    attempt_count: int
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    error_summary: str | None
    configuration_snapshot: dict | None = None


class AnalysisJobList(BaseModel):
    items: list[AnalysisJobResponse]
    limit: int
    offset: int


class AnalysisResultResponse(BaseModel):
    id: UUID
    job_id: UUID
    result_data: dict
    created_at: datetime
