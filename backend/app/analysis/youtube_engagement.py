"""Transparent subject-scoped aggregates over temporary YouTube video statistics."""

from __future__ import annotations

from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisLimitation,
    AnalysisResultMetadata,
    AnalysisRunStatus,
    EngagementMetricAvailability,
    EngagementMetricUnavailableReason,
    YouTubeEngagementAnalyzerInput,
    YouTubeEngagementMetricValue,
    YouTubeEngagementMetrics,
    YouTubeEngagementResult,
    YouTubeVideoEngagementAggregate,
)

METHOD = "per_video_engagement_rate_and_summed_overall_rate"
VERSION = "realitylens-youtube-engagement-v2"


class YouTubeVideoEngagementAnalyzer:
    """Calculate per-video rates and an overall rate from summed counts."""

    @staticmethod
    def _metric(value, unit, reason=EngagementMetricUnavailableReason.MISSING_SOURCE_METRIC):
        return YouTubeEngagementMetricValue(
            value=value,
            unit=unit,
            availability=(EngagementMetricAvailability.AVAILABLE if value is not None
                          else EngagementMetricAvailability.UNAVAILABLE),
            reason=None if value is not None else reason,
        )

    @classmethod
    def _metrics(cls, views, likes, comments, collected_comments=None, unavailable_reason=None):
        interactions = likes + comments if likes is not None and comments is not None else None
        if views is None:
            rate = None
            rate_reason = EngagementMetricUnavailableReason.MISSING_SOURCE_METRIC
        elif views == 0:
            rate = None
            rate_reason = EngagementMetricUnavailableReason.ZERO_VIEWS
        elif interactions is None:
            rate = None
            rate_reason = EngagementMetricUnavailableReason.MISSING_SOURCE_METRIC
        else:
            rate = interactions / views * 100
            rate_reason = EngagementMetricUnavailableReason.MISSING_SOURCE_METRIC
        return YouTubeEngagementMetrics(
            views=cls._metric(views, "count", unavailable_reason or EngagementMetricUnavailableReason.MISSING_SOURCE_METRIC),
            likes=cls._metric(likes, "count", unavailable_reason or EngagementMetricUnavailableReason.MISSING_SOURCE_METRIC),
            total_video_comments=cls._metric(comments, "count", unavailable_reason or EngagementMetricUnavailableReason.MISSING_SOURCE_METRIC),
            total_interactions=cls._metric(interactions, "count", unavailable_reason or EngagementMetricUnavailableReason.MISSING_SOURCE_METRIC),
            engagement_rate_percent=cls._metric(rate, "percent", rate_reason),
            collected_comments=cls._metric(
                collected_comments, "count",
                EngagementMetricUnavailableReason.COLLECTED_COMMENTS_NOT_PROVIDED,
            ),
        )

    def analyze(self, request: YouTubeEngagementAnalyzerInput) -> YouTubeEngagementResult:
        rows: list[YouTubeVideoEngagementAggregate] = []
        for ordinal, sample in enumerate(request.videos, start=1):
            views, likes, comments = sample.view_count, sample.like_count, sample.comment_count
            like_rate = 100 * likes / views if views and likes is not None else None
            comment_rate = 100 * comments / views if views and comments is not None else None
            interaction_rate = (
                100 * (likes + comments) / views
                if views and likes is not None and comments is not None
                else None
            )
            rows.append(YouTubeVideoEngagementAggregate(
                video_ordinal=ordinal,
                video_id=sample.video_id,
                retrieved_at=sample.retrieved_at,
                view_count=views,
                like_count=likes,
                comment_count=comments,
                collected_comment_count=sample.collected_comment_count,
                likes_per_100_views=like_rate,
                comments_per_100_views=comment_rate,
                interactions_per_100_views=interaction_rate,
                metrics=self._metrics(views, likes, comments, sample.collected_comment_count),
            ))

        records_seen = request.records_seen or len(request.videos)
        videos_with_any_metrics = sum(any(value is not None for value in (
            video.view_count, video.like_count, video.comment_count,
        )) for video in request.videos)
        zero_denominator = any(row.view_count == 0 for row in rows)
        missing = (records_seen > len(rows) or request.source_status.value != "success" or any(
            row.view_count is None or row.like_count is None or row.comment_count is None for row in rows
        ))
        has_metrics = videos_with_any_metrics > 0
        complete_source_set = records_seen == len(rows) and request.source_status.value == "success"
        if not has_metrics:
            status, coverage, method, version = (
                AnalysisRunStatus.UNAVAILABLE, AnalysisCoverage.UNAVAILABLE, None, None
            )
            limitations = [AnalysisLimitation.METRICS_NOT_PROVIDED_BY_SOURCE,
                           AnalysisLimitation.MISSING_SOURCE_METADATA]
        else:
            status = AnalysisRunStatus.PARTIAL if missing or zero_denominator else AnalysisRunStatus.SUCCESS
            coverage = AnalysisCoverage.PARTIAL if status == AnalysisRunStatus.PARTIAL else AnalysisCoverage.COMPLETE
            method, version = METHOD, VERSION
            limitations = [AnalysisLimitation.SAMPLED_DATA_NOT_POPULATION]
            if missing:
                limitations.append(AnalysisLimitation.MISSING_SOURCE_METADATA)
            if zero_denominator:
                limitations.append(AnalysisLimitation.ZERO_ENGAGEMENT_DENOMINATOR)

        def mean(field: str) -> float | None:
            values = [getattr(row, field) for row in rows if getattr(row, field) is not None]
            return sum(values) / len(values) if values else None

        def overall_sum(field: str):
            values = [getattr(row, field) for row in rows]
            if not rows or not complete_source_set or any(value is None for value in values):
                return None
            return sum(values)

        overall_metrics = self._metrics(
            overall_sum("view_count"), overall_sum("like_count"), overall_sum("comment_count"),
            (sum(video.collected_comment_count for video in rows)
             if rows and all(video.collected_comment_count is not None for video in rows) else None),
        )
        if not complete_source_set and rows:
            reason = EngagementMetricUnavailableReason.INCOMPLETE_VIDEO_METRICS
            collected = (sum(video.collected_comment_count for video in rows)
                         if all(video.collected_comment_count is not None for video in rows) else None)
            overall_metrics = self._metrics(None, None, None, collected, reason)
        elif not rows:
            reason = EngagementMetricUnavailableReason.NO_VIDEO_RECORDS
            overall_metrics = self._metrics(None, None, None, None, reason)

        return YouTubeEngagementResult(
            metadata=AnalysisResultMetadata(
                subject_index=request.scope.subject_index,
                subject_name=request.scope.subject_name,
                status=status,
                content_basis=request.content_basis,
                method=method,
                version=version,
                sample_count=videos_with_any_metrics,
                records_seen=records_seen,
                coverage=coverage,
                limitations=limitations,
            ),
            source_status=request.source_status,
            videos=rows,
            overall_metrics=overall_metrics,
            videos_with_views=sum(row.view_count is not None for row in rows),
            videos_with_likes=sum(row.like_count is not None for row in rows),
            videos_with_comments=sum(row.comment_count is not None for row in rows),
            mean_views=mean("view_count"),
            mean_likes=mean("like_count"),
            mean_comments=mean("comment_count"),
            mean_likes_per_100_views=mean("likes_per_100_views"),
            mean_comments_per_100_views=mean("comments_per_100_views"),
            mean_interactions_per_100_views=overall_metrics.engagement_rate_percent.value,
            videos_with_like_rate=sum(row.likes_per_100_views is not None for row in rows),
            videos_with_comment_rate=sum(row.comments_per_100_views is not None for row in rows),
            videos_with_interaction_rate=sum(row.interactions_per_100_views is not None for row in rows),
        )
