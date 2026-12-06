"""Allowlisted projection from persisted analysis results to summary evidence."""

from app.analysis.comparison_contracts import ComparisonStatus
from app.analysis.contracts import (
    AnalysisRunStatus, NewsRssAspectSentimentResult, NewsRssSentimentResult,
    NewsRssTopicResult, NewsRssTrendResult, YouTubeAspectSentimentResult,
    YouTubeEngagementResult, YouTubeSentimentResult, YouTubeTopicResult,
    YouTubeTrendResult,
)
from app.schemas.analysis_results import AnalysisJobResult
from app.summaries.contracts import SummaryAssessment, SummaryEvidence, SummaryMetric, SummarySubject


def build_summary_evidence(result: AnalysisJobResult) -> SummaryEvidence:
    """Project validated aggregates only; omit source text, raw IDs and author data."""
    by_subject: dict[int, list[SummaryMetric]] = {}
    labels: dict[int, str] = {}

    def add(row, name: str, value, unit: str, sample_count: int | None = None):
        meta = row.metadata
        labels[meta.subject_index] = meta.subject_name
        availability = (
            "unavailable" if value is None or meta.status in (
                AnalysisRunStatus.UNAVAILABLE, AnalysisRunStatus.FAILED, AnalysisRunStatus.BLOCKED
            ) else "partial" if meta.status == AnalysisRunStatus.PARTIAL else "available"
        )
        by_subject.setdefault(meta.subject_index, []).append(SummaryMetric(
            source=row.source.value, name=name,
            value=value if availability != "unavailable" else None,
            unit=unit, sample_count=sample_count if sample_count is not None else meta.sample_count,
            availability=availability,
        ))

    for row in result.analysis_results:
        if isinstance(row, (NewsRssSentimentResult, YouTubeSentimentResult)):
            distribution = row.distribution
            for name in ("positive_share", "neutral_share", "negative_share"):
                add(row, f"sentiment_{name}", getattr(distribution, name) if distribution else None,
                    "share_0_to_1")
        elif isinstance(row, YouTubeEngagementResult):
            for name in (
                "mean_views", "mean_likes", "mean_comments", "mean_likes_per_100_views",
                "mean_comments_per_100_views", "mean_interactions_per_100_views",
            ):
                add(row, name, getattr(row, name), "source_metric")
        elif isinstance(row, (NewsRssTopicResult, YouTubeTopicResult)):
            add(row, "topic_group_count", len(row.topics), "groups")
            add(row, "topic_samples", sum(item.sample_count for item in row.topics), "samples")
        elif isinstance(row, (NewsRssAspectSentimentResult, YouTubeAspectSentimentResult)):
            add(row, "aspect_group_count", len(row.aspects), "groups")
            add(row, "aspect_samples", sum(
                item.distribution.positive_count + item.distribution.neutral_count + item.distribution.negative_count
                for item in row.aspects
            ), "samples")
        elif isinstance(row, (NewsRssTrendResult, YouTubeTrendResult)):
            points = [point for series in row.series for point in series.points]
            add(row, "trend_observed_bucket_count", len(points), "buckets")

    subjects = []
    for index in sorted(set(labels) | {item.subject_index for item in result.source_comparisons}):
        comparison = next((item for item in result.source_comparisons if item.subject_index == index), None)
        assessments = []
        if comparison:
            for item in comparison.assessments:
                comparable = item.status == ComparisonStatus.COMPARABLE
                assessments.append(SummaryAssessment(
                    metric=item.metric_key.value, status=item.status.value, reason=item.reason.value,
                    rss_value=item.rss_value if comparable else None,
                    youtube_value=item.youtube_value if comparable else None,
                ))
        subjects.append(SummarySubject(
            subject_index=index, label=labels.get(index, f"Subject {index + 1}"),
            metrics=by_subject.get(index, []), assessments=assessments,
        ))
    return SummaryEvidence(subjects=subjects)
