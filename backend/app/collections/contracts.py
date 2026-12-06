"""Typed process-memory contracts for future source collectors."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Generic, TypeVar


class CollectionSource(StrEnum):
    YOUTUBE = "youtube"
    NEWS_RSS = "news_rss"
    WIKIPEDIA = "wikipedia"


class SourceOutcomeStatus(StrEnum):
    SUCCESS = "success"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"


class SafeSourceErrorCode(StrEnum):
    AUTH_REQUIRED = "auth_required"
    INVALID_API_KEY = "invalid_api_key"
    QUOTA_EXHAUSTED = "quota_exhausted"
    QUOTA_BUDGET_UNAVAILABLE = "quota_budget_unavailable"
    PAGINATION_LIMIT_REACHED = "pagination_limit_reached"
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    NETWORK_ERROR = "network_error"
    ACCESS_DENIED = "access_denied"
    INVALID_RESPONSE = "invalid_response"
    INVALID_FEED = "invalid_feed"
    CONTENT_UNAVAILABLE = "content_unavailable"
    NO_MATCHING_FEED = "no_matching_feed"
    POLICY_BLOCKED = "policy_blocked"
    RESPONSE_TOO_LARGE = "response_too_large"
    LEASE_LOST = "lease_lost"
    COMMENTS_DISABLED = "comments_disabled"
    UNKNOWN_SOURCE_ERROR = "unknown_source_error"


@dataclass(frozen=True, slots=True)
class YouTubeDerivedMetricsApproval:
    """Legacy internal confirmation is not evidence of YouTube permission."""

    confirmed: bool = False
    approval_reference: str | None = None

    def require_approved(self) -> None:
        # Retain this contract for compatibility, but never let an internal
        # bool/reference enable derived metrics. Use the external verifier
        # interface in app.analysis.contracts after formal permission exists.
        raise PermissionError("youtube_derived_metrics_policy_blocked")


@dataclass(frozen=True, slots=True)
class YouTubeVideoRecord:
    """Temporary public video metadata; never attach this to ORM/result models."""

    video_id: str
    title: str
    description: str | None
    published_at: datetime | None
    view_count: int | None
    like_count: int | None
    comment_count: int | None
    canonical_url: str
    retrieved_at: datetime


@dataclass(frozen=True, slots=True)
class YouTubeCommentRecord:
    """Temporary comment text and metadata; omit author identity by default."""

    comment_id: str
    video_id: str
    text: str
    published_at: datetime | None
    updated_at: datetime | None
    like_count: int | None
    retrieved_at: datetime


@dataclass(frozen=True, slots=True)
class NewsRssArticleRecord:
    """Temporary feed record; full text is optional and rights-gated."""

    feed_url: str
    article_url: str | None
    guid: str | None
    publisher: str | None
    title: str | None
    description: str | None
    published_at: datetime | None
    retrieved_at: datetime
    full_text: str | None = None
    full_text_rights_reference: str | None = None

    def __post_init__(self) -> None:
        if self.full_text and not self.full_text_rights_reference:
            raise ValueError("Full article text requires a documented rights reference.")


@dataclass(frozen=True, slots=True)
class WikipediaContextRecord:
    """Temporary background material; never part of opinion samples."""

    page_title: str
    page_url: str
    revision_id: int | None
    revision_at: datetime | None
    text: str
    license_url: str | None
    retrieved_at: datetime


RecordT = TypeVar("RecordT")


@dataclass(frozen=True, slots=True)
class SourceOutcome(Generic[RecordT]):
    source: CollectionSource
    status: SourceOutcomeStatus
    records: tuple[RecordT, ...] = ()
    error_codes: tuple[SafeSourceErrorCode, ...] = ()

    def __post_init__(self) -> None:
        if any(not isinstance(code, SafeSourceErrorCode) for code in self.error_codes):
            raise TypeError("Source outcomes accept only enumerated safe error codes.")
        if self.status in (SourceOutcomeStatus.UNAVAILABLE, SourceOutcomeStatus.FAILED) and self.records:
            raise ValueError("Unavailable or failed outcomes cannot include usable records; use partial.")


@dataclass(frozen=True, slots=True)
class YouTubeSamplingLimits:
    """Hard per-subject ceilings plus bounded job-wide comment quota."""

    subjects: int = 5
    videos: int = 5  # per confirmed subject
    comments_per_video: int = 100
    total_comments: int = 500

    def validate(self, *, videos: int, comments_per_video: int, total_comments: int, subjects: int = 1) -> None:
        if not 1 <= subjects <= self.subjects:
            raise ValueError("YouTube collection supports at most five confirmed subjects.")
        if not 1 <= videos <= self.videos:
            raise ValueError("Per-subject video sampling exceeds the collection policy limit.")
        if not 1 <= comments_per_video <= self.comments_per_video:
            raise ValueError("Per-video comment sampling exceeds the collection policy limit.")
        if not 1 <= total_comments <= self.total_comments:
            raise ValueError("Total comment sampling exceeds the collection policy limit.")
        if total_comments > min(self.total_comments, subjects * videos * comments_per_video):
            raise ValueError("Total comments cannot exceed the bounded subject sampling product.")

