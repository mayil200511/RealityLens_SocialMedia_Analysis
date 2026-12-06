"""Contract tests; no source collector or network integration is exercised."""

import pytest
from pydantic import ValidationError
from datetime import datetime, timezone

from app.collections.contracts import (
    CollectionSource,
    NewsRssArticleRecord,
    SafeSourceErrorCode,
    SourceOutcome,
    SourceOutcomeStatus,
    YouTubeDerivedMetricsApproval,
    YouTubeSamplingLimits,
)
from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisResultMetadata,
    AnalysisRunStatus,
    ContentBasis,
    NewsRssSentimentResult,
    YouTubeSentimentResult,
)
from app.schemas.analysis_results import AnalysisJobResult


def test_strict_youtube_sampling_limits_accept_max_and_reject_overage() -> None:
    limits = YouTubeSamplingLimits()
    limits.validate(videos=5, comments_per_video=100, total_comments=500)
    limits.validate(videos=5, comments_per_video=100, total_comments=500, subjects=5)
    with pytest.raises(ValueError):
        limits.validate(videos=6, comments_per_video=100, total_comments=500)
    with pytest.raises(ValueError):
        limits.validate(videos=5, comments_per_video=101, total_comments=500)
    with pytest.raises(ValueError):
        limits.validate(videos=5, comments_per_video=100, total_comments=501)
    with pytest.raises(ValueError, match="five confirmed subjects"):
        limits.validate(videos=5, comments_per_video=100, total_comments=500, subjects=6)


def test_source_outcome_uses_only_safe_codes_and_keeps_sources_separate() -> None:
    outcome = SourceOutcome(
        source=CollectionSource.YOUTUBE,
        status=SourceOutcomeStatus.PARTIAL,
        error_codes=(SafeSourceErrorCode.RATE_LIMITED,),
    )
    assert outcome.status == SourceOutcomeStatus.PARTIAL
    assert outcome.error_codes == (SafeSourceErrorCode.RATE_LIMITED,)
    with pytest.raises(TypeError):
        SourceOutcome(
            source=CollectionSource.NEWS_RSS,
            status=SourceOutcomeStatus.FAILED,
            error_codes=("unexpected raw provider message",),  # type: ignore[arg-type]
        )


def test_internal_youtube_derived_metrics_confirmation_never_grants_permission() -> None:
    with pytest.raises(PermissionError, match="youtube_derived_metrics_policy_blocked"):
        YouTubeDerivedMetricsApproval().require_approved()
    with pytest.raises(PermissionError):
        YouTubeDerivedMetricsApproval(confirmed=True).require_approved()
    with pytest.raises(PermissionError, match="youtube_derived_metrics_policy_blocked"):
        YouTubeDerivedMetricsApproval(
            confirmed=True, approval_reference="approved policy amendment"
        ).require_approved()


def test_full_rss_article_text_requires_rights_reference() -> None:
    with pytest.raises(ValueError, match="rights reference"):
        NewsRssArticleRecord(
            feed_url="https://publisher.example/feed",
            article_url="https://publisher.example/story",
            guid="story-1",
            publisher="Publisher",
            title="Example",
            description=None,
            published_at=None,
            retrieved_at=datetime.now(timezone.utc),
            full_text="full text",
        )


@pytest.mark.parametrize(
    "payload",
    [
        {"simulated": True, "comment_text": "private raw comment"},
        {"simulated": True, "article_text": "copyrighted full text"},
        {
            "simulated": True,
            "source_outcomes": {
                "news_rss": {"status": "success", "raw_body": "raw article"}
            },
        },
    ],
)
def test_persisted_result_rejects_raw_external_text_fields(payload: dict) -> None:
    with pytest.raises(ValidationError):
        AnalysisJobResult.model_validate(payload)


def test_result_schema_keeps_wikipedia_out_of_opinion_summaries() -> None:
    with pytest.raises(ValidationError):
        AnalysisJobResult.model_validate(
            {
                "analysis_summaries": [
                    {
                        "source": "wikipedia",
                        "analysis": "sentiment_analysis",
                        "subject": "Samsung",
                        "sample_count": 1,
                        "positive_count": 1,
                    }
                ]
            }
        )


def test_result_schema_keeps_youtube_and_rss_outcomes_separate() -> None:
    result = AnalysisJobResult.model_validate(
        {
            "source_outcomes": {
                "youtube": {"status": "partial", "records_seen": 12, "records_used": 10},
                "news_rss": {"status": "success", "records_seen": 8, "records_used": 8},
            }
        }
    )
    assert result.source_outcomes[CollectionSource.YOUTUBE].records_used == 10
    assert result.source_outcomes[CollectionSource.NEWS_RSS].records_used == 8


def test_cross_source_results_remain_tagged_and_never_claim_comparison_readiness() -> None:
    rss = NewsRssSentimentResult(metadata=AnalysisResultMetadata(
        subject_index=0, subject_name="Samsung", status=AnalysisRunStatus.UNAVAILABLE,
        content_basis=ContentBasis.NEWS_RSS_SUMMARY, sample_count=0, records_seen=0,
        coverage=AnalysisCoverage.UNAVAILABLE,
    ))
    youtube = YouTubeSentimentResult(metadata=AnalysisResultMetadata(
        subject_index=0, subject_name="Samsung", status=AnalysisRunStatus.UNAVAILABLE,
        content_basis=ContentBasis.YOUTUBE_COMMENT, sample_count=0, records_seen=0,
        coverage=AnalysisCoverage.UNAVAILABLE,
    ))
    result = AnalysisJobResult(analysis_results=[rss, youtube])
    assert result.comparison_ready is False
    assert [item.source for item in result.analysis_results] == [
        CollectionSource.NEWS_RSS, CollectionSource.YOUTUBE
    ]
    with pytest.raises(ValidationError):
        AnalysisJobResult.model_validate({"comparison_ready": True})


def test_result_schema_blocks_youtube_derived_summaries_until_policy_approval() -> None:
    with pytest.raises(ValidationError):
        AnalysisJobResult.model_validate(
            {
                "analysis_summaries": [
                    {
                        "source": "youtube",
                        "analysis": "sentiment_analysis",
                        "subject": "Samsung Galaxy",
                        "sample_count": 10,
                        "positive_count": 8,
                    }
                ]
            }
        )


def test_result_schema_keeps_youtube_and_rss_engagement_from_being_combined() -> None:
    with pytest.raises(ValidationError):
        AnalysisJobResult.model_validate(
            {
                "analysis_summaries": [
                    {
                        "source": "news_rss",
                        "analysis": "sentiment_analysis",
                        "subject": "Samsung",
                        "sample_count": 4,
                        "positive_count": 2,
                        "youtube_view_count": 100,
                    }
                ]
            }
        )

