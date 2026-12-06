"""Allowlisted persisted job-result data; raw external content has no fields here."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.collections.contracts import (
    CollectionSource,
    SafeSourceErrorCode,
    SourceOutcomeStatus,
)
from app.analysis.contracts import DashboardAnalysisResult
from app.schemas.analyses import AnalysisSource, OptionalTechnique
from app.analysis.comparison_contracts import SubjectCrossSourceComparison
from app.summaries.contracts import ComparativeSummary


class PersistedSourceOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: SourceOutcomeStatus
    records_seen: int = Field(default=0, ge=0)
    records_used: int = Field(default=0, ge=0)
    error_codes: list[SafeSourceErrorCode] = Field(default_factory=list)


class PersistedAnalysisSummary(BaseModel):
    """Only RSS-derived summaries are persisted until YouTube approval is confirmed."""

    model_config = ConfigDict(extra="forbid")

    source: Literal[CollectionSource.YOUTUBE, CollectionSource.NEWS_RSS]
    analysis: Literal[
        "youtube_sentiment",
        "youtube_topic",
        "youtube_aspect_sentiment",
        "sentiment_analysis",
        "topic_analysis",
        "aspect_based_sentiment",
        "trend_analysis",
    ]
    subject_index: int = Field(ge=0, le=19)
    sample_count: int = Field(ge=0)
    positive_count: int | None = Field(default=None, ge=0)
    neutral_count: int | None = Field(default=None, ge=0)
    negative_count: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_source_analysis_pair(self) -> "PersistedAnalysisSummary":
        youtube_analyses = {"youtube_sentiment", "youtube_topic", "youtube_aspect_sentiment"}
        if self.source == CollectionSource.YOUTUBE and self.analysis not in youtube_analyses:
            raise ValueError("YouTube summaries must identify an approved aggregate analysis.")
        if self.source == CollectionSource.NEWS_RSS and self.analysis in youtube_analyses:
            raise ValueError("YouTube summaries must identify the YouTube source.")
        if self.source == CollectionSource.YOUTUBE and self.analysis == "youtube_sentiment":
            counts = (self.positive_count, self.neutral_count, self.negative_count)
            if any(value is None for value in counts) or sum(counts) != self.sample_count:
                raise ValueError("YouTube sentiment summaries require aggregate class counts matching the sample count.")
        elif self.source == CollectionSource.YOUTUBE and any(
            value is not None for value in (self.positive_count, self.neutral_count, self.negative_count)
        ):
            raise ValueError("Topic and aspect summaries cannot use overall sentiment count fields.")
        return self


class AnalysisJobResult(BaseModel):
    """Persist only recognized summary fields, never comments or article text."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    simulated: bool = False
    message: Literal[
        "Simulated test result. No external sources were queried and no analysis algorithms were run."
    ] | None = None
    selected_sources: list[AnalysisSource] = Field(default_factory=list)
    selected_optional_techniques: list[OptionalTechnique] = Field(default_factory=list)
    source_outcomes: dict[CollectionSource, PersistedSourceOutcome] = Field(default_factory=dict)
    analysis_summaries: list[PersistedAnalysisSummary] = Field(default_factory=list)
    analysis_results: list[DashboardAnalysisResult] = Field(default_factory=list, max_length=500)
    comparative_summary: ComparativeSummary | None = None
    source_comparisons: list[SubjectCrossSourceComparison] = Field(default_factory=list, max_length=20)
    coverage_status: Literal["complete", "partial", "unavailable"] = "unavailable"
    comparison_ready: bool = False
    coverage_note: Literal[
        "Required sources are complete and RSS summary sentiment ran; source metrics remain separate unless compatibility checks pass.",
        "Source coverage is incomplete; do not treat this as a complete comparison.",
        "No usable required-source records were collected; no comparison is available.",
    ] = "No usable required-source records were collected; no comparison is available."

    @model_validator(mode="after")
    def validate_comparison_readiness(self) -> "AnalysisJobResult":
        if self.comparison_ready and (
            not self.source_comparisons
            or not all(item.comparison_ready for item in self.source_comparisons)
        ):
            raise ValueError(
                "Job comparison readiness requires compatible evidence for every confirmed subject."
            )
        subject_indexes = [item.subject_index for item in self.source_comparisons]
        if len(subject_indexes) != len(set(subject_indexes)):
            raise ValueError("Cross-source comparisons must contain each subject at most once.")
        return self

