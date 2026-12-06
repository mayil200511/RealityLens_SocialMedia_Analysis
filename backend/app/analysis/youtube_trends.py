"""Deterministic, offline temporal aggregates for temporary YouTube records."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from statistics import fmean
from typing import Sequence

from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisLimitation,
    AnalysisResultMetadata,
    AnalysisRunStatus,
    AnalysisScope,
    ContentBasis,
    YouTubeSentimentResult,
    YouTubeTopicResult,
    YouTubeTrendPoint,
    YouTubeTrendResult,
    YouTubeTrendSeries,
)
from app.analysis.news_rss_sentiment import AnalysisCancelled
from app.collections.contracts import YouTubeVideoRecord, SourceOutcomeStatus
from threading import Event


class YouTubeTrendAnalyzer:
    """Aggregate publication and metric changes into UTC day or ISO-week buckets.

    Direction compares the arithmetic mean of the earlier half of populated
    buckets with the later half. Count/rate trends use a 15% relative threshold
    (zero-to-positive is increasing); sentiment shares use a 10 percentage
    point threshold. These are descriptive comparisons, not causal findings.
    """

    MIN_HISTORY_BUCKETS = 3
    MIN_HISTORY_VIDEOS = 5
    MAX_BUCKETS = 1000

    @staticmethod
    def _utc_day(value: datetime) -> date:
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Trend timestamps must be timezone-aware datetimes.")
        return value.astimezone(timezone.utc).date()

    @staticmethod
    def bucket_period(value: datetime, granularity: str) -> date:
        if granularity not in {"day", "week"}:
            raise ValueError("Trend granularity must be 'day' or 'week'.")
        normalized = YouTubeTrendAnalyzer._utc_day(value)
        return normalized if granularity == "day" else normalized - timedelta(days=normalized.weekday())

    @classmethod
    def plan(cls, timestamps: Sequence[datetime]) -> tuple[str, list[date]] | None:
        if not timestamps:
            return None
        days = [cls._utc_day(value) for value in timestamps]
        granularity = "day" if (max(days) - min(days)).days <= 31 else "week"
        start = cls.bucket_period(datetime.combine(min(days), time.min, tzinfo=timezone.utc), granularity)
        end = cls.bucket_period(datetime.combine(max(days), time.min, tzinfo=timezone.utc), granularity)
        step = timedelta(days=1 if granularity == "day" else 7)
        periods = []
        while start <= end and len(periods) <= cls.MAX_BUCKETS:
            periods.append(start)
            start += step
        if len(periods) > cls.MAX_BUCKETS:
            return None
        return granularity, periods

    def analyze(
        self,
        scope: AnalysisScope,
        videos: Sequence[YouTubeVideoRecord],
        *,
        records_seen: int,
        additional_dates: Sequence[datetime] = (),
        sentiment_by_bucket: dict[date, YouTubeSentimentResult] | None = None,
        topics_by_bucket: dict[date, YouTubeTopicResult] | None = None,
        topic_ids: Sequence[str] = (),
        engagement_authorized: bool,
        source_status: SourceOutcomeStatus,
        policy_restricted_component: bool = False,
        component_incomplete: bool = False,
        missing_additional_dates: int = 0,
        cancel_event: Event | None = None,
    ) -> YouTubeTrendResult:
        self._check_lease(cancel_event)
        dated_videos = [
            video for video in videos
            if video.published_at is not None and video.published_at.tzinfo is not None
            and video.published_at.utcoffset() is not None
        ]
        # These dates participate in the same bucket plan as video publication
        # dates. Reject naive values rather than letting host-local time shift
        # them into a different UTC day or week.
        for value in additional_dates:
            self._utc_day(value)
        missing_dates = len(videos) - len(dated_videos) + missing_additional_dates
        missing_statistics = sum(
            any(value is None for value in (video.view_count, video.like_count, video.comment_count))
            for video in videos
        )
        valid_dates = [video.published_at for video in dated_videos]
        if sentiment_by_bucket:
            valid_dates.extend(datetime.combine(day, time.min, tzinfo=timezone.utc) for day in sentiment_by_bucket)
        if topics_by_bucket:
            valid_dates.extend(datetime.combine(day, time.min, tzinfo=timezone.utc) for day in topics_by_bucket)
        valid_dates.extend(additional_dates)
        plan = self.plan(valid_dates)
        if plan is None:
            return self._unavailable(scope, records_seen, missing_dates, missing_statistics, small=True)
        granularity, periods = plan
        if len(periods) < self.MIN_HISTORY_BUCKETS or len(dated_videos) < self.MIN_HISTORY_VIDEOS:
            return self._unavailable(scope, records_seen, missing_dates, missing_statistics, small=True)

        publication_counts: Counter[date] = Counter(
            self.bucket_period(video.published_at, granularity) for video in dated_videos
        )
        series: list[YouTubeTrendSeries] = [self._series(
            "publication_video_count",
            [self._point(period, granularity, publication_counts[period], publication_counts[period]) for period in periods],
            include_empty=True,
        )]
        zero_denominators = sum(video.view_count == 0 for video in videos)
        if engagement_authorized:
            metrics = {
                "mean_views": lambda video: float(video.view_count) if video.view_count is not None else None,
                "mean_likes_per_100_views": lambda video: 100 * video.like_count / video.view_count if video.view_count and video.like_count is not None else None,
                "mean_comments_per_100_views": lambda video: 100 * video.comment_count / video.view_count if video.view_count and video.comment_count is not None else None,
                "mean_interactions_per_100_views": lambda video: 100 * (video.like_count + video.comment_count) / video.view_count if video.view_count and video.like_count is not None and video.comment_count is not None else None,
            }
            for metric, value_for_video in metrics.items():
                points = []
                for period in periods:
                    self._check_lease(cancel_event)
                    bucket = [video for video in dated_videos if self.bucket_period(video.published_at, granularity) == period]
                    values = [value for video in bucket if (value := value_for_video(video)) is not None]
                    if values:
                        points.append(self._point(period, granularity, len(values), fmean(values)))
                if points:
                    series.append(self._series(metric, points))

        sentiment_by_bucket = sentiment_by_bucket or {}
        for category in ("positive", "neutral", "negative"):
            points = []
            for period in periods:
                self._check_lease(cancel_event)
                result = sentiment_by_bucket.get(period)
                distribution = result.distribution if result is not None else None
                if distribution is not None:
                    count = getattr(distribution, f"{category}_count")
                    points.append(self._point(period, granularity, result.metadata.sample_count,
                                              count / result.metadata.sample_count if result.metadata.sample_count else 0))
            if points:
                series.append(self._series(f"sentiment_{category}_share", points, share=True))

        topics_by_bucket = topics_by_bucket or {}
        for topic_id in sorted(set(topic_ids)):
            points = []
            for period in periods:
                self._check_lease(cancel_event)
                result = topics_by_bucket.get(period)
                topic = next((item for item in result.topics if item.topic_id == topic_id), None) if result else None
                if result is not None:
                    points.append(self._point(period, granularity, result.metadata.sample_count,
                                              topic.sample_count if topic else 0))
            if points:
                series.append(self._series("topic_comment_count", points, topic_id=topic_id))

        missing = missing_dates > 0 or missing_statistics > 0 or zero_denominators > 0 or source_status == SourceOutcomeStatus.PARTIAL
        limitations = {AnalysisLimitation.SAMPLED_DATA_NOT_POPULATION, AnalysisLimitation.NO_CAUSAL_INFERENCE}
        if missing:
            limitations.add(AnalysisLimitation.MISSING_SOURCE_METADATA)
        if missing_dates:
            limitations.add(AnalysisLimitation.HISTORICAL_WINDOW_UNAVAILABLE)
        if zero_denominators:
            limitations.add(AnalysisLimitation.ZERO_ENGAGEMENT_DENOMINATOR)
        if policy_restricted_component:
            limitations.add(AnalysisLimitation.YOUTUBE_POLICY_NOT_VERIFIED)
            missing = True
        if component_incomplete:
            limitations.add(AnalysisLimitation.SOURCE_COVERAGE_INCOMPLETE)
            missing = True
        partial = missing or any(item.direction == "insufficient_history" for item in series)
        return YouTubeTrendResult(
            metadata=AnalysisResultMetadata(
                subject_index=scope.subject_index,
                subject_name=scope.subject_name,
                status=AnalysisRunStatus.PARTIAL if partial else AnalysisRunStatus.SUCCESS,
                content_basis=ContentBasis.YOUTUBE_COMMENT_AND_VIDEO_STATISTICS,
                method="youtube_utc_day_week_aggregate_trends",
                version="realitylens-youtube-trends-v1",
                sample_count=len(dated_videos),
                records_seen=records_seen,
                coverage=AnalysisCoverage.PARTIAL if partial else AnalysisCoverage.COMPLETE,
                limitations=sorted(limitations, key=lambda item: item.value),
            ),
            granularity=granularity,
            missing_date_count=missing_dates,
            missing_statistics_count=missing_statistics,
            series=series,
        )

    def _unavailable(self, scope, records_seen, missing_dates, missing_statistics, *, small=False):
        limitations = {AnalysisLimitation.HISTORICAL_WINDOW_UNAVAILABLE, AnalysisLimitation.NO_CAUSAL_INFERENCE}
        if small:
            limitations.add(AnalysisLimitation.SMALL_SAMPLE)
        if missing_dates:
            limitations.add(AnalysisLimitation.MISSING_SOURCE_METADATA)
        return YouTubeTrendResult(
            metadata=AnalysisResultMetadata(
                subject_index=scope.subject_index,
                subject_name=scope.subject_name,
                status=AnalysisRunStatus.UNAVAILABLE,
                content_basis=ContentBasis.YOUTUBE_COMMENT_AND_VIDEO_STATISTICS,
                sample_count=0,
                records_seen=records_seen,
                coverage=AnalysisCoverage.UNAVAILABLE,
                limitations=sorted(limitations, key=lambda item: item.value),
            ),
            granularity=None,
            missing_date_count=missing_dates,
            missing_statistics_count=missing_statistics,
            series=[],
        )

    @staticmethod
    def _point(period: date, granularity: str, sample_count: int, value: float) -> YouTubeTrendPoint:
        if granularity not in {"day", "week"}:
            raise ValueError("Trend granularity must be 'day' or 'week'.")
        if granularity == "week" and period.weekday() != 0:
            raise ValueError("Weekly trend periods must start on Monday.")
        start = datetime.combine(period, time.min, tzinfo=timezone.utc)
        return YouTubeTrendPoint(
            bucket_start=start,
            bucket_end=start + timedelta(days=1 if granularity == "day" else 7),
            sample_count=sample_count,
            value=float(value),
        )

    @classmethod
    def _series(cls, metric, points, *, share=False, topic_id=None, include_empty=False):
        populated = [point.value for point in points if point.sample_count or include_empty]
        if len(populated) < cls.MIN_HISTORY_BUCKETS:
            direction = "insufficient_history"
        else:
            middle = len(populated) // 2
            earlier, later_values = populated[:middle], populated[middle:]
            left, right = fmean(earlier), fmean(later_values)
            delta = right - left
            if share:
                direction = "increasing" if delta >= 0.10 else "decreasing" if delta <= -0.10 else "stable"
            elif left == 0 and right > 0:
                direction = "increasing"
            elif left > 0 and right >= left * 1.15:
                direction = "increasing"
            elif left > 0 and right <= left * 0.85:
                direction = "decreasing"
            else:
                direction = "stable"
        return YouTubeTrendSeries(metric=metric, topic_id=topic_id, direction=direction, points=points)

    @staticmethod
    def _check_lease(cancel_event: Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise AnalysisCancelled("Worker lease lost during YouTube trend analysis.")
