"""Temporary source-specific analyzer interfaces and strict output contracts.

Input sample text is transient and must never be included in persisted result
models. This module defines contracts only; it executes no analysis.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from enum import StrEnum
from math import isclose
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.collections.contracts import CollectionSource, SourceOutcomeStatus


# Shares are fractions in [0, 1]. This one percentage-point tolerance allows
# ordinary two-decimal display rounding, including a residual category.
SHARE_ROUNDING_TOLERANCE = 0.01
_TOPIC_ID_PATTERN = r"^topic_[a-f0-9]{16}$"
_ASPECT_ID_PATTERN = r"^aspect_[a-f0-9]{16}$"


def _require_aware_utc(value: datetime, field_name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must include a timezone.")
    return value.astimezone(timezone.utc)


def _validate_sample_in_window(sample_at: datetime | None, scope: "AnalysisScope") -> None:
    if sample_at is None:
        return
    normalized = _require_aware_utc(sample_at, "Sample timestamp")
    if scope.time_window is not None and not (
        scope.time_window.start <= normalized <= scope.time_window.end
    ):
        raise ValueError("Sample timestamp must fall within the requested time window.")


class AnalysisKind(StrEnum):
    SENTIMENT = "sentiment_analysis"
    ENGAGEMENT = "engagement_analysis"
    TOPIC = "topic_analysis"
    ASPECT_SENTIMENT = "aspect_based_sentiment"
    TREND = "trend_analysis"
    COVERAGE = "coverage_analysis"
    MULTILINGUAL_SENTIMENT = "multilingual_sentiment_analysis"


class AnalysisRunStatus(StrEnum):
    SUCCESS = "success"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"
    BLOCKED = "blocked"


class AnalysisCoverage(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"


class ContentBasis(StrEnum):
    YOUTUBE_COMMENT = "youtube_comment"
    YOUTUBE_VIDEO_STATISTICS = "youtube_video_statistics"
    YOUTUBE_COMMENT_AND_VIDEO_STATISTICS = "youtube_comment_and_video_statistics"
    NEWS_RSS_SUMMARY = "news_rss_summary"
    NEWS_RSS_LICENSED_ARTICLE = "news_rss_licensed_article_text"
    NEWS_RSS_METADATA = "news_rss_article_metadata"
    NEWS_RSS_SUMMARY_METADATA = "news_rss_summary_and_article_metadata"
    NONE = "none"


class AnalysisLimitation(StrEnum):
    SAMPLED_DATA_NOT_POPULATION = "sampled_data_not_population"
    SMALL_SAMPLE = "small_sample"
    SOURCE_COVERAGE_INCOMPLETE = "source_coverage_incomplete"
    SUMMARY_ONLY = "summary_only"
    METRICS_NOT_PROVIDED_BY_SOURCE = "metrics_not_provided_by_source"
    LANGUAGE_OR_MODEL_LIMITATIONS = "language_or_model_limitations"
    HISTORICAL_WINDOW_UNAVAILABLE = "historical_window_unavailable"
    YOUTUBE_POLICY_NOT_VERIFIED = "youtube_policy_not_verified"
    MISSING_SOURCE_METADATA = "missing_source_metadata"
    ZERO_ENGAGEMENT_DENOMINATOR = "zero_engagement_denominator"
    NO_CAUSAL_INFERENCE = "no_causal_inference"


class AnalysisExclusionReason(StrEnum):
    EMPTY_TEXT = "empty_text"
    TEXT_TOO_LONG = "text_too_long"
    TOO_SHORT = "too_short"
    DUPLICATE = "duplicate"
    SAMPLE_LIMIT = "sample_limit"
    IRRELEVANT = "irrelevant"
    RELEVANCE_UNCERTAIN = "relevance_uncertain"
    OUTSIDE_TIME_WINDOW = "outside_time_window"
    MISSING_TIMESTAMP = "missing_timestamp"
    LANGUAGE_UNCERTAIN = "language_uncertain"
    UNSUPPORTED_LANGUAGE = "unsupported_language"
    SCORING_ERROR = "scoring_error"
    LOW_CONFIDENCE = "low_confidence"
    MODEL_INPUT_TRUNCATED = "model_input_truncated"
    MODEL_OUTPUT_INVALID = "model_output_invalid"
    MODEL_UNAVAILABLE = "model_unavailable"


class AnalysisExclusionCount(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    reason: AnalysisExclusionReason
    count: int = Field(ge=1)


class AnalysisTimeWindow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    start: datetime
    end: datetime

    @model_validator(mode="after")
    def validate_aware_window(self) -> "AnalysisTimeWindow":
        start = _require_aware_utc(self.start, "Analysis time-window start")
        end = _require_aware_utc(self.end, "Analysis time-window end")
        if end <= start:
            raise ValueError("Analysis time window must end after it starts.")
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)
        return self


class AnalysisScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    subject_index: int = Field(ge=0, le=19)
    subject_name: str = Field(min_length=1, max_length=200)
    time_window: AnalysisTimeWindow | None = None
    matched_aspects: list[str] = Field(default_factory=list, max_length=20)


class YouTubeCommentSample(BaseModel):
    """Transient analyzer input. Author identity is deliberately absent."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    comment_id: str = Field(min_length=1, max_length=200)
    video_id: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=20_000)
    original_text: str | None = Field(default=None, max_length=20_000)
    published_at: datetime | None = None
    subject_index: int = Field(ge=0, le=19)
    matched_aspects: list[str] = Field(default_factory=list, max_length=20)
    relevance_status: Literal["DIRECT", "CONTEXTUAL"] | None = None
    relevance_reason: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def normalize_publication_time(self) -> "YouTubeCommentSample":
        if self.published_at is not None:
            object.__setattr__(self, "published_at", _require_aware_utc(self.published_at, "YouTube comment publication time"))
        return self


class YouTubeSentimentAnalyzerInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Literal[CollectionSource.YOUTUBE] = CollectionSource.YOUTUBE
    content_basis: Literal[ContentBasis.YOUTUBE_COMMENT] = ContentBasis.YOUTUBE_COMMENT
    scope: AnalysisScope
    samples: list[YouTubeCommentSample] = Field(max_length=500)
    preexcluded: list[AnalysisExclusionCount] = Field(default_factory=list, max_length=15)
    comment_exclusions: list["YouTubeCommentInputExclusion"] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def require_one_subject_scope(self) -> "YouTubeSentimentAnalyzerInput":
        if any(sample.subject_index != self.scope.subject_index for sample in self.samples):
            raise ValueError("YouTube samples must match the request subject index.")
        for sample in self.samples:
            _validate_sample_in_window(sample.published_at, self.scope)
        sample_ids = [sample.comment_id for sample in self.samples]
        excluded_ids = [sample.comment_id for sample in self.comment_exclusions]
        if len(sample_ids) != len(set(sample_ids)):
            raise ValueError("YouTube sentiment input cannot count one comment ID more than once.")
        if len(excluded_ids) != len(set(excluded_ids)) or set(sample_ids) & set(excluded_ids):
            raise ValueError("YouTube sentiment included and excluded comments must be unique and disjoint.")
        if len({item.reason for item in self.preexcluded}) != len(self.preexcluded):
            raise ValueError("Pre-exclusion reasons must be unique.")
        return self


class YouTubeCommentInputExclusion(BaseModel):
    """Per-comment preprocessing exclusion retained for model traceability."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    comment_id: str = Field(min_length=1, max_length=200)
    video_id: str = Field(min_length=1, max_length=100)
    reason: AnalysisExclusionReason
    relevance_status: Literal["UNCERTAIN", "IRRELEVANT"] | None = None
    relevance_reason: str | None = Field(default=None, max_length=200)


class NewsRssArticleSample(BaseModel):
    """Transient RSS input; full article text must carry a rights reference."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    article_id: str = Field(min_length=1, max_length=500)
    title: str | None = Field(default=None, max_length=1000)
    summary: str | None = Field(default=None, max_length=20_000)
    licensed_full_text: str | None = Field(default=None, max_length=100_000)
    rights_reference: str | None = Field(default=None, max_length=2000)
    published_at: datetime | None = None
    subject_index: int = Field(ge=0, le=19)
    matched_aspects: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def require_rights_for_full_text(self) -> "NewsRssArticleSample":
        if self.licensed_full_text and not self.rights_reference:
            raise ValueError("Licensed article text requires its rights reference.")
        if not (self.title or self.summary or self.licensed_full_text):
            raise ValueError("Article sample has no usable text.")
        if self.published_at is not None:
            object.__setattr__(self, "published_at", _require_aware_utc(self.published_at, "RSS article publication time"))
        return self


class NewsRssSentimentAnalyzerInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Literal[CollectionSource.NEWS_RSS] = CollectionSource.NEWS_RSS
    content_basis: Literal[
        ContentBasis.NEWS_RSS_SUMMARY, ContentBasis.NEWS_RSS_LICENSED_ARTICLE
    ]
    scope: AnalysisScope
    samples: list[NewsRssArticleSample] = Field(max_length=500)
    preexcluded: list[AnalysisExclusionCount] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def validate_basis_for_samples(self) -> "NewsRssSentimentAnalyzerInput":
        if any(sample.subject_index != self.scope.subject_index for sample in self.samples):
            raise ValueError("News RSS samples must match the request subject index.")
        for sample in self.samples:
            _validate_sample_in_window(sample.published_at, self.scope)
        if self.content_basis == ContentBasis.NEWS_RSS_LICENSED_ARTICLE and any(
            not sample.licensed_full_text or not sample.rights_reference
            for sample in self.samples
        ):
            raise ValueError("Licensed-article analysis requires rights-cleared text for every sample.")
        if self.content_basis == ContentBasis.NEWS_RSS_SUMMARY and any(
            not (sample.title or sample.summary) for sample in self.samples
        ):
            raise ValueError("RSS-summary analysis requires a title or summary for every sample.")
        if self.content_basis == ContentBasis.NEWS_RSS_SUMMARY and any(
            sample.licensed_full_text is not None for sample in self.samples
        ):
            raise ValueError("RSS-summary analysis input cannot include full article text.")
        if len({item.reason for item in self.preexcluded}) != len(self.preexcluded):
            raise ValueError("Pre-exclusion reasons must be unique.")
        return self


class YouTubeVideoStatisticsSample(BaseModel):
    """Transient API statistics; missing values are not converted to zero."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    video_id: str = Field(min_length=1, max_length=100)
    view_count: int | None = Field(default=None, ge=0)
    like_count: int | None = Field(default=None, ge=0)
    comment_count: int | None = Field(default=None, ge=0)
    collected_comment_count: int | None = Field(default=None, ge=0)
    retrieved_at: datetime

    @model_validator(mode="after")
    def validate_statistics(self) -> "YouTubeVideoStatisticsSample":
        object.__setattr__(self, "retrieved_at", _require_aware_utc(self.retrieved_at, "YouTube statistics retrieval time"))
        return self


class YouTubeEngagementAnalyzerInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Literal[CollectionSource.YOUTUBE] = CollectionSource.YOUTUBE
    content_basis: Literal[ContentBasis.YOUTUBE_VIDEO_STATISTICS] = ContentBasis.YOUTUBE_VIDEO_STATISTICS
    scope: AnalysisScope
    videos: list[YouTubeVideoStatisticsSample] = Field(min_length=1, max_length=5)
    records_seen: int | None = Field(default=None, ge=1, le=5)
    source_status: SourceOutcomeStatus = SourceOutcomeStatus.SUCCESS

    @model_validator(mode="after")
    def validate_records_seen(self) -> "YouTubeEngagementAnalyzerInput":
        if self.records_seen is not None and self.records_seen < len(self.videos):
            raise ValueError("Engagement records_seen cannot be less than available-statistic samples.")
        return self


class NewsRssEngagementAnalyzerInput(BaseModel):
    """RSS engagement input is an explicit unavailable state, not fabricated zeros."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Literal[CollectionSource.NEWS_RSS] = CollectionSource.NEWS_RSS
    scope: AnalysisScope
    status: Literal[AnalysisRunStatus.UNAVAILABLE] = AnalysisRunStatus.UNAVAILABLE
    limitation: Literal[AnalysisLimitation.METRICS_NOT_PROVIDED_BY_SOURCE] = AnalysisLimitation.METRICS_NOT_PROVIDED_BY_SOURCE


class SentimentDistribution(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    positive_count: int = Field(ge=0)
    neutral_count: int = Field(ge=0)
    negative_count: int = Field(ge=0)
    positive_share: float = Field(ge=0, le=1)
    neutral_share: float = Field(ge=0, le=1)
    negative_share: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def validate_distribution(self) -> "SentimentDistribution":
        total = self.positive_count + self.neutral_count + self.negative_count
        if total <= 0:
            raise ValueError("A sentiment distribution needs at least one scored sample.")
        if not isclose(self.positive_share + self.neutral_share + self.negative_share, 1.0, abs_tol=1e-8):
            raise ValueError("Sentiment shares must sum to one.")
        for count, share in (
            (self.positive_count, self.positive_share),
            (self.neutral_count, self.neutral_share),
            (self.negative_count, self.negative_share),
        ):
            if abs(share - count / total) > SHARE_ROUNDING_TOLERANCE:
                raise ValueError("Sentiment shares must match their sample counts within rounding tolerance.")
        return self


class SentimentChartCategory(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    label: Literal["positive", "negative", "neutral"]
    count: int = Field(ge=0)
    percentage: float = Field(ge=0, le=100)


class SentimentChartDistribution(BaseModel):
    """Chart-independent counts and percentages over scored comments only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    denominator: int = Field(ge=1)
    unit: Literal["percent"] = "percent"
    categories: list[SentimentChartCategory] = Field(min_length=3, max_length=3)

    @model_validator(mode="after")
    def reconcile_categories(self) -> "SentimentChartDistribution":
        if {item.label for item in self.categories} != {"positive", "negative", "neutral"}:
            raise ValueError("Sentiment chart categories must include positive, negative and neutral exactly once.")
        if sum(item.count for item in self.categories) != self.denominator:
            raise ValueError("Sentiment chart counts must equal the scored-comment denominator.")
        for item in self.categories:
            expected = item.count / self.denominator * 100
            if not isclose(item.percentage, expected, rel_tol=1e-9, abs_tol=1e-8):
                raise ValueError("Sentiment chart percentages must use the scored-comment denominator.")
        return self


class YouTubeSentimentVideoSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    video_id: str = Field(min_length=1, max_length=100)
    distribution: SentimentChartDistribution


class YouTubeCommentProcessingSummary(BaseModel):
    """Reconciled comment outcomes without retaining source text or authors."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    records_seen: int = Field(ge=0)
    scored_count: int = Field(ge=0)
    uncertain_count: int = Field(ge=0)
    excluded_count: int = Field(default=0, ge=0)
    unsupported_count: int = Field(default=0, ge=0)
    failed_count: int = Field(default=0, ge=0)
    unscored_count: int = Field(ge=0)
    relevance_counts: dict[Literal["direct", "contextual", "uncertain", "irrelevant"], int]
    exclusion_counts: list[AnalysisExclusionCount] = Field(default_factory=list, max_length=15)

    @model_validator(mode="after")
    def reconcile_processing(self) -> "YouTubeCommentProcessingSummary":
        if (self.scored_count + self.uncertain_count + self.excluded_count + self.unsupported_count
                + self.failed_count + self.unscored_count != self.records_seen):
            raise ValueError("Comment processing counts must reconcile with records seen.")
        if set(self.relevance_counts) != {"direct", "contextual", "uncertain", "irrelevant"}:
            raise ValueError("Processing summary must report all four relevance classes.")
        if any(value < 0 for value in self.relevance_counts.values()):
            raise ValueError("Relevance counts cannot be negative.")
        if len({item.reason for item in self.exclusion_counts}) != len(self.exclusion_counts):
            raise ValueError("Processing exclusion reasons must be unique.")
        return self


class AnalysisResultMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    subject_index: int = Field(ge=0, le=19)
    subject_name: str = Field(min_length=1, max_length=200)
    time_window: AnalysisTimeWindow | None = None
    status: AnalysisRunStatus
    content_basis: ContentBasis
    method: str | None = Field(default=None, min_length=1, max_length=100)
    version: str | None = Field(default=None, min_length=1, max_length=100)
    sample_count: int = Field(default=0, ge=0)
    records_seen: int = Field(default=0, ge=0)
    coverage: AnalysisCoverage
    limitations: list[AnalysisLimitation] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def validate_run_metadata(self) -> "AnalysisResultMetadata":
        if self.sample_count > self.records_seen:
            raise ValueError("Scored sample count cannot exceed records seen.")
        if self.status == AnalysisRunStatus.SUCCESS:
            if self.coverage != AnalysisCoverage.COMPLETE:
                raise ValueError("Successful analysis requires complete coverage.")
            if not self.method or not self.version or self.sample_count < 1:
                raise ValueError("Usable analysis results require method, version and a sample.")
        elif self.status == AnalysisRunStatus.PARTIAL:
            if self.coverage != AnalysisCoverage.PARTIAL:
                raise ValueError("Partial analysis requires partial coverage.")
            if not self.method or not self.version or self.sample_count < 1:
                raise ValueError("Usable analysis results require method, version and a sample.")
        elif self.status in (AnalysisRunStatus.UNAVAILABLE, AnalysisRunStatus.FAILED, AnalysisRunStatus.BLOCKED):
            if self.coverage != AnalysisCoverage.UNAVAILABLE:
                raise ValueError("Unavailable, failed, or blocked analysis requires unavailable coverage.")
            if self.sample_count != 0:
                raise ValueError("Unavailable, failed, or blocked analysis cannot report scored samples.")
            if self.method is not None or self.version is not None:
                raise ValueError("Unavailable, failed, or blocked analysis cannot claim an executed method.")
        return self


class YouTubeEngagementObservation(BaseModel):
    """Source-native video counts; no combined or derived score is represented."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    video_id: str = Field(min_length=1, max_length=100)
    view_count: int | None = Field(default=None, ge=0)
    like_count: int | None = Field(default=None, ge=0)
    comment_count: int | None = Field(default=None, ge=0)
    retrieved_at: datetime

    @model_validator(mode="after")
    def validate_observation(self) -> "YouTubeEngagementObservation":
        if self.view_count is None and self.like_count is None and self.comment_count is None:
            raise ValueError("Engagement observation must include at least one available metric.")
        object.__setattr__(self, "retrieved_at", _require_aware_utc(self.retrieved_at, "YouTube observation retrieval time"))
        return self


class YouTubeEngagementAnalyzerOutput(BaseModel):
    """Transient source-specific observations; not a persisted analysis result."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Literal[CollectionSource.YOUTUBE] = CollectionSource.YOUTUBE
    analysis: Literal[AnalysisKind.ENGAGEMENT] = AnalysisKind.ENGAGEMENT
    metadata: AnalysisResultMetadata
    observations: list[YouTubeEngagementObservation] = Field(max_length=5)

    @model_validator(mode="after")
    def validate_engagement_output(self) -> "YouTubeEngagementAnalyzerOutput":
        if self.metadata.content_basis != ContentBasis.YOUTUBE_VIDEO_STATISTICS:
            raise ValueError("YouTube engagement output requires video-statistics content basis.")
        if self.metadata.status in (AnalysisRunStatus.SUCCESS, AnalysisRunStatus.PARTIAL):
            if len(self.observations) != self.metadata.sample_count:
                raise ValueError("Engagement observations must match the reported sample count.")
            if len({item.video_id for item in self.observations}) != len(self.observations):
                raise ValueError("YouTube engagement observations must use unique video IDs.")
        elif self.observations:
            raise ValueError("Unavailable or failed engagement output cannot contain observations.")
        return self


class AnalyzerContract(Protocol):
    def analyze(self, request: BaseModel) -> BaseModel: ...


# Source-specific entry points are protocols only; Stage 6.4.2 adds no engine.
class YouTubeSentimentAnalyzer(Protocol):
    def analyze(self, request: YouTubeSentimentAnalyzerInput) -> "YouTubePolicyBlockedResult": ...


class NewsRssSentimentAnalyzer(Protocol):
    def analyze(self, request: NewsRssSentimentAnalyzerInput) -> "NewsRssSentimentResult": ...


class YouTubeEngagementAnalyzer(Protocol):
    def analyze(self, request: YouTubeEngagementAnalyzerInput) -> YouTubeEngagementAnalyzerOutput: ...


class NewsRssEngagementAnalyzer(Protocol):
    def analyze(self, request: NewsRssEngagementAnalyzerInput) -> "NewsRssEngagementUnavailableResult": ...


class TopicAnalyzer(Protocol):
    def analyze(self, request: NewsRssSentimentAnalyzerInput) -> "NewsRssTopicResult": ...


class AspectSentimentAnalyzer(Protocol):
    def analyze(self, request: NewsRssSentimentAnalyzerInput) -> "NewsRssAspectSentimentResult": ...


class TrendAnalyzer(Protocol):
    def analyze(self, request: BaseModel) -> "NewsRssTrendResult": ...


class YouTubePolicyUse(StrEnum):
    VIDEO_METADATA_COLLECTION = "video_metadata_collection"
    COMMENT_COLLECTION = "comment_collection"
    SENTIMENT = "viewer_sentiment_analysis"
    ENGAGEMENT_DERIVATION = "engagement_derived_metrics"
    TOPIC = "content_categorization"
    ASPECT_SENTIMENT = "aspect_sentiment_analysis"
    TREND = "historical_trend_analysis"
    CROSS_CHANNEL_AGGREGATION = "cross_channel_aggregation"


class YouTubeApprovalStatus(StrEnum):
    UNVERIFIED = "unverified"
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    REVOKED = "revoked"


class YouTubeExternalApprovalEvidence(BaseModel):
    """Claims supplied to a verifier; none of these claims are trusted by themselves."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    authority: Literal["youtube_api_services"]
    case_reference: str = Field(min_length=1, max_length=300)
    client_id: str = Field(min_length=1, max_length=200)
    project_id: str = Field(min_length=1, max_length=200)
    status: YouTubeApprovalStatus
    permitted_uses: frozenset[YouTubePolicyUse] = Field(default_factory=frozenset)
    signed_evidence: str = Field(min_length=32, max_length=10_000)
    valid_from: datetime
    expires_at: datetime

    @model_validator(mode="after")
    def validate_validity(self) -> "YouTubeExternalApprovalEvidence":
        object.__setattr__(self, "valid_from", _require_aware_utc(self.valid_from, "External YouTube approval start"))
        object.__setattr__(self, "expires_at", _require_aware_utc(self.expires_at, "External YouTube approval expiry"))
        if self.expires_at <= self.valid_from:
            raise ValueError("External YouTube approval expiry must follow its start.")
        if self.status != YouTubeApprovalStatus.APPROVED and self.permitted_uses:
            raise ValueError("Only approved evidence may declare permitted uses.")
        return self


class ExternalYouTubeApprovalVerifier(Protocol):
    """Adapter must authenticate the approval against an authoritative external record."""

    def verify(self, evidence: YouTubeExternalApprovalEvidence) -> bool: ...


class YouTubeDerivedMetricsPolicyGate:
    """Deny by default; no setting, user preference, or reference string can grant."""

    def __init__(
        self,
        verifier: ExternalYouTubeApprovalVerifier | None = None,
        *,
        client_id: str | None = None,
        project_id: str | None = None,
    ) -> None:
        self._verifier = verifier
        self._client_id = client_id
        self._project_id = project_id

    def require_authorized(
        self, use: YouTubePolicyUse, evidence: YouTubeExternalApprovalEvidence | None = None
    ) -> None:
        verified = False
        if (
            self._verifier is not None
            and evidence is not None
            and isinstance(use, YouTubePolicyUse)
            and evidence.authority == "youtube_api_services"
            and self._client_id is not None
            and self._project_id is not None
            and evidence.client_id == self._client_id
            and evidence.project_id == self._project_id
            and evidence.status == YouTubeApprovalStatus.APPROVED
            and use in evidence.permitted_uses
            and evidence.expires_at.astimezone(timezone.utc) > datetime.now(timezone.utc)
            and evidence.valid_from.astimezone(timezone.utc) <= datetime.now(timezone.utc)
        ):
            try:
                verified = self._verifier.verify(evidence) is True
            except Exception:
                verified = False
        if not verified:
            raise PermissionError("youtube_derived_metrics_policy_blocked")

    def is_authorized(
        self, use: YouTubePolicyUse, evidence: YouTubeExternalApprovalEvidence | None = None
    ) -> bool:
        try:
            self.require_authorized(use, evidence)
            return True
        except PermissionError:
            return False

    def is_authorized(
        self, use: YouTubePolicyUse, evidence: YouTubeExternalApprovalEvidence | None = None
    ) -> bool:
        try:
            self.require_authorized(use, evidence)
            return True
        except PermissionError:
            return False

    def require_comment_collection(self, evidence: YouTubeExternalApprovalEvidence | None = None) -> None:
        self.require_authorized(YouTubePolicyUse.COMMENT_COLLECTION, evidence)

    def require_api_request(
        self, endpoint: str, evidence: YouTubeExternalApprovalEvidence | None = None
    ) -> None:
        """Authorize every supported Data API endpoint; unknown paths fail closed."""
        if endpoint in {"search", "videos"}:
            use = YouTubePolicyUse.VIDEO_METADATA_COLLECTION
        elif endpoint == "commentThreads":
            use = YouTubePolicyUse.COMMENT_COLLECTION
        else:
            raise PermissionError("youtube_derived_metrics_policy_blocked")
        self.require_authorized(use, evidence)

    def require_analysis(
        self,
        use: YouTubePolicyUse,
        evidence: YouTubeExternalApprovalEvidence | None = None,
        *,
        cross_channel: bool = False,
    ) -> None:
        self.require_authorized(use, evidence)
        if cross_channel:
            self.require_authorized(YouTubePolicyUse.CROSS_CHANNEL_AGGREGATION, evidence)

    def run_authorized_analysis(
        self,
        use: YouTubePolicyUse,
        evidence: YouTubeExternalApprovalEvidence | None,
        operation,
        *,
        cross_channel: bool = False,
    ):
        """Check approval before invoking an analyzer; denied operations never run."""
        self.require_analysis(use, evidence, cross_channel=cross_channel)
        return operation()


class NewsRssSentimentResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    result_type: Literal["news_rss_sentiment"] = "news_rss_sentiment"
    source: Literal[CollectionSource.NEWS_RSS] = CollectionSource.NEWS_RSS
    analysis: Literal[AnalysisKind.SENTIMENT] = AnalysisKind.SENTIMENT
    metadata: AnalysisResultMetadata
    distribution: SentimentDistribution | None = None
    exclusions: list[AnalysisExclusionCount] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def validate_sentiment_output(self) -> "NewsRssSentimentResult":
        if self.metadata.content_basis not in (ContentBasis.NEWS_RSS_SUMMARY, ContentBasis.NEWS_RSS_LICENSED_ARTICLE):
            raise ValueError("News sentiment must identify summary or rights-cleared article text.")
        if len({item.reason for item in self.exclusions}) != len(self.exclusions):
            raise ValueError("Exclusion reasons must be unique.")
        if sum(item.count for item in self.exclusions) > self.metadata.records_seen - self.metadata.sample_count:
            raise ValueError("Exclusion counts cannot exceed unscored records.")
        if self.metadata.status == AnalysisRunStatus.BLOCKED and self.distribution is not None:
            raise ValueError("Blocked result cannot include a sentiment distribution.")
        if self.metadata.status in (AnalysisRunStatus.SUCCESS, AnalysisRunStatus.PARTIAL) and self.distribution is None:
            raise ValueError("Usable RSS sentiment results require a distribution.")
        if self.metadata.status in (AnalysisRunStatus.UNAVAILABLE, AnalysisRunStatus.FAILED, AnalysisRunStatus.BLOCKED) and self.distribution is not None:
            raise ValueError("Unavailable, failed, or blocked sentiment cannot include a distribution.")
        if self.distribution is not None:
            total = self.distribution.positive_count + self.distribution.neutral_count + self.distribution.negative_count
            if total != self.metadata.sample_count:
                raise ValueError("Distribution counts must match the analysis sample count.")
        return self


class NewsRssEngagementUnavailableResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    result_type: Literal["news_rss_engagement_unavailable"] = "news_rss_engagement_unavailable"
    source: Literal[CollectionSource.NEWS_RSS] = CollectionSource.NEWS_RSS
    analysis: Literal[AnalysisKind.ENGAGEMENT] = AnalysisKind.ENGAGEMENT
    metadata: AnalysisResultMetadata
    unavailable_reason: Literal["rss_feeds_do_not_provide_audience_engagement_metrics"] = "rss_feeds_do_not_provide_audience_engagement_metrics"

    @model_validator(mode="after")
    def require_unavailable(self) -> "NewsRssEngagementUnavailableResult":
        if self.metadata.status != AnalysisRunStatus.UNAVAILABLE or self.metadata.sample_count != 0:
            raise ValueError("RSS engagement must remain explicitly unavailable.")
        if self.metadata.content_basis != ContentBasis.NONE:
            raise ValueError("Unavailable RSS engagement has no content basis.")
        return self


class TopicValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    topic_id: str = Field(pattern=_TOPIC_ID_PATTERN)
    sample_count: int = Field(ge=0)
    sample_share: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def validate_share(self) -> "TopicValue":
        # The denominator is supplied by the containing analysis result.
        if self.sample_count == 0 and self.sample_share > SHARE_ROUNDING_TOLERANCE:
            raise ValueError("A zero-count topic cannot have a share above rounding tolerance.")
        return self


class NewsRssTopicResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    result_type: Literal["news_rss_topic"] = "news_rss_topic"
    source: Literal[CollectionSource.NEWS_RSS] = CollectionSource.NEWS_RSS
    analysis: Literal[AnalysisKind.TOPIC] = AnalysisKind.TOPIC
    metadata: AnalysisResultMetadata
    topics: list[TopicValue] = Field(max_length=100)

    @model_validator(mode="after")
    def validate_topic_result(self) -> "NewsRssTopicResult":
        if self.metadata.content_basis not in (ContentBasis.NEWS_RSS_SUMMARY, ContentBasis.NEWS_RSS_LICENSED_ARTICLE):
            raise ValueError("RSS topics must identify their text basis.")
        if self.metadata.status in (AnalysisRunStatus.UNAVAILABLE, AnalysisRunStatus.FAILED, AnalysisRunStatus.BLOCKED) and self.topics:
            raise ValueError("Unavailable, failed, or blocked topic analysis cannot include topics.")
        if self.metadata.sample_count == 0 and self.topics:
            raise ValueError("No topics can be reported without analyzed samples.")
        if any(topic.sample_count > self.metadata.sample_count for topic in self.topics):
            raise ValueError("Topic count cannot exceed analyzed samples.")
        if self.metadata.sample_count and any(
            abs(topic.sample_share - topic.sample_count / self.metadata.sample_count) > SHARE_ROUNDING_TOLERANCE
            for topic in self.topics
        ):
            raise ValueError("Topic shares must match their analyzed sample counts.")
        if self.metadata.status in (AnalysisRunStatus.SUCCESS, AnalysisRunStatus.PARTIAL) and not self.topics:
            raise ValueError("Usable topic results must include at least one topic.")
        if len({topic.topic_id for topic in self.topics}) != len(self.topics):
            raise ValueError("Topic identifiers must be unique within a result.")
        return self


class AspectSentimentValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    aspect_id: str = Field(pattern=_ASPECT_ID_PATTERN)
    distribution: SentimentDistribution


class NewsRssAspectSentimentResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    result_type: Literal["news_rss_aspect_sentiment"] = "news_rss_aspect_sentiment"
    source: Literal[CollectionSource.NEWS_RSS] = CollectionSource.NEWS_RSS
    analysis: Literal[AnalysisKind.ASPECT_SENTIMENT] = AnalysisKind.ASPECT_SENTIMENT
    metadata: AnalysisResultMetadata
    aspects: list[AspectSentimentValue] = Field(max_length=20)

    @model_validator(mode="after")
    def validate_aspect_result(self) -> "NewsRssAspectSentimentResult":
        if self.metadata.content_basis not in (ContentBasis.NEWS_RSS_SUMMARY, ContentBasis.NEWS_RSS_LICENSED_ARTICLE):
            raise ValueError("RSS aspect sentiment must identify its text basis.")
        if any(
            item.distribution.positive_count + item.distribution.neutral_count + item.distribution.negative_count > self.metadata.sample_count
            for item in self.aspects
        ):
            raise ValueError("Aspect sample count cannot exceed analyzed samples.")
        if self.metadata.status in (AnalysisRunStatus.SUCCESS, AnalysisRunStatus.PARTIAL) and not self.aspects:
            raise ValueError("Usable aspect results must include at least one aspect.")
        if self.metadata.status in (AnalysisRunStatus.UNAVAILABLE, AnalysisRunStatus.FAILED, AnalysisRunStatus.BLOCKED) and self.aspects:
            raise ValueError("Unavailable, failed, or blocked aspect analysis cannot include aspects.")
        if len({item.aspect_id for item in self.aspects}) != len(self.aspects):
            raise ValueError("Aspect identifiers must be unique within a result.")
        return self


class NewsRssPublisherCoverage(BaseModel):
    """Aggregate count for one publisher; article content is intentionally absent."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    publisher_id: str = Field(pattern=r"^publisher_[a-f0-9]{16}$")
    publisher_name: str = Field(min_length=1, max_length=200)
    article_count: int = Field(ge=1)
    article_share: float = Field(ge=0, le=1)
    rank: int = Field(ge=1, le=100)


class NewsRssCoverageDateBucket(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    period_start: date
    article_count: int = Field(ge=1)


class NewsRssCoverageResult(BaseModel):
    """RSS publisher and publication metadata aggregates, never social metrics."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    result_type: Literal["news_rss_coverage"] = "news_rss_coverage"
    source: Literal[CollectionSource.NEWS_RSS] = CollectionSource.NEWS_RSS
    analysis: Literal[AnalysisKind.COVERAGE] = AnalysisKind.COVERAGE
    metadata: AnalysisResultMetadata
    publishers: list[NewsRssPublisherCoverage] = Field(max_length=100)
    dated_article_count: int = Field(ge=0)
    missing_publisher_count: int = Field(ge=0)
    missing_timestamp_count: int = Field(ge=0)
    duplicate_count: int = Field(ge=0)
    empty_count: int = Field(ge=0)
    irrelevant_count: int = Field(ge=0)
    date_granularity: Literal["day", "week"] | None = None
    date_buckets: list[NewsRssCoverageDateBucket] = Field(max_length=1000)

    @model_validator(mode="after")
    def validate_coverage_aggregates(self) -> "NewsRssCoverageResult":
        if self.metadata.content_basis != ContentBasis.NEWS_RSS_METADATA:
            raise ValueError("RSS coverage requires article metadata as its content basis.")
        if self.metadata.status in (AnalysisRunStatus.UNAVAILABLE, AnalysisRunStatus.FAILED, AnalysisRunStatus.BLOCKED):
            if self.publishers or self.date_buckets or self.metadata.sample_count:
                raise ValueError("Unavailable coverage cannot contain aggregate records.")
        else:
            if sum(item.article_count for item in self.publishers) != self.metadata.sample_count:
                raise ValueError("Publisher counts must equal the number of unique relevant articles.")
            if not self.publishers or self.metadata.sample_count < 1:
                raise ValueError("Usable coverage requires at least one article and publisher bucket.")
            if any(abs(item.article_share - item.article_count / self.metadata.sample_count) > SHARE_ROUNDING_TOLERANCE for item in self.publishers):
                raise ValueError("Publisher shares must match article counts within rounding tolerance.")
            if abs(sum(item.article_share for item in self.publishers) - 1.0) > SHARE_ROUNDING_TOLERANCE:
                raise ValueError("Publisher shares must sum to one within rounding tolerance.")
            if len({item.publisher_id for item in self.publishers}) != len(self.publishers):
                raise ValueError("Publisher identifiers must be unique.")
            if [item.rank for item in self.publishers] != list(range(1, len(self.publishers) + 1)):
                raise ValueError("Publisher ranks must be consecutive and sorted.")
        if self.dated_article_count > self.metadata.sample_count:
            raise ValueError("Dated articles cannot exceed unique relevant articles.")
        if self.date_buckets and sum(bucket.article_count for bucket in self.date_buckets) != self.dated_article_count:
            raise ValueError("Date bucket counts must equal the dated article count.")
        if (self.date_granularity is None) != (not self.date_buckets):
            raise ValueError("Date granularity and date buckets must be provided together.")
        if self.date_granularity is None and self.dated_article_count >= 3 and self.metadata.status == AnalysisRunStatus.SUCCESS:
            raise ValueError("Sufficient dated samples require publication frequency buckets.")
        if self.metadata.status == AnalysisRunStatus.SUCCESS and (
            self.missing_publisher_count or self.missing_timestamp_count
        ):
            raise ValueError("Complete coverage cannot have missing publisher or timestamp metadata.")
        return self


class TrendPoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    bucket_start: datetime
    bucket_end: datetime
    sample_count: int = Field(ge=0)
    normalized_value: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def validate_bucket(self) -> "TrendPoint":
        start = _require_aware_utc(self.bucket_start, "Trend bucket start")
        end = _require_aware_utc(self.bucket_end, "Trend bucket end")
        if end <= start:
            raise ValueError("Trend buckets must be ordered timezone-aware intervals.")
        object.__setattr__(self, "bucket_start", start)
        object.__setattr__(self, "bucket_end", end)
        return self


class NewsRssTrendSeriesPoint(BaseModel):
    """A half-open UTC bucket; weekly buckets begin Monday at 00:00 UTC."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    bucket_start: datetime
    bucket_end: datetime
    sample_count: int = Field(ge=0)
    article_count: int = Field(ge=0)
    value: float = Field(ge=0)

    @model_validator(mode="after")
    def validate_series_point(self) -> "NewsRssTrendSeriesPoint":
        start = _require_aware_utc(self.bucket_start, "Trend bucket start")
        end = _require_aware_utc(self.bucket_end, "Trend bucket end")
        if end <= start:
            raise ValueError("Trend buckets must be ordered timezone-aware intervals.")
        if self.article_count > self.sample_count:
            raise ValueError("A trend metric count cannot exceed its bucket sample count.")
        object.__setattr__(self, "bucket_start", start)
        object.__setattr__(self, "bucket_end", end)
        return self


class NewsRssTrendSeries(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    metric: Literal[
        "coverage_article_count",
        "sentiment_positive_share",
        "sentiment_neutral_share",
        "sentiment_negative_share",
        "topic_article_count",
    ]
    topic_id: str | None = Field(default=None, pattern=_TOPIC_ID_PATTERN)
    direction: Literal["increasing", "decreasing", "stable", "insufficient_history"]
    points: list[NewsRssTrendSeriesPoint] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def validate_series(self) -> "NewsRssTrendSeries":
        if (self.metric == "topic_article_count") != (self.topic_id is not None):
            raise ValueError("Only topic activity series may carry a topic identifier.")
        previous_end = None
        for point in self.points:
            if previous_end is not None and point.bucket_start < previous_end:
                raise ValueError("Trend buckets must be ordered and non-overlapping.")
            previous_end = point.bucket_end
            if self.metric.startswith("sentiment_"):
                if point.sample_count and (
                    point.value > 1.0
                    or abs(point.value - point.article_count / point.sample_count) > SHARE_ROUNDING_TOLERANCE
                ):
                    raise ValueError("Sentiment trend shares must match their class counts.")
                if not point.sample_count and point.value != 0:
                    raise ValueError("Sentiment trend shares must match their class counts.")
            elif point.value != point.article_count:
                raise ValueError("Coverage and topic trend values must equal their article counts.")
        history_count = len(self.points) if self.metric == "publication_video_count" else sum(
            point.sample_count > 0 for point in self.points
        )
        if self.direction != "insufficient_history" and history_count < 3:
            raise ValueError("A directional trend requires at least three populated periods.")
        return self


class NewsRssTrendResult(BaseModel):
    """Future-compatible trend shape; this stage provides no trend execution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    result_type: Literal["news_rss_trend"] = "news_rss_trend"
    source: Literal[CollectionSource.NEWS_RSS] = CollectionSource.NEWS_RSS
    analysis: Literal[AnalysisKind.TREND] = AnalysisKind.TREND
    metadata: AnalysisResultMetadata
    # `metric` and `points` retain the original v1 shape for stored-result
    # compatibility. New multi-metric RSS trends use `series`.
    metric: Literal["sentiment_share", "topic_share", "aspect_share"] | None = None
    points: list[TrendPoint] = Field(default_factory=list, max_length=1000)
    granularity: Literal["day", "week"] | None = None
    missing_timestamp_count: int = Field(default=0, ge=0)
    duplicate_count: int = Field(default=0, ge=0)
    series: list[NewsRssTrendSeries] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def validate_trend_contract(self) -> "NewsRssTrendResult":
        if self.metadata.content_basis not in (
            ContentBasis.NEWS_RSS_SUMMARY,
            ContentBasis.NEWS_RSS_LICENSED_ARTICLE,
            ContentBasis.NEWS_RSS_METADATA,
            ContentBasis.NEWS_RSS_SUMMARY_METADATA,
        ):
            raise ValueError("RSS trend must identify its source text basis.")
        if self.series:
            if self.metric is not None or self.points:
                raise ValueError("New trend series cannot be mixed with legacy single-metric points.")
            if self.granularity is None:
                raise ValueError("RSS trend series require a date granularity.")
            if self.metadata.sample_count < 1:
                raise ValueError("Available RSS trend series require dated samples.")
            keys = [(item.metric, item.topic_id) for item in self.series]
            if len(keys) != len(set(keys)):
                raise ValueError("RSS trend series must be unique by metric and topic.")
            for series in self.series:
                for point in series.points:
                    expected_span = timedelta(days=1 if self.granularity == "day" else 7)
                    if point.bucket_end - point.bucket_start != expected_span:
                        raise ValueError("Trend bucket duration must match the declared granularity.")
                    if point.bucket_start.timetz() != time(0, tzinfo=timezone.utc):
                        raise ValueError("Trend buckets must start at UTC midnight.")
                if self.granularity == "week" and point.bucket_start.weekday() != 0:
                    raise ValueError("Weekly trend buckets must start on Monday UTC.")
                    if point.sample_count > self.metadata.sample_count:
                        raise ValueError("Trend point sample count cannot exceed the result sample count.")
                    if self.metadata.time_window is not None and (
                        point.bucket_start < self.metadata.time_window.start
                        or point.bucket_end > self.metadata.time_window.end
                    ):
                        raise ValueError("Trend points must fall within the requested time window.")
            if self.metadata.content_basis != ContentBasis.NEWS_RSS_SUMMARY_METADATA:
                raise ValueError("RSS trends use summary text and article metadata as separate inputs.")
            return self
        if self.metric is None and self.points:
            raise ValueError("Legacy trend points require a metric.")
        if any(point.sample_count > self.metadata.records_seen for point in self.points):
            raise ValueError("Trend bucket sample count cannot exceed records seen.")
        if self.metadata.status in (AnalysisRunStatus.UNAVAILABLE, AnalysisRunStatus.FAILED, AnalysisRunStatus.BLOCKED) and self.points:
            raise ValueError("Unavailable, failed, or blocked trend analysis cannot include points.")
        if self.metadata.status in (AnalysisRunStatus.SUCCESS, AnalysisRunStatus.PARTIAL) and not self.points:
            raise ValueError("Usable trend results must include time buckets.")
        if self.metadata.sample_count != sum(point.sample_count for point in self.points):
            raise ValueError("Trend bucket sample counts must match the analysis sample count.")
        previous_end = None
        for point in self.points:
            if previous_end is not None and point.bucket_start < previous_end:
                raise ValueError("Trend buckets must be ordered and non-overlapping.")
            if self.metadata.time_window is not None and (
                point.bucket_start < self.metadata.time_window.start
                or point.bucket_end > self.metadata.time_window.end
            ):
                raise ValueError("Trend buckets must fall within the requested time window.")
            previous_end = point.bucket_end
        return self


class YouTubeTrendPoint(BaseModel):
    """A half-open UTC bucket; weekly buckets begin Monday at 00:00 UTC."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    bucket_start: datetime
    bucket_end: datetime
    sample_count: int = Field(ge=0)
    value: float = Field(ge=0)

    @model_validator(mode="after")
    def validate_bucket(self) -> "YouTubeTrendPoint":
        start = _require_aware_utc(self.bucket_start, "YouTube trend bucket start")
        end = _require_aware_utc(self.bucket_end, "YouTube trend bucket end")
        if end <= start:
            raise ValueError("YouTube trend buckets must be ordered timezone-aware intervals.")
        object.__setattr__(self, "bucket_start", start)
        object.__setattr__(self, "bucket_end", end)
        return self


class YouTubeTrendSeries(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    metric: Literal[
        "publication_video_count", "mean_views", "mean_likes_per_100_views",
        "mean_comments_per_100_views", "mean_interactions_per_100_views",
        "sentiment_positive_share", "sentiment_neutral_share", "sentiment_negative_share",
        "topic_comment_count",
    ]
    topic_id: str | None = Field(default=None, pattern=_TOPIC_ID_PATTERN)
    direction: Literal["increasing", "decreasing", "stable", "insufficient_history"]
    points: list[YouTubeTrendPoint] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def validate_series(self) -> "YouTubeTrendSeries":
        if (self.metric == "topic_comment_count") != (self.topic_id is not None):
            raise ValueError("Only topic trend series may contain a topic identifier.")
        if self.metric.startswith("sentiment_") and any(point.value > 1 for point in self.points):
            raise ValueError("YouTube sentiment trend values must be shares.")
        previous_end = None
        for point in self.points:
            if previous_end is not None and point.bucket_start < previous_end:
                raise ValueError("YouTube trend buckets must be ordered and non-overlapping.")
            previous_end = point.bucket_end
        if self.direction != "insufficient_history" and sum(point.sample_count > 0 for point in self.points) < 3:
            raise ValueError("Directional YouTube trends require three populated buckets.")
        return self


class YouTubeTrendResult(BaseModel):
    """Subject-scoped aggregate temporal series with an explicit non-causal note."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    result_type: Literal["youtube_trend"] = "youtube_trend"
    source: Literal[CollectionSource.YOUTUBE] = CollectionSource.YOUTUBE
    analysis: Literal[AnalysisKind.TREND] = AnalysisKind.TREND
    metadata: AnalysisResultMetadata
    granularity: Literal["day", "week"] | None = None
    missing_date_count: int = Field(default=0, ge=0)
    missing_statistics_count: int = Field(default=0, ge=0)
    series: list[YouTubeTrendSeries] = Field(default_factory=list, max_length=100)
    interpretation_note: Literal["Temporal association only; no causal inference."] = "Temporal association only; no causal inference."

    @model_validator(mode="after")
    def validate_trend_result(self) -> "YouTubeTrendResult":
        if self.metadata.content_basis != ContentBasis.YOUTUBE_COMMENT_AND_VIDEO_STATISTICS:
            raise ValueError("YouTube trends require comment and video-statistics basis metadata.")
        unavailable = self.metadata.status in (AnalysisRunStatus.UNAVAILABLE, AnalysisRunStatus.FAILED, AnalysisRunStatus.BLOCKED)
        if unavailable:
            if self.series or self.metadata.sample_count or self.granularity is not None:
                raise ValueError("Unavailable YouTube trends cannot contain aggregate series.")
            return self
        if not self.series or self.metadata.sample_count < 1 or self.granularity is None:
            raise ValueError("Available YouTube trends require dated samples and bucket series.")
        if self.metadata.status == AnalysisRunStatus.SUCCESS and self.metadata.coverage != AnalysisCoverage.COMPLETE:
            raise ValueError("Successful YouTube trends require complete coverage.")
        keys = [(item.metric, item.topic_id) for item in self.series]
        if len(keys) != len(set(keys)):
            raise ValueError("YouTube trend series must be unique by metric and topic.")
        duration = timedelta(days=1 if self.granularity == "day" else 7)
        for series in self.series:
            for point in series.points:
                if point.bucket_end - point.bucket_start != duration:
                    raise ValueError("YouTube trend bucket duration does not match its granularity.")
                if point.bucket_start.timetz() != time(0, tzinfo=timezone.utc):
                    raise ValueError("YouTube trend buckets must start at UTC midnight.")
                if self.granularity == "week" and point.bucket_start.weekday() != 0:
                    raise ValueError("Weekly YouTube trend buckets must start on Monday UTC.")
                if point.sample_count > self.metadata.records_seen:
                    raise ValueError("Trend bucket sample count cannot exceed records seen.")
        return self


class YouTubeLanguageCount(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    language: str = Field(min_length=2, max_length=32)
    count: int = Field(ge=1)


class YouTubeSentimentResult(BaseModel):
    """Aggregate YouTube sentiment with optional comment-level model traces."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    result_type: Literal["youtube_sentiment"] = "youtube_sentiment"
    source: Literal[CollectionSource.YOUTUBE] = CollectionSource.YOUTUBE
    analysis: Literal[AnalysisKind.SENTIMENT] = AnalysisKind.SENTIMENT
    metadata: AnalysisResultMetadata
    distribution: SentimentDistribution | None = None
    exclusions: list[AnalysisExclusionCount] = Field(default_factory=list, max_length=15)
    comment_results: list["YouTubeCommentSentimentTrace"] = Field(default_factory=list, max_length=500)
    chart_distribution: SentimentChartDistribution | None = None
    per_video: list[YouTubeSentimentVideoSummary] = Field(default_factory=list, max_length=5)
    processing_summary: YouTubeCommentProcessingSummary | None = None
    language_counts: list[YouTubeLanguageCount] = Field(default_factory=list, max_length=30)

    @model_validator(mode="after")
    def validate_youtube_sentiment(self) -> "YouTubeSentimentResult":
        if self.metadata.content_basis != ContentBasis.YOUTUBE_COMMENT:
            raise ValueError("YouTube sentiment requires comment text as its content basis.")
        if self.metadata.status in (AnalysisRunStatus.UNAVAILABLE, AnalysisRunStatus.FAILED, AnalysisRunStatus.BLOCKED):
            if self.distribution is not None:
                raise ValueError("Unavailable YouTube sentiment cannot include aggregates.")
        elif self.distribution is None:
            raise ValueError("Available YouTube sentiment requires an aggregate distribution.")
        elif self.metadata.sample_count != (
            self.distribution.positive_count + self.distribution.neutral_count + self.distribution.negative_count
        ):
            raise ValueError("YouTube sentiment counts must match the analyzed sample count.")
        if len({item.reason for item in self.exclusions}) != len(self.exclusions):
            raise ValueError("YouTube sentiment exclusion reasons must be unique.")
        trace_ids = [item.comment_id for item in self.comment_results]
        if len(trace_ids) != len(set(trace_ids)):
            raise ValueError("YouTube sentiment result cannot contain duplicate comment IDs.")
        if self.comment_results and sum(
            item.status == YouTubeSentimentProcessingStatus.SCORED for item in self.comment_results
        ) != self.metadata.sample_count:
            raise ValueError("Per-comment scored rows must match the aggregate sample count.")
        if self.distribution is not None and self.chart_distribution is not None:
            if self.chart_distribution.denominator != self.metadata.sample_count:
                raise ValueError("Chart sentiment denominator must equal successfully scored comments.")
            chart_counts = {item.label: item.count for item in self.chart_distribution.categories}
            if chart_counts != {
                "positive": self.distribution.positive_count,
                "negative": self.distribution.negative_count,
                "neutral": self.distribution.neutral_count,
            }:
                raise ValueError("Chart sentiment counts must match the aggregate distribution.")
        if self.processing_summary is not None:
            if self.processing_summary.records_seen != self.metadata.records_seen:
                raise ValueError("Processing summary must reconcile with metadata records_seen.")
            if self.processing_summary.scored_count != self.metadata.sample_count:
                raise ValueError("Processing scored count must match sentiment samples.")
        if len({item.video_id for item in self.per_video}) != len(self.per_video):
            raise ValueError("Per-video sentiment rows must use unique video IDs.")
        if sum(item.distribution.denominator for item in self.per_video) > self.metadata.sample_count:
            raise ValueError("Per-video sentiment counts cannot exceed overall scored samples.")
        if len({item.language for item in self.language_counts}) != len(self.language_counts):
            raise ValueError("Detected language counts must use unique language codes.")
        if sum(item.count for item in self.language_counts) > self.metadata.records_seen:
            raise ValueError("Detected language counts cannot exceed records seen.")
        return self


class YouTubeIndicSentimentResult(YouTubeSentimentResult):
    """Separate advanced multilingual YouTube sentiment result."""

    result_type: Literal["youtube_indic_sentiment"] = "youtube_indic_sentiment"
    analysis: Literal[AnalysisKind.MULTILINGUAL_SENTIMENT] = AnalysisKind.MULTILINGUAL_SENTIMENT
    diagnostic_code: Literal[
        "optional_dependencies_missing", "model_files_missing", "model_load_failed", "analysis_failed"
    ] | None = None


class YouTubeSentimentProcessingStatus(StrEnum):
    SCORED = "scored"
    EXCLUDED = "excluded"
    UNCERTAIN = "uncertain"
    UNSUPPORTED = "unsupported"
    FAILED = "failed"


class SentimentClassProbabilities(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    positive: float = Field(ge=0, le=1)
    negative: float = Field(ge=0, le=1)
    neutral: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def validate_probability_sum(self) -> "SentimentClassProbabilities":
        if not isclose(self.positive + self.negative + self.neutral, 1.0, abs_tol=0.001):
            raise ValueError("Sentiment class probabilities must sum to one.")
        return self


class YouTubeCommentSentimentTrace(BaseModel):
    """Per-comment processing trace; source text and author details are excluded."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    comment_id: str = Field(min_length=1, max_length=200)
    video_id: str = Field(min_length=1, max_length=100)
    subject_index: int = Field(ge=0, le=19)
    label: Literal["positive", "negative", "neutral"] | None = None
    probabilities: SentimentClassProbabilities | None = None
    detected_language: str | None = Field(default=None, min_length=2, max_length=32)
    language_confidence: float | None = Field(default=None, ge=0, le=1)
    model: str = Field(min_length=1, max_length=100)
    version: str = Field(min_length=1, max_length=100)
    status: YouTubeSentimentProcessingStatus
    reason: AnalysisExclusionReason | None = None
    relevance_status: Literal["DIRECT", "CONTEXTUAL", "UNCERTAIN", "IRRELEVANT"] | None = None
    relevance_reason: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def validate_trace_state(self) -> "YouTubeCommentSentimentTrace":
        if self.language_confidence is not None and self.detected_language is None:
            raise ValueError("Language confidence requires a detected language.")
        if self.status == YouTubeSentimentProcessingStatus.SCORED:
            if self.label is None or self.reason is not None:
                raise ValueError("Scored comments require a label and no exclusion reason.")
        elif self.label is not None or self.probabilities is not None or self.reason is None:
            raise ValueError("Unscored comments require a reason and cannot contain predictions.")
        return self


class YouTubeTopicValue(BaseModel):
    """A readable topic assignment with traceable public comment IDs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    topic_id: str = Field(pattern=_TOPIC_ID_PATTERN)
    label: str | None = Field(default=None, min_length=1, max_length=120)
    sample_count: int = Field(ge=1)
    sample_share: float = Field(ge=0, le=1)
    comment_ids: list[str] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def validate_membership(self) -> "YouTubeTopicValue":
        if self.comment_ids and len(self.comment_ids) != self.sample_count:
            raise ValueError("YouTube topic comment IDs must match the topic frequency.")
        if len(set(self.comment_ids)) != len(self.comment_ids):
            raise ValueError("YouTube topic comment IDs must be unique.")
        return self


class YouTubeTopicResult(BaseModel):
    """Subject-level topic groups; labels and memberships are optional for legacy payloads."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    result_type: Literal["youtube_topic"] = "youtube_topic"
    source: Literal[CollectionSource.YOUTUBE] = CollectionSource.YOUTUBE
    analysis: Literal[AnalysisKind.TOPIC] = AnalysisKind.TOPIC
    metadata: AnalysisResultMetadata
    topics: list[YouTubeTopicValue | TopicValue] = Field(max_length=100)
    unassigned_count: int = Field(default=0, ge=0, le=500)
    unassigned_comment_ids: list[str] = Field(default_factory=list, max_length=500)
    exclusions: list[AnalysisExclusionCount] = Field(default_factory=list, max_length=15)

    @model_validator(mode="after")
    def validate_youtube_topics(self) -> "YouTubeTopicResult":
        if self.metadata.content_basis != ContentBasis.YOUTUBE_COMMENT:
            raise ValueError("YouTube topics require comments as their content basis.")
        if self.metadata.status in (AnalysisRunStatus.UNAVAILABLE, AnalysisRunStatus.FAILED, AnalysisRunStatus.BLOCKED):
            if self.topics:
                raise ValueError("Unavailable YouTube topic analysis cannot include topic groups.")
        elif not self.topics and self.unassigned_count == 0:
            raise ValueError("Available YouTube topic analysis requires topic groups.")
        if len({item.topic_id for item in self.topics}) != len(self.topics):
            raise ValueError("YouTube topic IDs must be unique.")
        if len({item.reason for item in self.exclusions}) != len(self.exclusions):
            raise ValueError("YouTube topic exclusion reasons must be unique.")
        if self.unassigned_comment_ids and len(self.unassigned_comment_ids) != self.unassigned_count:
            raise ValueError("Unassigned YouTube comment IDs must match the unassigned count.")
        if len(set(self.unassigned_comment_ids)) != len(self.unassigned_comment_ids):
            raise ValueError("Unassigned YouTube comment IDs must be unique.")
        assigned_ids = [comment_id for topic in self.topics for comment_id in getattr(topic, "comment_ids", [])]
        if len(set(assigned_ids)) != len(assigned_ids):
            raise ValueError("YouTube comment IDs cannot be assigned to multiple topics.")
        if set(assigned_ids) & set(self.unassigned_comment_ids):
            raise ValueError("YouTube topic assignments and unassigned comments must be disjoint.")
        assigned_count = sum(item.sample_count for item in self.topics)
        if self.topics or self.unassigned_count:
            if assigned_count + self.unassigned_count != self.metadata.sample_count:
                raise ValueError("YouTube topic and unassigned counts must match analyzed samples.")
            assigned_share = sum(item.sample_share for item in self.topics)
            expected_share = assigned_count / self.metadata.sample_count if self.metadata.sample_count else 0.0
            if abs(assigned_share - expected_share) > SHARE_ROUNDING_TOLERANCE:
                raise ValueError("YouTube topic shares must match assigned topic frequencies.")
        return self


class YouTubeAspectSentimentResult(BaseModel):
    """Aspect-level aggregate sentiment with opaque aspect IDs only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    result_type: Literal["youtube_aspect_sentiment"] = "youtube_aspect_sentiment"
    source: Literal[CollectionSource.YOUTUBE] = CollectionSource.YOUTUBE
    analysis: Literal[AnalysisKind.ASPECT_SENTIMENT] = AnalysisKind.ASPECT_SENTIMENT
    metadata: AnalysisResultMetadata
    aspects: list[AspectSentimentValue] = Field(max_length=20)

    @model_validator(mode="after")
    def validate_youtube_aspects(self) -> "YouTubeAspectSentimentResult":
        if self.metadata.content_basis != ContentBasis.YOUTUBE_COMMENT:
            raise ValueError("YouTube aspects require comments as their content basis.")
        if any(
            item.distribution.positive_count + item.distribution.neutral_count + item.distribution.negative_count
            > self.metadata.sample_count
            for item in self.aspects
        ):
            raise ValueError("YouTube aspect sample count cannot exceed analyzed comments.")
        if self.metadata.status in (AnalysisRunStatus.UNAVAILABLE, AnalysisRunStatus.FAILED, AnalysisRunStatus.BLOCKED):
            if self.aspects:
                raise ValueError("Unavailable YouTube aspect analysis cannot include aspect aggregates.")
        elif not self.aspects:
            raise ValueError("Available YouTube aspect analysis requires aggregates.")
        if len({item.aspect_id for item in self.aspects}) != len(self.aspects):
            raise ValueError("YouTube aspect IDs must be unique.")
        return self


class EngagementMetricAvailability(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"


class EngagementMetricUnavailableReason(StrEnum):
    MISSING_SOURCE_METRIC = "missing_source_metric"
    INCOMPLETE_VIDEO_METRICS = "incomplete_video_metrics"
    ZERO_VIEWS = "zero_views"
    NO_VIDEO_RECORDS = "no_video_records"
    COLLECTED_COMMENTS_NOT_PROVIDED = "collected_comments_not_provided"


class YouTubeEngagementMetricValue(BaseModel):
    """A chart-ready metric whose missingness is distinct from numeric zero."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    value: float | None
    unit: Literal["count", "percent"]
    availability: EngagementMetricAvailability
    reason: EngagementMetricUnavailableReason | None = None

    @model_validator(mode="after")
    def validate_availability(self) -> "YouTubeEngagementMetricValue":
        if self.availability == EngagementMetricAvailability.AVAILABLE:
            if self.value is None or self.reason is not None:
                raise ValueError("Available engagement metrics require a value and no unavailable reason.")
        elif self.value is not None or self.reason is None:
            raise ValueError("Unavailable engagement metrics require a reason and no fabricated value.")
        return self


class YouTubeEngagementMetrics(BaseModel):
    """Named metrics in stable chart-friendly units."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    views: YouTubeEngagementMetricValue
    likes: YouTubeEngagementMetricValue
    total_video_comments: YouTubeEngagementMetricValue
    total_interactions: YouTubeEngagementMetricValue
    engagement_rate_percent: YouTubeEngagementMetricValue
    collected_comments: YouTubeEngagementMetricValue | None = None

    @model_validator(mode="after")
    def validate_metric_units(self) -> "YouTubeEngagementMetrics":
        for name in ("views", "likes", "total_video_comments", "total_interactions"):
            if getattr(self, name).unit != "count":
                raise ValueError("Engagement count metrics must use count units.")
        if self.engagement_rate_percent.unit != "percent":
            raise ValueError("Engagement rate must use percent units.")
        if self.collected_comments is not None and self.collected_comments.unit != "count":
            raise ValueError("Collected comment samples must use count units.")
        return self


class YouTubeVideoEngagementAggregate(BaseModel):
    """Per-video engagement keyed by public video ID and collection timestamp."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    video_ordinal: int = Field(ge=1, le=5)
    video_id: str | None = Field(default=None, min_length=1, max_length=100)
    retrieved_at: datetime | None = None
    view_count: int | None = Field(default=None, ge=0)
    like_count: int | None = Field(default=None, ge=0)
    comment_count: int | None = Field(default=None, ge=0)
    collected_comment_count: int | None = Field(default=None, ge=0)
    likes_per_100_views: float | None = Field(default=None, ge=0)
    comments_per_100_views: float | None = Field(default=None, ge=0)
    interactions_per_100_views: float | None = Field(default=None, ge=0)
    metrics: YouTubeEngagementMetrics | None = None

    @model_validator(mode="after")
    def validate_video_rates(self) -> "YouTubeVideoEngagementAggregate":
        if self.retrieved_at is not None:
            object.__setattr__(self, "retrieved_at", _require_aware_utc(self.retrieved_at, "YouTube statistics collection time"))
        expected = {
            "likes_per_100_views": 100 * self.like_count / self.view_count if self.view_count and self.like_count is not None else None,
            "comments_per_100_views": 100 * self.comment_count / self.view_count if self.view_count and self.comment_count is not None else None,
            "interactions_per_100_views": (
                100 * (self.like_count + self.comment_count) / self.view_count
                if self.view_count and self.like_count is not None and self.comment_count is not None
                else None
            ),
        }
        for name, value in expected.items():
            actual = getattr(self, name)
            if (value is None) != (actual is None) or (
                value is not None and actual is not None and not isclose(value, actual, rel_tol=1e-9, abs_tol=1e-9)
            ):
                raise ValueError("Per-video engagement rates must match their source counts.")
        if self.metrics is not None:
            if self.video_id is None or self.retrieved_at is None:
                raise ValueError("Chart-ready per-video engagement needs an ID and collection timestamp.")
            expected_metrics = {
                "views": self.view_count,
                "likes": self.like_count,
                "total_video_comments": self.comment_count,
                "total_interactions": self.like_count + self.comment_count
                if self.like_count is not None and self.comment_count is not None else None,
                "engagement_rate_percent": expected["interactions_per_100_views"],
                "collected_comments": self.collected_comment_count,
            }
            for name, value in expected_metrics.items():
                actual = getattr(self.metrics, name)
                if actual is None and value is None:
                    continue
                if actual is None:
                    raise ValueError("Chart-ready metric is missing from its video result.")
                if (value is None) != (actual.value is None) or (
                    value is not None and actual.value is not None and not isclose(float(value), actual.value, rel_tol=1e-9, abs_tol=1e-9)
                ):
                    raise ValueError("Chart-ready video metrics must match source statistics.")
        return self


class YouTubeEngagementResult(BaseModel):
    """Subject-level engagement summary plus distinct per-video aggregates."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    result_type: Literal["youtube_engagement"] = "youtube_engagement"
    source: Literal[CollectionSource.YOUTUBE] = CollectionSource.YOUTUBE
    analysis: Literal[AnalysisKind.ENGAGEMENT] = AnalysisKind.ENGAGEMENT
    metadata: AnalysisResultMetadata
    source_status: SourceOutcomeStatus | None = None
    videos: list[YouTubeVideoEngagementAggregate] = Field(max_length=5)
    overall_metrics: YouTubeEngagementMetrics | None = None
    videos_with_views: int = Field(ge=0, le=5)
    videos_with_likes: int = Field(ge=0, le=5)
    videos_with_comments: int = Field(ge=0, le=5)
    mean_views: float | None = Field(default=None, ge=0)
    mean_likes: float | None = Field(default=None, ge=0)
    mean_comments: float | None = Field(default=None, ge=0)
    mean_likes_per_100_views: float | None = Field(default=None, ge=0)
    mean_comments_per_100_views: float | None = Field(default=None, ge=0)
    mean_interactions_per_100_views: float | None = Field(default=None, ge=0)
    videos_with_like_rate: int = Field(ge=0, le=5)
    videos_with_comment_rate: int = Field(ge=0, le=5)
    videos_with_interaction_rate: int = Field(ge=0, le=5)

    @model_validator(mode="after")
    def validate_engagement_result(self) -> "YouTubeEngagementResult":
        if self.metadata.content_basis != ContentBasis.YOUTUBE_VIDEO_STATISTICS:
            raise ValueError("YouTube engagement requires video statistics as its content basis.")
        chart_ready = self.overall_metrics is not None
        if self.metadata.status in (AnalysisRunStatus.UNAVAILABLE, AnalysisRunStatus.FAILED, AnalysisRunStatus.BLOCKED):
            if self.metadata.sample_count:
                raise ValueError("Unavailable YouTube engagement cannot claim analyzed metric samples.")
            if chart_ready and any(any(
                value is not None for value in (row.view_count, row.like_count, row.comment_count)
            ) for row in self.videos):
                raise ValueError("Unavailable chart-ready engagement cannot contain available source metrics.")
            if not chart_ready and self.videos:
                raise ValueError("Legacy unavailable YouTube engagement cannot include video aggregates.")
            if any(value is not None for value in (
                self.mean_views, self.mean_likes, self.mean_comments,
                self.mean_likes_per_100_views, self.mean_comments_per_100_views,
                self.mean_interactions_per_100_views,
            )) or any((self.videos_with_views, self.videos_with_likes, self.videos_with_comments,
                       self.videos_with_like_rate, self.videos_with_comment_rate,
                       self.videos_with_interaction_rate)):
                raise ValueError("Unavailable YouTube engagement cannot contain metric values.")
        elif chart_ready:
            expected_samples = sum(any(
                value is not None for value in (row.view_count, row.like_count, row.comment_count)
            ) for row in self.videos)
            if not self.videos or self.metadata.sample_count != expected_samples:
                raise ValueError("Chart-ready engagement sample counts must match videos with source statistics.")
            if any(row.metrics is None or row.video_id is None or row.retrieved_at is None for row in self.videos):
                raise ValueError("Every chart-ready video needs metrics, an ID and a collection timestamp.")
        elif not self.videos or self.metadata.sample_count != len(self.videos):
            raise ValueError("Available legacy engagement results need one aggregate per analyzed video.")
        if len({item.video_ordinal for item in self.videos}) != len(self.videos):
            raise ValueError("Video engagement ordinals must be unique.")
        video_ids = [item.video_id for item in self.videos if item.video_id is not None]
        if len(video_ids) != len(set(video_ids)):
            raise ValueError("Video engagement results must use unique video identifiers.")
        if self.videos_with_views > len(self.videos) or self.videos_with_likes > len(self.videos) or self.videos_with_comments > len(self.videos):
            raise ValueError("Metric coverage cannot exceed the analyzed video count.")
        expected_counts = {
            "videos_with_views": sum(item.view_count is not None for item in self.videos),
            "videos_with_likes": sum(item.like_count is not None for item in self.videos),
            "videos_with_comments": sum(item.comment_count is not None for item in self.videos),
            "videos_with_like_rate": sum(item.likes_per_100_views is not None for item in self.videos),
            "videos_with_comment_rate": sum(item.comments_per_100_views is not None for item in self.videos),
            "videos_with_interaction_rate": sum(item.interactions_per_100_views is not None for item in self.videos),
        }
        if any(getattr(self, name) != count for name, count in expected_counts.items()):
            raise ValueError("Engagement metric coverage counts must match video aggregates.")
        rate_fields = {
            "mean_views": "view_count",
            "mean_likes": "like_count",
            "mean_comments": "comment_count",
            "mean_likes_per_100_views": "likes_per_100_views",
            "mean_comments_per_100_views": "comments_per_100_views",
            "mean_interactions_per_100_views": "interactions_per_100_views",
        }
        for output_field, video_field in rate_fields.items():
            values = [getattr(item, video_field) for item in self.videos if getattr(item, video_field) is not None]
            expected = sum(values) / len(values) if values else None
            if output_field == "mean_interactions_per_100_views" and self.overall_metrics is not None:
                expected = self.overall_metrics.engagement_rate_percent.value
            actual = getattr(self, output_field)
            if (expected is None) != (actual is None) or (
                expected is not None and actual is not None and not isclose(expected, actual, rel_tol=1e-9, abs_tol=1e-9)
            ):
                raise ValueError("Subject engagement means must match the per-video aggregates.")
        if self.overall_metrics is not None:
            overall = self.overall_metrics
            if overall.collected_comments is not None:
                collected = [row.collected_comment_count for row in self.videos]
                expected_collected = (sum(collected) if self.videos and
                                      all(value is not None for value in collected) else None)
                if (expected_collected is None) != (overall.collected_comments.value is None) or (
                    expected_collected is not None and overall.collected_comments.value is not None
                    and not isclose(float(expected_collected), overall.collected_comments.value,
                                    rel_tol=1e-9, abs_tol=1e-9)
                ):
                    raise ValueError("Collected comment counts must reconcile independently from video comment totals.")
            for metric_name, row_field in (
                ("views", "view_count"),
                ("likes", "like_count"),
                ("total_video_comments", "comment_count"),
            ):
                metric = getattr(overall, metric_name)
                row_values = [getattr(row, row_field) for row in self.videos]
                complete_rows = (
                    self.source_status in (None, SourceOutcomeStatus.SUCCESS)
                    and self.metadata.records_seen == len(self.videos)
                )
                expected_total = (
                    sum(row_values) if complete_rows and row_values and all(value is not None for value in row_values)
                    else None
                )
                if (expected_total is None) != (metric.value is None) or (
                    expected_total is not None and metric.value is not None
                    and not isclose(float(expected_total), metric.value, rel_tol=1e-9, abs_tol=1e-9)
                ):
                    raise ValueError("Overall engagement totals must equal sums of complete per-video metrics.")
            if overall.total_interactions.availability == EngagementMetricAvailability.AVAILABLE:
                if (overall.likes.availability != EngagementMetricAvailability.AVAILABLE
                        or overall.total_video_comments.availability != EngagementMetricAvailability.AVAILABLE):
                    raise ValueError("Overall interactions require complete likes and video-comment totals.")
                expected_interactions = overall.likes.value + overall.total_video_comments.value
                if not isclose(overall.total_interactions.value, expected_interactions, rel_tol=1e-9, abs_tol=1e-9):
                    raise ValueError("Overall interactions must equal likes plus video comments.")
            if overall.engagement_rate_percent.availability == EngagementMetricAvailability.AVAILABLE:
                if (overall.views.availability != EngagementMetricAvailability.AVAILABLE
                        or overall.views.value <= 0
                        or overall.total_interactions.availability != EngagementMetricAvailability.AVAILABLE):
                    raise ValueError("Overall engagement rate requires positive views and complete interactions.")
                expected_rate = overall.total_interactions.value / overall.views.value * 100
                if not isclose(overall.engagement_rate_percent.value, expected_rate, rel_tol=1e-9, abs_tol=1e-9):
                    raise ValueError("Overall engagement rate must use summed metrics.")
        return self


class YouTubePolicyBlockedResult(BaseModel):
    """Persistable dashboard state only; never contains API-derived metrics."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    result_type: Literal["youtube_policy_blocked"] = "youtube_policy_blocked"
    source: Literal[CollectionSource.YOUTUBE] = CollectionSource.YOUTUBE
    analysis: AnalysisKind
    metadata: AnalysisResultMetadata

    @model_validator(mode="after")
    def require_blocked_without_samples(self) -> "YouTubePolicyBlockedResult":
        if self.metadata.status != AnalysisRunStatus.BLOCKED or self.metadata.sample_count != 0:
            raise ValueError("YouTube derived analyses must remain blocked without external approval.")
        expected_basis = {
            AnalysisKind.SENTIMENT: ContentBasis.YOUTUBE_COMMENT,
            AnalysisKind.MULTILINGUAL_SENTIMENT: ContentBasis.YOUTUBE_COMMENT,
            AnalysisKind.TOPIC: ContentBasis.YOUTUBE_COMMENT,
            AnalysisKind.ASPECT_SENTIMENT: ContentBasis.YOUTUBE_COMMENT,
            AnalysisKind.ENGAGEMENT: ContentBasis.YOUTUBE_VIDEO_STATISTICS,
        }
        if self.analysis == AnalysisKind.TREND:
            valid_basis = (
                ContentBasis.YOUTUBE_COMMENT,
                ContentBasis.YOUTUBE_VIDEO_STATISTICS,
                ContentBasis.YOUTUBE_COMMENT_AND_VIDEO_STATISTICS,
            )
            if self.metadata.content_basis not in valid_basis:
                raise ValueError("YouTube trend must identify a YouTube data basis.")
        elif self.metadata.content_basis != expected_basis[self.analysis]:
            raise ValueError("YouTube analysis and content basis do not match.")
        if AnalysisLimitation.YOUTUBE_POLICY_NOT_VERIFIED not in self.metadata.limitations:
            raise ValueError("Blocked YouTube result must state that policy approval is unverified.")
        return self


DashboardAnalysisResult = Annotated[
    NewsRssSentimentResult
    | NewsRssEngagementUnavailableResult
    | NewsRssTopicResult
    | NewsRssAspectSentimentResult
    | NewsRssCoverageResult
    | NewsRssTrendResult
    | YouTubeSentimentResult
    | YouTubeIndicSentimentResult
    | YouTubeTopicResult
    | YouTubeAspectSentimentResult
    | YouTubeEngagementResult
    | YouTubeTrendResult
    | YouTubePolicyBlockedResult,
    Field(discriminator="result_type"),
]
