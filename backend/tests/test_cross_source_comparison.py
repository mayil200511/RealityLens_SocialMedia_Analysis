from datetime import datetime, timedelta, timezone

from pydantic import ValidationError
import pytest

from app.analysis.comparison_contracts import (
    ComparisonMetricCoverage, ComparisonMetricKey, ComparisonReason,
    ComparisonStatus, CrossSourceMetricAssessment, SourceMetricValue,
)
from app.analysis.contracts import (
    AnalysisCoverage, AnalysisKind, AnalysisLimitation, AnalysisRunStatus,
    AnalysisResultMetadata, ContentBasis, NewsRssSentimentResult,
    NewsRssTopicResult, SentimentDistribution, TopicValue,
    YouTubePolicyBlockedResult, YouTubeSentimentResult, YouTubeTopicResult,
)
from app.analysis.cross_source_comparison import CrossSourceComparisonEngine
from app.collections.contracts import CollectionSource
from app.schemas.analysis_results import AnalysisJobResult


NOW = datetime(2026, 12, 2, tzinfo=timezone.utc)


def _result_metadata(subject_index, basis):
    return AnalysisResultMetadata(
        subject_index=subject_index, subject_name=f"subject-{subject_index}",
        status=AnalysisRunStatus.SUCCESS, content_basis=basis, method="synthetic",
        version="1", sample_count=10, records_seen=10,
        coverage=AnalysisCoverage.COMPLETE,
        time_window=None, limitations=[AnalysisLimitation.SAMPLED_DATA_NOT_POPULATION],
    )


def _metric(source, *, population="shared", denominator="samples", unit="share_0_to_1",
            value=0.5, status=AnalysisRunStatus.SUCCESS, sample_count=10):
    return SourceMetricValue(
        source=source, analysis=AnalysisKind.SENTIMENT, metric_ref=f"{source.value}:sentiment",
        comparison_key=ComparisonMetricKey.POSITIVE_SENTIMENT_SHARE,
        metric_definition="Positive-class share", unit=unit, denominator=denominator,
        population=population, value=None if status == AnalysisRunStatus.UNAVAILABLE else value,
        coverage=ComparisonMetricCoverage(
            result_status=status,
            coverage=AnalysisCoverage.UNAVAILABLE if status == AnalysisRunStatus.UNAVAILABLE else AnalysisCoverage.COMPLETE,
            sample_count=sample_count, records_seen=10,
        ),
    )


def test_real_sentiment_is_incompatible_population_and_subjects_never_mix():
    distribution = SentimentDistribution(
        positive_count=5, neutral_count=3, negative_count=2,
        positive_share=.5, neutral_share=.3, negative_share=.2,
    )
    results = []
    for index in range(2):
        results.extend([
            NewsRssSentimentResult(metadata=_result_metadata(index, ContentBasis.NEWS_RSS_SUMMARY), distribution=distribution),
            YouTubeSentimentResult(metadata=_result_metadata(index, ContentBasis.YOUTUBE_COMMENT), distribution=distribution),
        ])
    comparisons = CrossSourceComparisonEngine().compare(results, ["A", "B"])
    assert [item.subject_name for item in comparisons] == ["A", "B"]
    for subject in comparisons:
        assert subject.comparison_ready is False
        assert len(subject.source_metrics) == 6
        positive = next(item for item in subject.assessments if item.metric_key == ComparisonMetricKey.POSITIVE_SENTIMENT_SHARE)
        assert positive.status == ComparisonStatus.INCOMPATIBLE
        assert positive.reason == ComparisonReason.POPULATION_MISMATCH
        assert positive.rss_value is positive.youtube_value is None


@pytest.mark.parametrize("status,expected", [
    (ComparisonStatus.COMPARABLE, ComparisonReason.SIGNATURE_MATCH),
    (ComparisonStatus.INCOMPATIBLE, ComparisonReason.POPULATION_MISMATCH),
    (ComparisonStatus.INSUFFICIENT, ComparisonReason.SMALL_SAMPLE),
    (ComparisonStatus.UNAVAILABLE, ComparisonReason.SOURCE_UNAVAILABLE),
])
def test_pair_assessment_only_places_values_after_all_checks(status, expected):
    engine = CrossSourceComparisonEngine()
    if status == ComparisonStatus.UNAVAILABLE:
        rss = _metric(CollectionSource.NEWS_RSS, status=AnalysisRunStatus.UNAVAILABLE, sample_count=0, value=None)
    elif status == ComparisonStatus.INSUFFICIENT:
        rss = _metric(CollectionSource.NEWS_RSS, sample_count=4)
    elif status == ComparisonStatus.INCOMPATIBLE:
        rss = _metric(CollectionSource.NEWS_RSS, population="articles")
    else:
        rss = _metric(CollectionSource.NEWS_RSS)
    yt = _metric(CollectionSource.YOUTUBE)
    result = engine._pair(ComparisonMetricKey.POSITIVE_SENTIMENT_SHARE, rss, yt)
    assert result.reason == expected
    if status == ComparisonStatus.COMPARABLE:
        assert result.status == status
        assert result.rss_value == result.youtube_value == .5
    else:
        assert result.status == status
        assert result.rss_value is result.youtube_value is None


def test_noncomparable_contract_rejects_side_by_side_values_and_readiness_cannot_enable():
    with pytest.raises(ValidationError, match="must remain source-separated"):
        CrossSourceMetricAssessment(
            metric_key=ComparisonMetricKey.PUBLICATION_ACTIVITY,
            status=ComparisonStatus.INCOMPATIBLE,
            reason=ComparisonReason.ARTICLE_VIDEO_VOLUME,
            rss_value=4,
        )
    with pytest.raises(ValidationError):
        AnalysisJobResult.model_validate({"comparison_ready": True})


def test_article_and_video_volume_are_never_paired():
    rss = SourceMetricValue(
        source=CollectionSource.NEWS_RSS, analysis=AnalysisKind.TREND,
        metric_ref="news_rss:publication_activity:article_count",
        comparison_key=ComparisonMetricKey.PUBLICATION_ACTIVITY,
        metric_definition="Articles published", unit="article_count",
        denominator="dated_articles", population="rss_articles", value=12,
        coverage=ComparisonMetricCoverage(result_status=AnalysisRunStatus.SUCCESS,
            coverage=AnalysisCoverage.COMPLETE, sample_count=12, records_seen=12),
    )
    yt = SourceMetricValue(
        source=CollectionSource.YOUTUBE, analysis=AnalysisKind.TREND,
        metric_ref="youtube:publication_activity:video_count",
        comparison_key=ComparisonMetricKey.PUBLICATION_ACTIVITY,
        metric_definition="Videos published", unit="video_count",
        denominator="dated_videos", population="youtube_videos", value=7,
        coverage=ComparisonMetricCoverage(result_status=AnalysisRunStatus.SUCCESS,
            coverage=AnalysisCoverage.COMPLETE, sample_count=7, records_seen=7),
    )
    result = next(item for item in CrossSourceComparisonEngine()._assess([rss, yt], [])
                  if item.metric_key == ComparisonMetricKey.PUBLICATION_ACTIVITY)
    assert result.reason == ComparisonReason.ARTICLE_VIDEO_VOLUME
    assert result.status == ComparisonStatus.INCOMPATIBLE
    assert result.rss_value is result.youtube_value is None


def test_comparable_evidence_sets_readiness_only_for_selected_analysis():
    class CompatibleEngine(CrossSourceComparisonEngine):
        def _metrics(self, rows):
            return [
                _metric(CollectionSource.NEWS_RSS),
                _metric(CollectionSource.YOUTUBE),
            ]

    engine = CompatibleEngine()
    distribution = SentimentDistribution(
        positive_count=5, neutral_count=3, negative_count=2,
        positive_share=.5, neutral_share=.3, negative_share=.2,
    )
    results = [
        NewsRssSentimentResult(metadata=_result_metadata(0, ContentBasis.NEWS_RSS_SUMMARY), distribution=distribution),
        YouTubeSentimentResult(metadata=_result_metadata(0, ContentBasis.YOUTUBE_COMMENT), distribution=distribution),
    ]
    subject = engine.compare(results, ["A"], {AnalysisKind.SENTIMENT})[0]
    assert subject.comparison_ready is True
    assert any(item.status == ComparisonStatus.COMPARABLE for item in subject.assessments)

    unselected = engine.compare(results, ["A"], set())[0]
    assert unselected.assessments == []
    assert unselected.comparison_ready is False


def test_partial_topic_evidence_is_insufficient_not_a_shared_topic_claim():
    rss_meta = _result_metadata(0, ContentBasis.NEWS_RSS_SUMMARY).model_copy(
        update={"status": AnalysisRunStatus.PARTIAL, "coverage": AnalysisCoverage.PARTIAL}
    )
    topic = TopicValue(topic_id="topic_0123456789abcdef", sample_count=10, sample_share=1)
    results = [
        NewsRssTopicResult(metadata=rss_meta, topics=[topic]),
        YouTubeTopicResult(metadata=_result_metadata(0, ContentBasis.YOUTUBE_COMMENT), topics=[topic]),
    ]
    subject = CrossSourceComparisonEngine().compare(
        results, ["A"], {AnalysisKind.TOPIC}
    )[0]
    assessment = subject.assessments[0]
    assert assessment.status == ComparisonStatus.INSUFFICIENT
    assert assessment.reason == ComparisonReason.INCOMPLETE_COVERAGE
    assert subject.comparison_ready is False


def test_blocked_youtube_topic_is_unavailable_not_semantic_mismatch():
    topic = TopicValue(topic_id="topic_0123456789abcdef", sample_count=10, sample_share=1)
    blocked = YouTubePolicyBlockedResult(
        analysis=AnalysisKind.TOPIC,
        metadata=AnalysisResultMetadata(
            subject_index=0, subject_name="subject-0", status=AnalysisRunStatus.BLOCKED,
            content_basis=ContentBasis.YOUTUBE_COMMENT, method=None, version=None,
            sample_count=0, records_seen=0, coverage=AnalysisCoverage.UNAVAILABLE,
            time_window=None, limitations=[AnalysisLimitation.YOUTUBE_POLICY_NOT_VERIFIED],
        ),
    )
    results = [
        NewsRssTopicResult(metadata=_result_metadata(0, ContentBasis.NEWS_RSS_SUMMARY), topics=[topic]),
        blocked,
    ]
    assessment = CrossSourceComparisonEngine().compare(
        results, ["A"], {AnalysisKind.TOPIC}
    )[0].assessments[0]
    assert assessment.status == ComparisonStatus.UNAVAILABLE
    assert assessment.reason == ComparisonReason.SOURCE_UNAVAILABLE


def test_matching_opaque_topic_ids_do_not_create_cross_source_topic_match():
    topic = TopicValue(topic_id="topic_0123456789abcdef", sample_count=10, sample_share=1)
    results = [
        NewsRssTopicResult(metadata=_result_metadata(0, ContentBasis.NEWS_RSS_SUMMARY), topics=[topic]),
        YouTubeTopicResult(metadata=_result_metadata(0, ContentBasis.YOUTUBE_COMMENT), topics=[topic]),
    ]
    subject = CrossSourceComparisonEngine().compare(results, ["A"])[0]
    assessment = next(item for item in subject.assessments
                      if item.metric_key == ComparisonMetricKey.TOPIC_CATEGORY_SHARE)
    assert assessment.reason == ComparisonReason.OPAQUE_TOPIC_IDS
    assert assessment.status == ComparisonStatus.INCOMPATIBLE
    refs = [item.metric_ref for item in subject.source_metrics]
    assert any(ref.startswith("news_rss:") for ref in refs)
    assert any(ref.startswith("youtube:") for ref in refs)
