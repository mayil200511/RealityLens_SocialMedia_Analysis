"""Conservative, subject-scoped comparison of source-specific aggregates."""

from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from typing import Iterable

from app.analysis.comparison_contracts import (
    ComparisonMetricCoverage, ComparisonMetricKey, ComparisonMetricPoint,
    ComparisonReason, ComparisonStatus, CrossSourceMetricAssessment,
    SourceMetricValue, SubjectCrossSourceComparison,
)
from app.analysis.contracts import (
    AnalysisCoverage, AnalysisKind, AnalysisRunStatus, NewsRssCoverageResult,
    NewsRssAspectSentimentResult,
    NewsRssEngagementUnavailableResult, NewsRssSentimentResult,
    NewsRssTopicResult, NewsRssTrendResult, YouTubeEngagementResult,
    YouTubeAspectSentimentResult,
    YouTubePolicyBlockedResult, YouTubeSentimentResult, YouTubeTopicResult,
    YouTubeTrendResult,
)
from app.collections.contracts import CollectionSource


_SENTIMENT = {
    "positive": ComparisonMetricKey.POSITIVE_SENTIMENT_SHARE,
    "neutral": ComparisonMetricKey.NEUTRAL_SENTIMENT_SHARE,
    "negative": ComparisonMetricKey.NEGATIVE_SENTIMENT_SHARE,
}


def _coverage(result, sample_count=None):
    meta = result.metadata
    return ComparisonMetricCoverage(
        result_status=meta.status, coverage=meta.coverage,
        sample_count=meta.sample_count if sample_count is None else sample_count,
        records_seen=meta.records_seen, limitations=meta.limitations,
    )


class CrossSourceComparisonEngine:
    """Report only verified compatible pairs; source-native values stay separated."""

    def compare(
        self, results: Iterable[object], subjects=(), selected_analyses=None
    ) -> list[SubjectCrossSourceComparison]:
        rows_all = list(results)
        selected = set(selected_analyses) if selected_analyses is not None else {
            row.analysis for row in rows_all
            if getattr(row, "analysis", None) != AnalysisKind.COVERAGE
        }
        by_subject = defaultdict(list)
        for result in rows_all:
            meta = getattr(result, "metadata", None)
            if meta is not None:
                by_subject[meta.subject_index].append(result)
        names = {i: name for i, name in enumerate(subjects)}
        output = []
        for index in sorted(set(by_subject) | set(names)):
            rows = by_subject[index]
            subject_name = names.get(index) or (rows[0].metadata.subject_name if rows else f"subject_{index}")
            metrics = self._metrics(rows)
            assessments = self._assess(metrics, rows, selected)
            ready = any(item.status == ComparisonStatus.COMPARABLE for item in assessments)
            output.append(SubjectCrossSourceComparison(
                subject_index=index, subject_name=subject_name,
                source_metrics=metrics, assessments=assessments,
                comparison_ready=ready,
            ))
        return output

    def _metrics(self, rows):
        metrics = []
        for row in rows:
            source = row.source
            source_name = source.value
            meta = row.metadata
            window = meta.time_window

            def add(ref, analysis, definition, unit, denominator, population, value=None,
                    key=None, status=None, sample=None, records=None, points=None,
                    granularity=None):
                if status is None and meta.status in (
                    AnalysisRunStatus.UNAVAILABLE, AnalysisRunStatus.FAILED, AnalysisRunStatus.BLOCKED
                ):
                    status = meta.status
                cov = _coverage(row, sample)
                if status is not None:
                    cov = cov.model_copy(update={"result_status": status,
                        "coverage": AnalysisCoverage.UNAVAILABLE, "sample_count": 0})
                    value = None
                    points = []
                metrics.append(SourceMetricValue(
                    source=source, analysis=analysis, metric_ref=f"{source_name}:{ref}",
                    comparison_key=key, metric_definition=definition, unit=unit,
                    denominator=denominator, population=population, value=value,
                    window_start=window.start if window else None,
                    window_end=window.end if window else None, granularity=granularity,
                    points=points or [], coverage=cov,
                ))

            if isinstance(row, (NewsRssSentimentResult, YouTubeSentimentResult)):
                distribution = row.distribution
                for label, key in _SENTIMENT.items():
                    share = getattr(distribution, f"{label}_share") if distribution else None
                    add(f"sentiment:{label}_share", AnalysisKind.SENTIMENT,
                        f"Share of {meta.content_basis.value} samples classified {label} by source analyzer",
                        "share_0_to_1", f"{meta.content_basis.value}_analyzed_samples",
                        meta.content_basis.value, share, key,
                        status=meta.status if distribution is None else None)
            elif isinstance(row, (NewsRssTopicResult, YouTubeTopicResult)):
                for topic in row.topics:
                    add(f"topic:{topic.topic_id}:share", AnalysisKind.TOPIC,
                        "Source-specific topic sample share", "share_0_to_1",
                        f"{meta.content_basis.value}_analyzed_samples", meta.content_basis.value,
                        topic.sample_share, None, sample=topic.sample_count)
            elif isinstance(row, (NewsRssAspectSentimentResult, YouTubeAspectSentimentResult)):
                for aspect in row.aspects:
                    distribution = aspect.distribution
                    for label in _SENTIMENT:
                        add(f"aspect:{aspect.aspect_id}:sentiment:{label}_share",
                            AnalysisKind.ASPECT_SENTIMENT,
                            f"Source-specific {label} share for opaque aspect group",
                            "share_0_to_1", f"{meta.content_basis.value}_aspect_samples",
                            meta.content_basis.value,
                            getattr(distribution, f"{label}_share"),
                            sample=(distribution.positive_count + distribution.neutral_count + distribution.negative_count))
            elif isinstance(row, NewsRssEngagementUnavailableResult):
                add("engagement", AnalysisKind.ENGAGEMENT,
                    "RSS audience engagement is not provided by feed metadata", "unavailable",
                    "not_available", "rss_articles", key=ComparisonMetricKey.ENGAGEMENT_RATE,
                    status=AnalysisRunStatus.UNAVAILABLE)
            elif isinstance(row, NewsRssCoverageResult):
                pts = [ComparisonMetricPoint(bucket_start=datetime.combine(
                    item.period_start, time.min, tzinfo=timezone.utc),
                    bucket_end=datetime.combine(item.period_start, time.min, tzinfo=timezone.utc) + timedelta(days=1),
                    sample_count=item.article_count, value=item.article_count) for item in row.date_buckets]
                add("publication_activity:article_count:coverage", AnalysisKind.COVERAGE,
                    "RSS articles with publication dates per bucket", "article_count",
                    "dated_rss_articles", "rss_articles", row.dated_article_count,
                    points=pts,
                    granularity=row.date_granularity)
            elif isinstance(row, NewsRssTrendResult):
                for series in row.series:
                    points = [ComparisonMetricPoint(bucket_start=p.bucket_start, bucket_end=p.bucket_end,
                        sample_count=p.sample_count, value=p.value) for p in series.points]
                    if series.metric == "coverage_article_count":
                        add("publication_activity:article_count:trend", AnalysisKind.TREND,
                            "RSS articles per publication-time bucket", "article_count",
                            "dated_rss_articles", "rss_articles", None,
                            ComparisonMetricKey.PUBLICATION_ACTIVITY, points=points,
                            granularity=row.granularity)
                    else:
                        add(f"trend:{series.metric}:{series.topic_id or 'summary'}", AnalysisKind.TREND,
                            f"RSS source-specific {series.metric} trend", "source_defined_value",
                            "rss_samples_per_bucket", "rss_articles", None,
                            points=points, granularity=row.granularity)
            elif isinstance(row, YouTubeTrendResult):
                for series in row.series:
                    if series.metric == "publication_video_count":
                        points = [ComparisonMetricPoint(bucket_start=p.bucket_start, bucket_end=p.bucket_end,
                            sample_count=p.sample_count, value=p.value) for p in series.points]
                        add("publication_activity:video_count", AnalysisKind.TREND,
                            "YouTube videos per publication-time bucket", "video_count",
                            "published_youtube_videos", "youtube_videos", None,
                            ComparisonMetricKey.PUBLICATION_ACTIVITY, points=points,
                            granularity=row.granularity)
                    elif series.metric.startswith("sentiment_"):
                        points = [ComparisonMetricPoint(bucket_start=p.bucket_start, bucket_end=p.bucket_end,
                            sample_count=p.sample_count, value=p.value) for p in series.points]
                        add(f"trend:{series.metric}", AnalysisKind.TREND,
                            "Share of YouTube comment samples classified by sentiment over time",
                            "share_0_to_1", "youtube_comment_samples_per_bucket", "youtube_comments",
                            None, points=points, granularity=row.granularity)
                    else:
                        points = [ComparisonMetricPoint(bucket_start=p.bucket_start, bucket_end=p.bucket_end,
                            sample_count=p.sample_count, value=p.value) for p in series.points]
                        unit = "video_count" if series.metric.endswith("video_count") else "source_defined_value"
                        denominator = "dated_youtube_videos" if unit == "video_count" else "youtube_video_or_comment_metric_samples"
                        add(f"trend:{series.metric}:{series.topic_id or 'summary'}", AnalysisKind.TREND,
                            f"YouTube source-specific {series.metric} trend", unit,
                            denominator, "youtube_videos_or_comments", None,
                            points=points, granularity=row.granularity)
            elif isinstance(row, YouTubeEngagementResult):
                engagement_metrics = {
                    "mean_views": ("Average views per video", "views_per_video", "videos_with_views"),
                    "mean_likes": ("Average likes per video", "likes_per_video", "videos_with_likes"),
                    "mean_comments": ("Average comment count per video", "comments_per_video", "videos_with_comments"),
                    "mean_likes_per_100_views": ("Average likes per 100 views", "likes_per_100_views", "videos_with_like_rate"),
                    "mean_comments_per_100_views": ("Average comments per 100 views", "comments_per_100_views", "videos_with_comment_rate"),
                    "mean_interactions_per_100_views": ("Average likes plus comments per 100 views", "interactions_per_100_views", "videos_with_interaction_rate"),
                }
                for metric_name, (definition, unit, coverage_field) in engagement_metrics.items():
                    count = getattr(row, coverage_field)
                    add(f"engagement:{metric_name}", AnalysisKind.ENGAGEMENT,
                        definition, unit, f"videos_with_{metric_name.removeprefix('mean_')}",
                        "youtube_videos", getattr(row, metric_name), sample=count)
            elif isinstance(row, YouTubePolicyBlockedResult):
                if row.analysis == AnalysisKind.SENTIMENT:
                    for label, key in _SENTIMENT.items():
                        add(f"sentiment:{label}_share", AnalysisKind.SENTIMENT,
                            f"Share of {meta.content_basis.value} samples classified {label}",
                            "share_0_to_1", f"{meta.content_basis.value}_analyzed_samples",
                            meta.content_basis.value, key=key, status=AnalysisRunStatus.BLOCKED)
                elif row.analysis == AnalysisKind.ENGAGEMENT:
                    add("engagement", AnalysisKind.ENGAGEMENT,
                        "YouTube engagement derivation is blocked by policy approval",
                        "unavailable", "not_available", "youtube_videos",
                        key=ComparisonMetricKey.ENGAGEMENT_RATE,
                        status=AnalysisRunStatus.BLOCKED)
                elif row.analysis in (AnalysisKind.TOPIC, AnalysisKind.ASPECT_SENTIMENT):
                    add(f"{row.analysis.value}:groups", row.analysis,
                        "YouTube analysis is blocked by policy approval",
                        "unavailable", "not_available", "youtube_comments",
                        status=AnalysisRunStatus.BLOCKED)
                elif row.analysis == AnalysisKind.TREND:
                    add("publication_activity:trend", AnalysisKind.TREND,
                        "YouTube trend analysis is blocked by policy approval",
                        "unavailable", "not_available", "youtube_videos",
                        key=ComparisonMetricKey.PUBLICATION_ACTIVITY,
                        status=AnalysisRunStatus.BLOCKED)
        return metrics

    def _assess(self, metrics, rows, selected_analyses=None):
        assessments = []
        selected = set(selected_analyses) if selected_analyses is not None else {
            metric.analysis for metric in metrics if metric.analysis != AnalysisKind.COVERAGE
        }
        # Sentiment candidates are paired by semantic category, never by result ID.
        if AnalysisKind.SENTIMENT in selected:
            for key in _SENTIMENT.values():
                rss = next((m for m in metrics if m.source == CollectionSource.NEWS_RSS and m.comparison_key == key), None)
                yt = next((m for m in metrics if m.source == CollectionSource.YOUTUBE and m.comparison_key == key), None)
                assessments.append(self._pair(key, rss, yt))

        if AnalysisKind.ENGAGEMENT in selected:
            rss = next((r for r in rows if isinstance(r, NewsRssEngagementUnavailableResult)), None)
            yt = next((r for r in rows if isinstance(r, (YouTubeEngagementResult, YouTubePolicyBlockedResult))
                       and r.analysis == AnalysisKind.ENGAGEMENT), None)
            assessments.append(CrossSourceMetricAssessment(
                metric_key=ComparisonMetricKey.ENGAGEMENT_RATE,
                status=ComparisonStatus.UNAVAILABLE,
                reason=ComparisonReason.SOURCE_UNAVAILABLE if rss else ComparisonReason.SOURCE_RESULT_MISSING,
                rss_metric_ref="news_rss:engagement" if rss else None,
                youtube_metric_ref="youtube:engagement" if yt else None,
            ))

        if AnalysisKind.TREND in selected:
            rss_activity = next((m for m in metrics if m.source == CollectionSource.NEWS_RSS
                                 and m.analysis == AnalysisKind.TREND
                                 and m.comparison_key == ComparisonMetricKey.PUBLICATION_ACTIVITY), None)
            yt_activity = next((m for m in metrics if m.source == CollectionSource.YOUTUBE
                                and m.analysis == AnalysisKind.TREND
                                and m.comparison_key == ComparisonMetricKey.PUBLICATION_ACTIVITY), None)
            if rss_activity or yt_activity:
                readiness = self._pair(ComparisonMetricKey.PUBLICATION_ACTIVITY, rss_activity, yt_activity)
                if readiness.status in (ComparisonStatus.UNAVAILABLE, ComparisonStatus.INSUFFICIENT):
                    assessments.append(readiness)
                else:
                    assessments.append(CrossSourceMetricAssessment(
                        metric_key=ComparisonMetricKey.PUBLICATION_ACTIVITY,
                        status=ComparisonStatus.INCOMPATIBLE,
                        reason=ComparisonReason.ARTICLE_VIDEO_VOLUME,
                        rss_metric_ref=rss_activity.metric_ref if rss_activity else None,
                        youtube_metric_ref=yt_activity.metric_ref if yt_activity else None,
                    ))
            elif any(isinstance(r, NewsRssTrendResult) for r in rows) or any(
                isinstance(r, YouTubeTrendResult) for r in rows
            ):
                assessments.append(CrossSourceMetricAssessment(
                    metric_key=ComparisonMetricKey.PUBLICATION_ACTIVITY,
                    status=ComparisonStatus.UNAVAILABLE,
                    reason=ComparisonReason.SOURCE_RESULT_MISSING,
                ))

        if AnalysisKind.TOPIC in selected:
            rss = next((r for r in rows if isinstance(r, NewsRssTopicResult)), None)
            yt = next((r for r in rows if isinstance(r, YouTubeTopicResult)
                       or isinstance(r, YouTubePolicyBlockedResult)
                       and r.analysis == AnalysisKind.TOPIC), None)
            assessments.append(self._opaque_group_assessment(
                ComparisonMetricKey.TOPIC_CATEGORY_SHARE, rss, yt,
                "news_rss:topic_groups", "youtube:topic_groups",
                ComparisonReason.OPAQUE_TOPIC_IDS,
            ))

        if AnalysisKind.ASPECT_SENTIMENT in selected:
            rss = next((r for r in rows if isinstance(r, NewsRssAspectSentimentResult)), None)
            yt = next((r for r in rows if isinstance(r, YouTubeAspectSentimentResult)
                       or isinstance(r, YouTubePolicyBlockedResult)
                       and r.analysis == AnalysisKind.ASPECT_SENTIMENT), None)
            assessments.append(self._opaque_group_assessment(
                ComparisonMetricKey.ASPECT_SENTIMENT_SHARE, rss, yt,
                "news_rss:aspect_groups", "youtube:aspect_groups",
                ComparisonReason.OPAQUE_ASPECT_IDS,
            ))
        return assessments

    @staticmethod
    def _opaque_group_assessment(key, rss, yt, rss_ref, yt_ref, incompatible_reason):
        if rss is None or yt is None:
            return CrossSourceMetricAssessment(
                metric_key=key, status=ComparisonStatus.UNAVAILABLE,
                reason=ComparisonReason.SOURCE_RESULT_MISSING,
                rss_metric_ref=rss_ref if rss else None,
                youtube_metric_ref=yt_ref if yt else None,
            )
        for result in (rss, yt):
            if result.metadata.status in (
                AnalysisRunStatus.UNAVAILABLE, AnalysisRunStatus.FAILED, AnalysisRunStatus.BLOCKED
            ):
                return CrossSourceMetricAssessment(
                    metric_key=key, status=ComparisonStatus.UNAVAILABLE,
                    reason=ComparisonReason.SOURCE_UNAVAILABLE,
                    rss_metric_ref=rss_ref, youtube_metric_ref=yt_ref,
                )
        if any(result.metadata.status != AnalysisRunStatus.SUCCESS
               or result.metadata.coverage != AnalysisCoverage.COMPLETE for result in (rss, yt)):
            status, reason = ComparisonStatus.INSUFFICIENT, ComparisonReason.INCOMPLETE_COVERAGE
        elif min(rss.metadata.sample_count, yt.metadata.sample_count) < 5:
            status, reason = ComparisonStatus.INSUFFICIENT, ComparisonReason.SMALL_SAMPLE
        else:
            status, reason = ComparisonStatus.INCOMPATIBLE, incompatible_reason
        return CrossSourceMetricAssessment(
            metric_key=key, status=status, reason=reason,
            rss_metric_ref=rss_ref, youtube_metric_ref=yt_ref,
        )

    @staticmethod
    def _pair(key, rss, yt):
        if rss is None or yt is None:
            return CrossSourceMetricAssessment(metric_key=key, status=ComparisonStatus.UNAVAILABLE,
                reason=ComparisonReason.SOURCE_RESULT_MISSING,
                rss_metric_ref=rss.metric_ref if rss else None,
                youtube_metric_ref=yt.metric_ref if yt else None)
        if rss.coverage.result_status in (AnalysisRunStatus.UNAVAILABLE, AnalysisRunStatus.FAILED, AnalysisRunStatus.BLOCKED) or yt.coverage.result_status in (AnalysisRunStatus.UNAVAILABLE, AnalysisRunStatus.FAILED, AnalysisRunStatus.BLOCKED):
            return CrossSourceMetricAssessment(metric_key=key, status=ComparisonStatus.UNAVAILABLE,
                reason=ComparisonReason.SOURCE_UNAVAILABLE, rss_metric_ref=rss.metric_ref,
                youtube_metric_ref=yt.metric_ref)
        if (rss.coverage.result_status != AnalysisRunStatus.SUCCESS
                or yt.coverage.result_status != AnalysisRunStatus.SUCCESS
                or rss.coverage.coverage != AnalysisCoverage.COMPLETE
                or yt.coverage.coverage != AnalysisCoverage.COMPLETE):
            return CrossSourceMetricAssessment(metric_key=key, status=ComparisonStatus.INSUFFICIENT,
                reason=ComparisonReason.INCOMPLETE_COVERAGE, rss_metric_ref=rss.metric_ref,
                youtube_metric_ref=yt.metric_ref)
        if rss.coverage.sample_count < 5 or yt.coverage.sample_count < 5:
            return CrossSourceMetricAssessment(metric_key=key, status=ComparisonStatus.INSUFFICIENT,
                reason=ComparisonReason.SMALL_SAMPLE, rss_metric_ref=rss.metric_ref,
                youtube_metric_ref=yt.metric_ref)
        reason = (ComparisonReason.POPULATION_MISMATCH if rss.population != yt.population else
                  ComparisonReason.DENOMINATOR_MISMATCH if rss.denominator != yt.denominator else
                  ComparisonReason.DEFINITION_MISMATCH if rss.metric_definition != yt.metric_definition else
                  ComparisonReason.UNIT_MISMATCH if rss.unit != yt.unit else
                  ComparisonReason.WINDOW_MISMATCH if (rss.window_start, rss.window_end) != (yt.window_start, yt.window_end) else
                  ComparisonReason.GRANULARITY_MISMATCH if rss.granularity != yt.granularity else None)
        if reason is None and bool(rss.points) != bool(yt.points):
            reason = ComparisonReason.GRANULARITY_MISMATCH
        if reason is None and rss.points and [
            (p.bucket_start, p.bucket_end) for p in rss.points
        ] != [(p.bucket_start, p.bucket_end) for p in yt.points]:
            reason = ComparisonReason.WINDOW_MISMATCH
        if reason:
            return CrossSourceMetricAssessment(metric_key=key, status=ComparisonStatus.INCOMPATIBLE,
                reason=reason, rss_metric_ref=rss.metric_ref, youtube_metric_ref=yt.metric_ref)
        return CrossSourceMetricAssessment(metric_key=key, status=ComparisonStatus.COMPARABLE,
            reason=ComparisonReason.SIGNATURE_MATCH, rss_metric_ref=rss.metric_ref,
            youtube_metric_ref=yt.metric_ref, metric_definition=rss.metric_definition,
            unit=rss.unit, denominator=rss.denominator, window_start=rss.window_start,
            window_end=rss.window_end, granularity=rss.granularity,
            rss_value=rss.value, youtube_value=yt.value,
            rss_points=rss.points, youtube_points=yt.points)
