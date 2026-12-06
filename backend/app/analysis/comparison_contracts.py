"""Persistable source-separated comparison assessments; never pooled metrics."""

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisKind,
    AnalysisLimitation,
    AnalysisRunStatus,
    _require_aware_utc,
)
from app.collections.contracts import CollectionSource


class ComparisonMetricKey(StrEnum):
    POSITIVE_SENTIMENT_SHARE = "sentiment_positive_share"
    NEUTRAL_SENTIMENT_SHARE = "sentiment_neutral_share"
    NEGATIVE_SENTIMENT_SHARE = "sentiment_negative_share"
    PUBLICATION_ACTIVITY = "publication_activity"
    TOPIC_CATEGORY_SHARE = "topic_category_share"
    ASPECT_SENTIMENT_SHARE = "aspect_sentiment_share"
    ENGAGEMENT_RATE = "engagement_rate"


class ComparisonStatus(StrEnum):
    COMPARABLE = "comparable"
    INCOMPATIBLE = "incompatible"
    UNAVAILABLE = "unavailable"
    INSUFFICIENT = "insufficient"


class ComparisonReason(StrEnum):
    SIGNATURE_MATCH = "metric_signature_match"
    POPULATION_MISMATCH = "population_mismatch"
    DEFINITION_MISMATCH = "metric_definition_mismatch"
    UNIT_MISMATCH = "unit_mismatch"
    DENOMINATOR_MISMATCH = "denominator_mismatch"
    WINDOW_MISMATCH = "time_window_mismatch"
    GRANULARITY_MISMATCH = "bucket_granularity_mismatch"
    SOURCE_RESULT_MISSING = "source_result_missing"
    SOURCE_UNAVAILABLE = "source_unavailable"
    INCOMPLETE_COVERAGE = "incomplete_source_coverage"
    SMALL_SAMPLE = "insufficient_sample_size"
    ARTICLE_VIDEO_VOLUME = "article_and_video_counts_are_different_units"
    OPAQUE_TOPIC_IDS = "opaque_topic_ids_are_source_scoped"
    OPAQUE_ASPECT_IDS = "opaque_aspect_ids_are_source_scoped"


class ComparisonMetricPoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    bucket_start: datetime
    bucket_end: datetime
    sample_count: int = Field(ge=0)
    value: float = Field(ge=0)

    @model_validator(mode="after")
    def validate_point(self) -> "ComparisonMetricPoint":
        start = _require_aware_utc(self.bucket_start, "Comparison bucket start")
        end = _require_aware_utc(self.bucket_end, "Comparison bucket end")
        if end <= start:
            raise ValueError("Comparison buckets must be positive timezone-aware intervals.")
        object.__setattr__(self, "bucket_start", start)
        object.__setattr__(self, "bucket_end", end)
        return self


class ComparisonMetricCoverage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    result_status: AnalysisRunStatus
    coverage: AnalysisCoverage
    sample_count: int = Field(ge=0)
    records_seen: int = Field(ge=0)
    limitations: list[AnalysisLimitation] = Field(default_factory=list, max_length=20)


class SourceMetricValue(BaseModel):
    """One source's metric; IDs and values never lose their source identity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Literal[CollectionSource.NEWS_RSS, CollectionSource.YOUTUBE]
    analysis: AnalysisKind
    metric_ref: str = Field(min_length=1, max_length=300)
    comparison_key: ComparisonMetricKey | None = None
    metric_definition: str = Field(min_length=1, max_length=240)
    unit: str = Field(min_length=1, max_length=64)
    denominator: str = Field(min_length=1, max_length=120)
    population: str = Field(min_length=1, max_length=80)
    value: float | int | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    granularity: Literal["day", "week"] | None = None
    points: list[ComparisonMetricPoint] = Field(default_factory=list, max_length=1000)
    coverage: ComparisonMetricCoverage

    @model_validator(mode="after")
    def validate_metric(self) -> "SourceMetricValue":
        if (self.window_start is None) != (self.window_end is None):
            raise ValueError("Metric time windows require both start and end.")
        if self.window_start is not None:
            start = _require_aware_utc(self.window_start, "Metric window start")
            end = _require_aware_utc(self.window_end, "Metric window end")
            if end <= start:
                raise ValueError("Metric window must have positive duration.")
            object.__setattr__(self, "window_start", start)
            object.__setattr__(self, "window_end", end)
        if self.coverage.result_status in (
            AnalysisRunStatus.UNAVAILABLE, AnalysisRunStatus.FAILED, AnalysisRunStatus.BLOCKED
        ) and (self.value is not None or self.points):
            raise ValueError("Unavailable source metrics cannot carry values.")
        if self.value is not None and self.unit == "share_0_to_1" and not 0 <= self.value <= 1:
            raise ValueError("Share metrics must be fractions between zero and one.")
        return self


class CrossSourceMetricAssessment(BaseModel):
    """Pair status; values appear side by side only after every check passes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metric_key: ComparisonMetricKey
    status: ComparisonStatus
    reason: ComparisonReason
    rss_metric_ref: str | None = Field(default=None, max_length=300)
    youtube_metric_ref: str | None = Field(default=None, max_length=300)
    metric_definition: str | None = Field(default=None, max_length=240)
    unit: str | None = Field(default=None, max_length=64)
    denominator: str | None = Field(default=None, max_length=120)
    window_start: datetime | None = None
    window_end: datetime | None = None
    granularity: Literal["day", "week"] | None = None
    rss_value: float | int | None = None
    youtube_value: float | int | None = None
    rss_points: list[ComparisonMetricPoint] = Field(default_factory=list, max_length=1000)
    youtube_points: list[ComparisonMetricPoint] = Field(default_factory=list, max_length=1000)

    @model_validator(mode="after")
    def validate_assessment(self) -> "CrossSourceMetricAssessment":
        if self.status == ComparisonStatus.COMPARABLE:
            if (
                self.rss_metric_ref is None or self.youtube_metric_ref is None
                or self.rss_value is None or self.youtube_value is None
                or self.metric_definition is None or self.unit is None or self.denominator is None
            ):
                if not (
                    self.rss_metric_ref and self.youtube_metric_ref
                    and self.rss_points and self.youtube_points
                    and self.metric_definition and self.unit and self.denominator
                ):
                    raise ValueError("Comparable assessments require validated source values and a shared definition.")
            if self.reason != ComparisonReason.SIGNATURE_MATCH:
                raise ValueError("Comparable assessments must pass the metric signature checks.")
            if bool(self.rss_points) != bool(self.youtube_points):
                raise ValueError("Comparable trend series require points from both sources.")
        elif self.rss_value is not None or self.youtube_value is not None or self.rss_points or self.youtube_points:
            raise ValueError("Incompatible or unavailable values must remain source-separated.")
        if (self.window_start is None) != (self.window_end is None):
            raise ValueError("Comparison windows require both endpoints.")
        if self.window_start is not None:
            start = _require_aware_utc(self.window_start, "Comparison window start")
            end = _require_aware_utc(self.window_end, "Comparison window end")
            if end <= start:
                raise ValueError("Comparison window must have positive duration.")
            object.__setattr__(self, "window_start", start)
            object.__setattr__(self, "window_end", end)
        return self


class SubjectCrossSourceComparison(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    subject_index: int = Field(ge=0, le=19)
    subject_name: str = Field(min_length=1, max_length=200)
    source_metrics: list[SourceMetricValue] = Field(default_factory=list, max_length=500)
    assessments: list[CrossSourceMetricAssessment] = Field(default_factory=list, max_length=100)
    comparison_ready: bool = False

    @model_validator(mode="after")
    def validate_subject_separation(self) -> "SubjectCrossSourceComparison":
        refs = [item.metric_ref for item in self.source_metrics]
        if len(refs) != len(set(refs)):
            raise ValueError("Source metric references must be unique within a subject.")
        if any(
            assessment.rss_metric_ref == assessment.youtube_metric_ref
            for assessment in self.assessments
            if assessment.rss_metric_ref is not None and assessment.youtube_metric_ref is not None
        ):
            raise ValueError("Cross-source assessments cannot reuse source metric references.")
        has_comparable_evidence = any(
            item.status == ComparisonStatus.COMPARABLE for item in self.assessments
        )
        if self.comparison_ready != has_comparable_evidence:
            raise ValueError(
                "Subject comparison readiness must match its compatible metric assessments."
            )
        return self
