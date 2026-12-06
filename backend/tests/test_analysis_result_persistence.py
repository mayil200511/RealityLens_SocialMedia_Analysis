"""Focused result JSON persistence tests using the disposable SQLite fixture."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select

from auth_test_support import attach_auth_session
from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisExclusionCount,
    AnalysisExclusionReason,
    AnalysisKind,
    AnalysisLimitation,
    AnalysisResultMetadata,
    AnalysisRunStatus,
    AnalysisScope,
    ContentBasis,
    NewsRssAspectSentimentResult,
    NewsRssCoverageDateBucket,
    NewsRssCoverageResult,
    NewsRssEngagementUnavailableResult,
    NewsRssPublisherCoverage,
    NewsRssSentimentResult,
    NewsRssTopicResult,
    NewsRssTrendResult,
    NewsRssTrendSeries,
    NewsRssTrendSeriesPoint,
    SentimentDistribution,
    SentimentChartCategory,
    SentimentChartDistribution,
    YouTubeCommentProcessingSummary,
    YouTubeSentimentVideoSummary,
    TopicValue,
    YouTubeCommentSentimentTrace,
    SentimentClassProbabilities,
    YouTubeSentimentProcessingStatus,
    YouTubeSentimentResult,
    YouTubeTopicResult,
    YouTubeTopicValue,
    YouTubeEngagementAnalyzerInput,
    YouTubeVideoStatisticsSample,
)
from app.collections.contracts import CollectionSource
from app.db.models.analysis_job import AnalysisJob
from app.db.models.analysis_result import AnalysisResult
from app.db.models.user import User
from app.repositories.analysis_jobs import AnalysisJobRepository
from app.schemas.analysis_results import AnalysisJobResult
from app.analysis.youtube_engagement import YouTubeVideoEngagementAnalyzer


NOW = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
SENTINEL_TITLE = "SENTINEL RAW ARTICLE TITLE MUST NOT BE PERSISTED"
SENTINEL_SUMMARY = "SENTINEL RAW ARTICLE SUMMARY MUST NOT BE PERSISTED"


def _metadata(
    *,
    analysis: AnalysisKind,
    status: AnalysisRunStatus,
    basis: ContentBasis,
    sample_count: int,
    records_seen: int,
    limitations: list[AnalysisLimitation],
) -> AnalysisResultMetadata:
    available = status in (AnalysisRunStatus.SUCCESS, AnalysisRunStatus.PARTIAL)
    return AnalysisResultMetadata(
        subject_index=0,
        subject_name="SpaceX",
        time_window=None,
        status=status,
        content_basis=basis,
        method=f"test_{analysis.value}" if available else None,
        version="persistence-test-v1" if available else None,
        sample_count=sample_count,
        records_seen=records_seen,
        coverage=(
            AnalysisCoverage.COMPLETE if status == AnalysisRunStatus.SUCCESS
            else AnalysisCoverage.PARTIAL if status == AnalysisRunStatus.PARTIAL
            else AnalysisCoverage.UNAVAILABLE
        ),
        limitations=limitations,
    )


def _all_rss_results() -> AnalysisJobResult:
    sampled_summary_limitations = [
        AnalysisLimitation.SAMPLED_DATA_NOT_POPULATION,
        AnalysisLimitation.SUMMARY_ONLY,
    ]
    sentiment = NewsRssSentimentResult(
        metadata=_metadata(
            analysis=AnalysisKind.SENTIMENT,
            status=AnalysisRunStatus.SUCCESS,
            basis=ContentBasis.NEWS_RSS_SUMMARY,
            sample_count=3,
            records_seen=3,
            limitations=sampled_summary_limitations,
        ),
        distribution=SentimentDistribution(
            positive_count=2, neutral_count=0, negative_count=1,
            positive_share=2 / 3, neutral_share=0, negative_share=1 / 3,
        ),
    )
    engagement = NewsRssEngagementUnavailableResult(
        metadata=_metadata(
            analysis=AnalysisKind.ENGAGEMENT,
            status=AnalysisRunStatus.UNAVAILABLE,
            basis=ContentBasis.NONE,
            sample_count=0,
            records_seen=0,
            limitations=[AnalysisLimitation.METRICS_NOT_PROVIDED_BY_SOURCE],
        ),
    )
    topic = NewsRssTopicResult(
        metadata=_metadata(
            analysis=AnalysisKind.TOPIC,
            status=AnalysisRunStatus.SUCCESS,
            basis=ContentBasis.NEWS_RSS_SUMMARY,
            sample_count=3,
            records_seen=3,
            limitations=sampled_summary_limitations,
        ),
        topics=[TopicValue(topic_id="topic_0123456789abcdef", sample_count=3, sample_share=1.0)],
    )
    aspect = NewsRssAspectSentimentResult(
        metadata=_metadata(
            analysis=AnalysisKind.ASPECT_SENTIMENT,
            status=AnalysisRunStatus.UNAVAILABLE,
            basis=ContentBasis.NEWS_RSS_SUMMARY,
            sample_count=0,
            records_seen=3,
            limitations=[AnalysisLimitation.SUMMARY_ONLY],
        ),
        aspects=[],
    )
    coverage = NewsRssCoverageResult(
        metadata=_metadata(
            analysis=AnalysisKind.COVERAGE,
            status=AnalysisRunStatus.SUCCESS,
            basis=ContentBasis.NEWS_RSS_METADATA,
            sample_count=3,
            records_seen=3,
            limitations=[],
        ),
        publishers=[NewsRssPublisherCoverage(
            publisher_id="publisher_0123456789abcdef",
            publisher_name="Example Publisher",
            article_count=3,
            article_share=1.0,
            rank=1,
        )],
        dated_article_count=3,
        missing_publisher_count=0,
        missing_timestamp_count=0,
        duplicate_count=0,
        empty_count=0,
        irrelevant_count=0,
        date_granularity="day",
        date_buckets=[
            NewsRssCoverageDateBucket(period_start=NOW.date() + timedelta(days=offset), article_count=1)
            for offset in range(3)
        ],
    )
    trend = NewsRssTrendResult(
        metadata=_metadata(
            analysis=AnalysisKind.TREND,
            status=AnalysisRunStatus.SUCCESS,
            basis=ContentBasis.NEWS_RSS_SUMMARY_METADATA,
            sample_count=3,
            records_seen=3,
            limitations=[AnalysisLimitation.SAMPLED_DATA_NOT_POPULATION],
        ),
        granularity="day",
        series=[NewsRssTrendSeries(
            metric="coverage_article_count",
            direction="stable",
            points=[
                NewsRssTrendSeriesPoint(
                    bucket_start=datetime.combine(NOW.date() + timedelta(days=offset), datetime.min.time(), tzinfo=timezone.utc),
                    bucket_end=datetime.combine(NOW.date() + timedelta(days=offset + 1), datetime.min.time(), tzinfo=timezone.utc),
                    sample_count=1,
                    article_count=1,
                    value=1.0,
                )
                for offset in range(3)
            ],
        )],
    )
    return AnalysisJobResult(analysis_results=[sentiment, engagement, topic, aspect, coverage, trend])


def test_repository_persists_and_round_trips_all_six_rss_result_types(auth_context):
    # These strings represent transient source fields and must not enter result_json.
    sentinel_source_record = {"title": SENTINEL_TITLE, "description": SENTINEL_SUMMARY}
    job_result = _all_rss_results()
    expected = {
        item.result_type: (
            item.metadata.status,
            item.metadata.coverage,
            item.metadata.limitations,
            item.metadata.sample_count,
        )
        for item in job_result.analysis_results
    }
    lease_token = str(uuid4())

    with auth_context["sessions"]() as session:
        user = User(
            name="Persistence Test",
            email="rss-persistence-test@example.com",
            password_hash="unused-test-hash",
            is_verified=True,
        )
        session.add(user)
        session.flush()
        job = AnalysisJob(
            user_id=user.id,
            query="SpaceX RSS persistence test",
            confirmed_query="SpaceX RSS persistence test",
            status="running",
            attempt_count=1,
            lease_token=lease_token,
            started_at=NOW,
            heartbeat_at=NOW,
            source_config={"selected_sources": ["news_rss"]},
            technique_config={},
        )
        session.add(job)
        session.commit()
        job_id = job.id

    with auth_context["sessions"]() as session:
        completed = AnalysisJobRepository(session).complete(
            job_id,
            lease_token,
            stale_after_seconds=300,
            result_data=job_result.model_dump(mode="json"),
            now=NOW,
        )
        assert completed is True

    with auth_context["sessions"]() as session:
        saved = session.scalar(select(AnalysisResult).where(AnalysisResult.job_id == job_id))
        assert saved is not None
        persisted_json = saved.result_json
        serialized = str(persisted_json)
        assert SENTINEL_TITLE not in serialized
        assert SENTINEL_SUMMARY not in serialized
        assert sentinel_source_record["title"] not in serialized
        assert sentinel_source_record["description"] not in serialized

    restored = AnalysisJobResult.model_validate(persisted_json)
    assert [item.result_type for item in restored.analysis_results] == [
        "news_rss_sentiment",
        "news_rss_engagement_unavailable",
        "news_rss_topic",
        "news_rss_aspect_sentiment",
        "news_rss_coverage",
        "news_rss_trend",
    ]
    for item in restored.analysis_results:
        assert (
            item.metadata.status,
            item.metadata.coverage,
            item.metadata.limitations,
            item.metadata.sample_count,
        ) == expected[item.result_type]

    restored_by_type = {item.result_type: item for item in restored.analysis_results}
    unavailable_engagement = restored_by_type["news_rss_engagement_unavailable"]
    assert unavailable_engagement.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert unavailable_engagement.metadata.coverage == AnalysisCoverage.UNAVAILABLE
    assert unavailable_engagement.metadata.sample_count == 0
    assert unavailable_engagement.unavailable_reason == "rss_feeds_do_not_provide_audience_engagement_metrics"
    assert not any(hasattr(unavailable_engagement, name) for name in ("likes", "comments", "views"))

    unavailable_aspect = restored_by_type["news_rss_aspect_sentiment"]
    assert unavailable_aspect.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert unavailable_aspect.metadata.coverage == AnalysisCoverage.UNAVAILABLE
    assert unavailable_aspect.metadata.sample_count == 0
    assert unavailable_aspect.aspects == []


def test_repository_round_trips_indic_comment_level_results(auth_context):
    sentiment = YouTubeSentimentResult(
        metadata=_metadata(
            analysis=AnalysisKind.SENTIMENT, status=AnalysisRunStatus.PARTIAL,
            basis=ContentBasis.YOUTUBE_COMMENT, sample_count=1, records_seen=2,
            limitations=[AnalysisLimitation.SMALL_SAMPLE, AnalysisLimitation.SOURCE_COVERAGE_INCOMPLETE],
        ),
        distribution=SentimentDistribution(
            positive_count=1, neutral_count=0, negative_count=0,
            positive_share=1.0, neutral_share=0.0, negative_share=0.0,
        ),
        exclusions=[AnalysisExclusionCount(reason=AnalysisExclusionReason.RELEVANCE_UNCERTAIN, count=1)],
        comment_results=[
            YouTubeCommentSentimentTrace(
                comment_id="comment-public-id", video_id="video-public-id", subject_index=0,
                label="positive",
                probabilities=SentimentClassProbabilities(positive=0.8, negative=0.1, neutral=0.1),
                model="cbx-indic-sentiment-classifier-36M", version="v0.1",
                status=YouTubeSentimentProcessingStatus.SCORED,
                relevance_status="DIRECT", relevance_reason="confirmed_subject_match",
            ),
            YouTubeCommentSentimentTrace(
                comment_id="review-public-id", video_id="video-public-id", subject_index=0,
                model="cbx-indic-sentiment-classifier-36M", version="v0.1",
                status=YouTubeSentimentProcessingStatus.UNCERTAIN,
                reason=AnalysisExclusionReason.RELEVANCE_UNCERTAIN,
                relevance_status="UNCERTAIN", relevance_reason="no_confirmed_subject_evidence",
            ),
        ],
        chart_distribution=SentimentChartDistribution(denominator=1, categories=[
            SentimentChartCategory(label="positive", count=1, percentage=100),
            SentimentChartCategory(label="negative", count=0, percentage=0),
            SentimentChartCategory(label="neutral", count=0, percentage=0),
        ]),
        per_video=[YouTubeSentimentVideoSummary(video_id="video-public-id", distribution=
            SentimentChartDistribution(denominator=1, categories=[
                SentimentChartCategory(label="positive", count=1, percentage=100),
                SentimentChartCategory(label="negative", count=0, percentage=0),
                SentimentChartCategory(label="neutral", count=0, percentage=0),
            ]))],
        processing_summary=YouTubeCommentProcessingSummary(
            records_seen=2, scored_count=1, uncertain_count=1, unscored_count=0,
            relevance_counts={"direct": 1, "contextual": 0, "uncertain": 1, "irrelevant": 0},
            exclusion_counts=[AnalysisExclusionCount(reason=AnalysisExclusionReason.RELEVANCE_UNCERTAIN, count=1)],
        ),
    )
    job_result = AnalysisJobResult(analysis_results=[sentiment])
    lease_token = str(uuid4())
    with auth_context["sessions"]() as session:
        user = User(
            name="Indic Sentiment Persistence Test", email="indic-result-test@example.com",
            password_hash="unused-test-hash", is_verified=True,
        )
        session.add(user)
        session.flush()
        job = AnalysisJob(
            user_id=user.id, query="Indic sentiment persistence test",
            confirmed_query="Indic sentiment persistence test", status="running", attempt_count=1,
            lease_token=lease_token, started_at=NOW, heartbeat_at=NOW,
            source_config={"selected_sources": ["youtube"]}, technique_config={},
        )
        session.add(job)
        session.commit()
        job_id = job.id
    with auth_context["sessions"]() as session:
        assert AnalysisJobRepository(session).complete(
            job_id, lease_token, stale_after_seconds=300,
            result_data=job_result.model_dump(mode="json"), now=NOW,
        ) is True
    with auth_context["sessions"]() as session:
        saved = session.scalar(select(AnalysisResult).where(AnalysisResult.job_id == job_id))
        assert saved is not None
        persisted = saved.result_json
    restored = AnalysisJobResult.model_validate(persisted)
    result = restored.analysis_results[0]
    assert isinstance(result, YouTubeSentimentResult)
    assert result.metadata.status == AnalysisRunStatus.PARTIAL
    assert result.metadata.sample_count == 1
    assert result.exclusions[0].reason == AnalysisExclusionReason.RELEVANCE_UNCERTAIN
    assert [(item.comment_id, item.video_id, item.status) for item in result.comment_results] == [
        ("comment-public-id", "video-public-id", YouTubeSentimentProcessingStatus.SCORED),
        ("review-public-id", "video-public-id", YouTubeSentimentProcessingStatus.UNCERTAIN),
    ]
    assert result.comment_results[0].probabilities.positive == 0.8
    assert result.chart_distribution.denominator == 1
    assert result.per_video[0].distribution.categories[0].count == 1
    assert result.processing_summary.relevance_counts["uncertain"] == 1
    assert result.comment_results[0].relevance_status == "DIRECT"
    assert "original comment text" not in str(persisted)


def test_repository_round_trips_chart_ready_youtube_engagement(auth_context):
    result = YouTubeVideoEngagementAnalyzer().analyze(YouTubeEngagementAnalyzerInput(
        scope=AnalysisScope(subject_index=0, subject_name="SpaceX"),
        videos=[
            YouTubeVideoStatisticsSample(
                video_id="engagement-video-1", view_count=100, like_count=10,
                comment_count=5, retrieved_at=NOW,
            ),
            YouTubeVideoStatisticsSample(
                video_id="engagement-video-2", view_count=900, like_count=90,
                comment_count=15, retrieved_at=NOW,
            ),
        ],
    ))
    lease_token = str(uuid4())
    with auth_context["sessions"]() as session:
        user = User(
            name="Engagement Persistence Test", email="engagement-result-test@example.com",
            password_hash="unused-test-hash", is_verified=True,
        )
        session.add(user)
        session.flush()
        job = AnalysisJob(
            user_id=user.id, query="YouTube engagement persistence test",
            confirmed_query="YouTube engagement persistence test", status="running", attempt_count=1,
            lease_token=lease_token, started_at=NOW, heartbeat_at=NOW,
            source_config={"selected_sources": ["youtube"]}, technique_config={},
        )
        session.add(job)
        session.commit()
        job_id = job.id
    with auth_context["sessions"]() as session:
        assert AnalysisJobRepository(session).complete(
            job_id, lease_token, stale_after_seconds=300,
            result_data=AnalysisJobResult(analysis_results=[result]).model_dump(mode="json"), now=NOW,
        ) is True
    with auth_context["sessions"]() as session:
        saved = session.scalar(select(AnalysisResult).where(AnalysisResult.job_id == job_id))
        assert saved is not None
        restored = AnalysisJobResult.model_validate(saved.result_json)
    engagement = restored.analysis_results[0]
    assert engagement.overall_metrics.views.value == 1000
    assert engagement.overall_metrics.total_interactions.value == 120
    assert engagement.overall_metrics.engagement_rate_percent.value == 12
    assert [item.video_id for item in engagement.videos] == ["engagement-video-1", "engagement-video-2"]


def test_repository_round_trips_readable_youtube_topics_and_unassigned_comments(auth_context):
    topic = YouTubeTopicResult(
        metadata=_metadata(
            analysis=AnalysisKind.TOPIC, status=AnalysisRunStatus.PARTIAL,
            basis=ContentBasis.YOUTUBE_COMMENT, sample_count=3, records_seen=3,
            limitations=[AnalysisLimitation.SMALL_SAMPLE, AnalysisLimitation.LANGUAGE_OR_MODEL_LIMITATIONS],
        ),
        topics=[YouTubeTopicValue(
            topic_id="topic_0123456789abcdef", label="Battery Life",
            sample_count=2, sample_share=2 / 3,
            comment_ids=["public-comment-1", "public-comment-2"],
        )],
        unassigned_count=1,
        unassigned_comment_ids=["public-comment-3"],
    )
    lease_token = str(uuid4())
    with auth_context["sessions"]() as session:
        user = User(
            name="YouTube Topic Persistence Test", email="youtube-topic-result-test@example.com",
            password_hash="unused-test-hash", is_verified=True,
        )
        session.add(user)
        session.flush()
        job = AnalysisJob(
            user_id=user.id, query="YouTube topic persistence test",
            confirmed_query="YouTube topic persistence test", status="running", attempt_count=1,
            lease_token=lease_token, started_at=NOW, heartbeat_at=NOW,
            source_config={"selected_sources": ["youtube"]}, technique_config={},
        )
        session.add(job)
        session.commit()
        job_id = job.id
    with auth_context["sessions"]() as session:
        assert AnalysisJobRepository(session).complete(
            job_id, lease_token, stale_after_seconds=300,
            result_data=AnalysisJobResult(analysis_results=[topic]).model_dump(mode="json"), now=NOW,
        ) is True
    with auth_context["sessions"]() as session:
        saved = session.scalar(select(AnalysisResult).where(AnalysisResult.job_id == job_id))
        assert saved is not None
        restored = AnalysisJobResult.model_validate(saved.result_json)
    result = restored.analysis_results[0]
    assert isinstance(result, YouTubeTopicResult)
    assert result.topics[0].label == "Battery Life"
    assert result.topics[0].sample_count == 2
    assert result.topics[0].comment_ids == ["public-comment-1", "public-comment-2"]
    assert result.unassigned_count == 1
    assert result.unassigned_comment_ids == ["public-comment-3"]


def test_analysis_result_api_returns_all_six_persisted_rss_result_types(auth_context):
    sentinel_source_record = {"title": SENTINEL_TITLE, "description": SENTINEL_SUMMARY}
    job_result = _all_rss_results()
    expected = {
        item.result_type: (
            item.metadata.status.value,
            item.metadata.coverage.value,
            [limitation.value for limitation in item.metadata.limitations],
            item.metadata.sample_count,
        )
        for item in job_result.analysis_results
    }
    lease_token = str(uuid4())

    with auth_context["sessions"]() as session:
        user = User(
            name="RSS API Persistence Test",
            email="rss-result-api-test@example.com",
            password_hash="unused-test-hash",
            is_verified=True,
        )
        session.add(user)
        session.flush()
        headers = {
            "Authorization": f"Bearer {attach_auth_session(session, auth_context['settings'], user.id)}"
        }
        job = AnalysisJob(
            user_id=user.id,
            query="SpaceX RSS API result test",
            confirmed_query="SpaceX RSS API result test",
            status="running",
            attempt_count=1,
            lease_token=lease_token,
            started_at=NOW,
            heartbeat_at=NOW,
            source_config={"selected_sources": ["news_rss"]},
            technique_config={},
        )
        session.add(job)
        session.commit()
        job_id = job.id

    with auth_context["sessions"]() as session:
        assert AnalysisJobRepository(session).complete(
            job_id,
            lease_token,
            stale_after_seconds=300,
            result_data=job_result.model_dump(mode="json"),
            now=NOW,
        ) is True

    response = auth_context["client"].get(
        f"/api/v1/analyses/{job_id}/result",
        headers=headers,
    )
    assert response.status_code == 200, response.text
    result_data = response.json()["data"]["result_data"]
    rows = result_data["analysis_results"]
    assert [item["result_type"] for item in rows] == [
        "news_rss_sentiment",
        "news_rss_engagement_unavailable",
        "news_rss_topic",
        "news_rss_aspect_sentiment",
        "news_rss_coverage",
        "news_rss_trend",
    ]
    for item in rows:
        metadata = item["metadata"]
        assert (
            metadata["status"],
            metadata["coverage"],
            metadata["limitations"],
            metadata["sample_count"],
        ) == expected[item["result_type"]]

    by_type = {item["result_type"]: item for item in rows}
    engagement = by_type["news_rss_engagement_unavailable"]
    assert engagement["metadata"]["status"] == "unavailable"
    assert engagement["metadata"]["coverage"] == "unavailable"
    assert engagement["metadata"]["sample_count"] == 0
    assert engagement["unavailable_reason"] == "rss_feeds_do_not_provide_audience_engagement_metrics"
    assert not any(key in engagement for key in ("likes", "comments", "views"))

    aspect = by_type["news_rss_aspect_sentiment"]
    assert aspect["metadata"]["status"] == "unavailable"
    assert aspect["metadata"]["coverage"] == "unavailable"
    assert aspect["metadata"]["sample_count"] == 0
    assert aspect["aspects"] == []

    serialized = response.text
    assert SENTINEL_TITLE not in serialized
    assert SENTINEL_SUMMARY not in serialized
    assert sentinel_source_record["title"] not in serialized
    assert sentinel_source_record["description"] not in serialized


def test_analysis_result_api_returns_chart_ready_youtube_results(auth_context):
    sentiment = YouTubeSentimentResult(
        metadata=_metadata(
            analysis=AnalysisKind.SENTIMENT, status=AnalysisRunStatus.PARTIAL,
            basis=ContentBasis.YOUTUBE_COMMENT, sample_count=1, records_seen=2,
            limitations=[AnalysisLimitation.SMALL_SAMPLE],
        ),
        distribution=SentimentDistribution(
            positive_count=1, negative_count=0, neutral_count=0,
            positive_share=1.0, negative_share=0.0, neutral_share=0.0,
        ),
        chart_distribution=SentimentChartDistribution(denominator=1, categories=[
            SentimentChartCategory(label="positive", count=1, percentage=100),
            SentimentChartCategory(label="negative", count=0, percentage=0),
            SentimentChartCategory(label="neutral", count=0, percentage=0),
        ]),
        comment_results=[YouTubeCommentSentimentTrace(
            comment_id="api-comment-id", video_id="api-video-id", subject_index=0,
            label="positive", probabilities=SentimentClassProbabilities(
                positive=0.9, negative=0.05, neutral=0.05,
            ), model="cbx-indic-sentiment-classifier-36M", version="v0.1",
            status=YouTubeSentimentProcessingStatus.SCORED,
            relevance_status="DIRECT", relevance_reason="confirmed_subject_match",
        )],
        per_video=[YouTubeSentimentVideoSummary(video_id="api-video-id", distribution=
            SentimentChartDistribution(denominator=1, categories=[
                SentimentChartCategory(label="positive", count=1, percentage=100),
                SentimentChartCategory(label="negative", count=0, percentage=0),
                SentimentChartCategory(label="neutral", count=0, percentage=0),
            ]))],
        processing_summary=YouTubeCommentProcessingSummary(
            records_seen=2, scored_count=1, uncertain_count=0, excluded_count=1,
            unsupported_count=0, failed_count=0, unscored_count=0,
            relevance_counts={"direct": 1, "contextual": 0, "uncertain": 0, "irrelevant": 1},
        ),
    )
    engagement = YouTubeVideoEngagementAnalyzer().analyze(YouTubeEngagementAnalyzerInput(
        scope=AnalysisScope(subject_index=0, subject_name="SpaceX"),
        videos=[YouTubeVideoStatisticsSample(
            video_id="api-video-id", view_count=200, like_count=20, comment_count=10,
            collected_comment_count=4, retrieved_at=NOW,
        )],
    ))
    topic = YouTubeTopicResult(
        metadata=_metadata(
            analysis=AnalysisKind.TOPIC, status=AnalysisRunStatus.PARTIAL,
            basis=ContentBasis.YOUTUBE_COMMENT, sample_count=2, records_seen=3,
            limitations=[AnalysisLimitation.SMALL_SAMPLE],
        ),
        topics=[YouTubeTopicValue(
            topic_id="topic_abcdef0123456789", label="Launch Reliability", sample_count=2,
            sample_share=1.0, comment_ids=["api-comment-id", "api-comment-id-2"],
        )],
        unassigned_count=0,
    )
    job_result = AnalysisJobResult(analysis_results=[sentiment, engagement, topic])
    lease_token = str(uuid4())
    with auth_context["sessions"]() as session:
        user = User(
            name="YouTube Dashboard API Test", email="youtube-dashboard-api@example.com",
            password_hash="unused-test-hash", is_verified=True,
        )
        session.add(user)
        session.flush()
        headers = {"Authorization": f"Bearer {attach_auth_session(session, auth_context['settings'], user.id)}"}
        job = AnalysisJob(
            user_id=user.id, query="YouTube dashboard result test", confirmed_query="YouTube dashboard result test",
            status="running", attempt_count=1, lease_token=lease_token, started_at=NOW, heartbeat_at=NOW,
            source_config={"selected_sources": ["youtube"]}, technique_config={},
        )
        session.add(job)
        session.commit()
        job_id = job.id
    with auth_context["sessions"]() as session:
        assert AnalysisJobRepository(session).complete(
            job_id, lease_token, stale_after_seconds=300,
            result_data=job_result.model_dump(mode="json"), now=NOW,
        ) is True

    response = auth_context["client"].get(f"/api/v1/analyses/{job_id}/result", headers=headers)
    assert response.status_code == 200, response.text
    rows = response.json()["data"]["result_data"]["analysis_results"]
    by_type = {row["result_type"]: row for row in rows}
    assert set(by_type) == {"youtube_sentiment", "youtube_engagement", "youtube_topic"}
    assert by_type["youtube_sentiment"]["chart_distribution"]["denominator"] == 1
    assert by_type["youtube_sentiment"]["comment_results"][0]["relevance_status"] == "DIRECT"
    assert by_type["youtube_sentiment"]["processing_summary"]["excluded_count"] == 1
    assert by_type["youtube_engagement"]["overall_metrics"]["engagement_rate_percent"]["value"] == 15
    assert by_type["youtube_engagement"]["overall_metrics"]["collected_comments"]["value"] == 4
    assert by_type["youtube_topic"]["topics"][0]["label"] == "Launch Reliability"
    assert "raw comment text" not in response.text


def test_mysore_local_dataset_results_round_trip_through_owner_scoped_api(auth_context):
    artifact = (Path(__file__).resolve().parents[1] / "temp" / "pipeline" / "datasets"
                / "youtube_mysore_palace_dashboard_validation" / "analysis_job_result.json")
    raw_result = json.loads(artifact.read_text(encoding="utf-8"))
    job_result = AnalysisJobResult.model_validate(raw_result)
    expected = {
        item.result_type: (item.metadata.status.value, item.metadata.coverage.value,
                           item.metadata.sample_count, item.metadata.records_seen)
        for item in job_result.analysis_results
    }
    lease_token = str(uuid4())
    with auth_context["sessions"]() as session:
        user = User(
            name="Mysore Dataset API Test", email="mysore-dashboard-api@example.com",
            password_hash="unused-test-hash", is_verified=True,
        )
        session.add(user)
        session.flush()
        headers = {"Authorization": f"Bearer {attach_auth_session(session, auth_context['settings'], user.id)}"}
        job = AnalysisJob(
            user_id=user.id, query="Mysore Palace dashboard local dataset",
            confirmed_query="Mysore Palace dashboard local dataset", status="running", attempt_count=1,
            lease_token=lease_token, started_at=NOW, heartbeat_at=NOW,
            source_config={"selected_sources": ["youtube"]}, technique_config={},
        )
        session.add(job)
        session.commit()
        job_id = job.id
    with auth_context["sessions"]() as session:
        assert AnalysisJobRepository(session).complete(
            job_id, lease_token, stale_after_seconds=300,
            result_data=job_result.model_dump(mode="json"), now=NOW,
        ) is True
    response = auth_context["client"].get(f"/api/v1/analyses/{job_id}/result", headers=headers)
    assert response.status_code == 200, response.text
    def contains_source_text_field(value):
        if isinstance(value, dict):
            return any(key.casefold() in {"text", "original_text", "comment_text"}
                       or contains_source_text_field(item) for key, item in value.items())
        if isinstance(value, list):
            return any(contains_source_text_field(item) for item in value)
        return False

    assert not contains_source_text_field(response.json()["data"]["result_data"])
    api_result = AnalysisJobResult.model_validate(response.json()["data"]["result_data"])
    assert {item.result_type for item in api_result.analysis_results} == set(expected)
    for item in api_result.analysis_results:
        assert (item.metadata.status.value, item.metadata.coverage.value,
                item.metadata.sample_count, item.metadata.records_seen) == expected[item.result_type]
    sentiment = next(item for item in api_result.analysis_results if item.result_type == "youtube_sentiment")
    assert sentiment.metadata.method == "indic_36m_three_class"
    assert sentiment.comment_results and sentiment.per_video and sentiment.processing_summary
    assert sentiment.processing_summary.records_seen == sentiment.metadata.records_seen
    engagement = next(item for item in api_result.analysis_results if item.result_type == "youtube_engagement")
    assert engagement.overall_metrics.engagement_rate_percent.value is not None
    topic = next(item for item in api_result.analysis_results if item.result_type == "youtube_topic")
    assert topic.topics and all(item.label and item.comment_ids for item in topic.topics)
