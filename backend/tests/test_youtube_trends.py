from datetime import datetime, timedelta, timezone

import pytest

from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisKind,
    AnalysisResultMetadata,
    AnalysisRunStatus,
    AnalysisScope,
    ContentBasis,
    SentimentDistribution,
    TopicValue,
    YouTubeApprovalStatus,
    YouTubeDerivedMetricsPolicyGate,
    YouTubeExternalApprovalEvidence,
    YouTubePolicyUse,
    YouTubeSentimentResult,
    YouTubeTopicResult,
    YouTubeTrendPoint,
    YouTubeTrendResult,
    YouTubeTrendSeries,
)
from app.analysis.youtube_trends import YouTubeTrendAnalyzer
from app.collections.contracts import CollectionSource, SourceOutcome, SourceOutcomeStatus, YouTubeVideoRecord
from app.core.config import Settings, generate_auth_secret
from app.schemas.analysis_results import AnalysisJobResult
from app.worker.processor import CollectionAnalysisProcessor
from app.worker.service import AnalysisWorker

UTC = timezone.utc
START = datetime(2026, 1, 1, tzinfo=UTC)


def scope():
    return AnalysisScope(subject_index=0, subject_name="Samsung")


def video(index, day, *, views=1000, likes=10, comments=2):
    published = START + timedelta(days=day) if day is not None else None
    return YouTubeVideoRecord(
        video_id=f"synthetic-video-{index}",
        title=f"Samsung smartphone review model {index}",
        description=None,
        published_at=published,
        view_count=views,
        like_count=likes,
        comment_count=comments,
        canonical_url=f"https://youtube.test/watch?v=synthetic-video-{index}",
        retrieved_at=START + timedelta(days=20),
    )


def six_dated_videos():
    return [
        video(0, 0, likes=10), video(1, 0, likes=10),
        video(2, 1, likes=20), video(3, 1, likes=20),
        video(4, 2, likes=40), video(5, 2, likes=40),
    ]


def test_publication_and_engagement_trends_use_daily_buckets_and_separate_series():
    result = YouTubeTrendAnalyzer().analyze(
        scope(), six_dated_videos(), records_seen=6,
        engagement_authorized=True, source_status=SourceOutcomeStatus.SUCCESS,
    )
    assert result.metadata.status == AnalysisRunStatus.SUCCESS
    assert result.granularity == "day"
    by_metric = {series.metric: series for series in result.series}
    assert [point.value for point in by_metric["publication_video_count"].points] == [2, 2, 2]
    rates = by_metric["mean_likes_per_100_views"]
    assert [point.value for point in rates.points] == [1, 2, 4]
    assert rates.direction == "increasing"
    assert by_metric["mean_comments_per_100_views"].points[0].value == 0.2
    assert result.interpretation_note == "Temporal association only; no causal inference."
    serialized = result.model_dump_json()
    assert "synthetic-video" not in serialized


def test_weekly_buckets_missing_dates_and_statistics_are_explicit():
    videos = [video(i, day) for i, day in enumerate((0, 10, 20, 30, 40, None))]
    videos[1] = video(1, 10, views=None, likes=None, comments=None)
    result = YouTubeTrendAnalyzer().analyze(
        scope(), videos, records_seen=len(videos),
        engagement_authorized=True, source_status=SourceOutcomeStatus.SUCCESS,
    )
    assert result.granularity == "week"
    assert result.metadata.status == AnalysisRunStatus.PARTIAL
    assert result.missing_date_count == 1
    assert result.missing_statistics_count == 1
    assert result.metadata.sample_count == 5
    assert "historical_window_unavailable" in {item.value for item in result.metadata.limitations}


def test_bucket_boundaries_normalize_offsets_to_utc_and_weeks_start_monday():
    analyzer = YouTubeTrendAnalyzer()
    # Sunday 23:30 at UTC-2 is already Monday in UTC.
    sunday_local = datetime(2026, 1, 4, 23, 30, tzinfo=timezone(timedelta(hours=-2)))
    assert analyzer.bucket_period(sunday_local, "day").isoformat() == "2026-01-05"
    assert analyzer.bucket_period(sunday_local, "week").isoformat() == "2026-01-05"
    sunday_utc = datetime(2026, 1, 4, 23, 30, tzinfo=UTC)
    assert analyzer.bucket_period(sunday_utc, "week").isoformat() == "2025-12-29"


def test_bucket_planning_rejects_naive_dates_and_unknown_granularity():
    with pytest.raises(ValueError, match="timezone-aware"):
        YouTubeTrendAnalyzer.plan([datetime(2026, 1, 1)])
    with pytest.raises(ValueError, match="granularity"):
        YouTubeTrendAnalyzer.bucket_period(START, "month")


def test_weekly_result_contract_rejects_non_monday_bucket_anchor():
    points = [
        YouTubeTrendPoint(
            bucket_start=datetime(2026, 1, 7, tzinfo=UTC) + timedelta(days=7 * index),
            bucket_end=datetime(2026, 1, 14, tzinfo=UTC) + timedelta(days=7 * index),
            sample_count=1, value=1,
        )
        for index in range(3)
    ]
    series = YouTubeTrendSeries(
        metric="publication_video_count", direction="insufficient_history", points=points
    )
    meta = AnalysisResultMetadata(
        subject_index=0, subject_name="Samsung", status=AnalysisRunStatus.PARTIAL,
        content_basis=ContentBasis.YOUTUBE_COMMENT_AND_VIDEO_STATISTICS,
        method="synthetic", version="test",
        sample_count=3, records_seen=3, coverage=AnalysisCoverage.PARTIAL,
    )
    with pytest.raises(ValueError, match="Monday UTC"):
        YouTubeTrendResult(metadata=meta, granularity="week", series=[series])


def test_missing_metric_buckets_are_omitted_instead_of_filled_with_zero():
    videos = [video(i, day) for i, day in enumerate((0, 0, 4, 4, 6, 6))]
    videos[2] = video(2, 4, views=None, likes=None, comments=None)
    videos[3] = video(3, 4, views=None, likes=None, comments=None)
    result = YouTubeTrendAnalyzer().analyze(
        scope(), videos, records_seen=len(videos), engagement_authorized=True,
        source_status=SourceOutcomeStatus.SUCCESS,
    )
    by_metric = {item.metric: item for item in result.series}
    publication = by_metric["publication_video_count"].points
    assert len(publication) == 7
    assert publication[2].value == 0
    views = by_metric["mean_views"].points
    assert [point.bucket_start.date().day for point in views] == [1, 7]
    assert all(point.value > 0 for point in views)


def test_insufficient_history_is_unavailable_instead_of_a_directional_claim():
    result = YouTubeTrendAnalyzer().analyze(
        scope(), [video(i, day) for i, day in enumerate((0, 1, 2, 3))],
        records_seen=4, engagement_authorized=True,
        source_status=SourceOutcomeStatus.SUCCESS,
    )
    assert result.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert result.series == []
    assert result.granularity is None
    assert result.missing_statistics_count == 0


def test_insufficient_history_counts_only_videos_with_missing_statistics():
    videos = [video(i, i) for i in range(4)]
    videos[1] = video(1, 1, views=None)
    result = YouTubeTrendAnalyzer().analyze(
        scope(), videos, records_seen=4,
        engagement_authorized=False, source_status=SourceOutcomeStatus.SUCCESS,
    )

    assert result.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert result.missing_statistics_count == 1


def test_sentiment_and_topic_series_are_separate_optional_inputs():
    analyzer = YouTubeTrendAnalyzer()
    topic_id = "topic_0123456789abcdef"
    sentiments = {}
    topics = {}
    for period in range(3):
        day = START.date() + timedelta(days=period)
        sentiments[day] = YouTubeSentimentResult(
            metadata=AnalysisResultMetadata(
                subject_index=0, subject_name="Samsung", status=AnalysisRunStatus.SUCCESS,
                content_basis=ContentBasis.YOUTUBE_COMMENT, method="synthetic", version="test",
                sample_count=5, records_seen=5, coverage=AnalysisCoverage.COMPLETE,
            ),
            distribution=SentimentDistribution(
                positive_count=period + 1, neutral_count=4 - period, negative_count=0,
                positive_share=(period + 1) / 5, neutral_share=(4 - period) / 5, negative_share=0,
            ),
        )
        topics[day] = YouTubeTopicResult(
            metadata=AnalysisResultMetadata(
                subject_index=0, subject_name="Samsung", status=AnalysisRunStatus.SUCCESS,
                content_basis=ContentBasis.YOUTUBE_COMMENT, method="synthetic", version="test",
                sample_count=5, records_seen=5, coverage=AnalysisCoverage.COMPLETE,
            ),
            topics=[TopicValue(topic_id=topic_id, sample_count=5, sample_share=1.0)],
        )
    result = analyzer.analyze(
        scope(), six_dated_videos(), records_seen=21,
        sentiment_by_bucket=sentiments, topics_by_bucket=topics, topic_ids=[topic_id],
        engagement_authorized=False, source_status=SourceOutcomeStatus.SUCCESS,
    )
    metrics = {item.metric for item in result.series}
    assert "sentiment_positive_share" in metrics
    assert "topic_comment_count" in metrics
    assert "mean_views" not in metrics
    assert all(item.topic_id == topic_id for item in result.series if item.metric == "topic_comment_count")


class FakeCollector:
    def __init__(self, outcome):
        self.outcome = outcome

    def collect(self, _snapshot):
        return self.outcome


class NeverCalledTrendAnalyzer:
    calls = 0

    def analyze(self, *_args, **_kwargs):
        self.calls += 1
        raise AssertionError("Trend analyzer must not run without approval.")


def processor_snapshot():
    return {
        "configuration_version": 1,
        "interpretation": {
            "original_query": "Compare Samsung and Apple iPhone smartphones",
            "intent": "comparison",
            "subjects": [
                {"name": "Samsung", "subject_type": "company_or_brand", "context": "Samsung smartphone", "aspects": []},
                {"name": "Apple iPhone", "subject_type": "product", "context": "Apple iPhone smartphone", "aspects": []},
            ],
            "comparison_relationships": [
                {"first_subject": "Samsung", "second_subject": "Apple iPhone", "relationship": "compared_with"}
            ],
            "interpretation_version": "6.1",
        },
        "sources": {"youtube_required": True, "news_rss_required": True, "wikipedia_background_context": False},
        "youtube_sampling": {"max_relevant_videos": 5, "comments_per_video": 100, "max_target_comments": 500},
        "analyses": {"sentiment_enabled": True, "engagement_enabled": True, "optional_analyses": ["trend_analysis"]},
    }


def processor(*, evidence=None, gate=None, analyzer=None):
    settings = Settings(_env_file=None, auth_secret_key=generate_auth_secret(), collection_max_source_retries=0)
    videos = [video(i, day, likes=(i + 1) * 10) for i, day in enumerate((0, 0, 1, 1, 2))]
    youtube = FakeCollector(SourceOutcome(CollectionSource.YOUTUBE, SourceOutcomeStatus.SUCCESS, tuple(videos)))
    rss = FakeCollector(SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.UNAVAILABLE))
    return CollectionAnalysisProcessor(
        settings, youtube, rss, youtube_approval_evidence=evidence,
        youtube_policy_gate=gate, youtube_trend_analyzer=analyzer,
    )


def test_trend_is_blocked_without_approval_and_does_not_invoke_analyzer():
    analyzer = NeverCalledTrendAnalyzer()
    result = processor(analyzer=analyzer).process(
        type("Job", (), {"configuration_snapshot": processor_snapshot(), "lease_lost": None})()
    )
    trend_results = [item for item in result.analysis_results
                     if item.analysis == AnalysisKind.TREND and item.source == CollectionSource.YOUTUBE]
    assert len(trend_results) == 2
    assert all(item.result_type == "youtube_policy_blocked" for item in trend_results)
    assert analyzer.calls == 0


def test_trend_only_approval_excludes_unauthorized_sentiment_topic_and_engagement():
    class Verifier:
        def verify(self, _evidence):
            return True

    now = datetime.now(UTC)
    evidence = YouTubeExternalApprovalEvidence(
        authority="youtube_api_services", case_reference="synthetic-trend-case",
        client_id="test-client", project_id="test-project", status=YouTubeApprovalStatus.APPROVED,
        permitted_uses=frozenset({YouTubePolicyUse.TREND, YouTubePolicyUse.CROSS_CHANNEL_AGGREGATION}),
        signed_evidence="synthetic-test-only-evidence-does-not-grant-real-access-123456",
        valid_from=now - timedelta(days=1), expires_at=now + timedelta(days=1),
    )
    gate = YouTubeDerivedMetricsPolicyGate(Verifier(), client_id="test-client", project_id="test-project")
    snapshot = processor_snapshot()
    # Five synthetic records are scoped to Samsung; Apple has no dated video sample.
    result = processor(evidence=evidence, gate=gate).process(
        type("Job", (), {"configuration_snapshot": snapshot, "lease_lost": None})()
    )
    samsung = next(item for item in result.analysis_results
                   if item.result_type == "youtube_trend" and item.metadata.subject_index == 0)
    assert samsung.series, samsung.model_dump()
    metrics = {series.metric for series in samsung.series}
    assert "publication_video_count" in metrics
    assert not any(metric.startswith("sentiment_") for metric in metrics)
    assert "topic_comment_count" not in metrics
    assert "mean_views" not in metrics
    assert "youtube_policy_not_verified" in {item.value for item in samsung.metadata.limitations}
    result_data = AnalysisJobResult(analysis_results=[samsung])
    settings = Settings(_env_file=None, auth_secret_key=generate_auth_secret())
    AnalysisWorker(
        None, settings, youtube_policy_gate=gate, youtube_approval_evidence=evidence
    )._verify_youtube_result_persistence(result_data)
