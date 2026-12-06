"""Deterministic tests for summary-only RSS topic grouping."""

from datetime import datetime, timezone
import pytest

from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisLimitation,
    AnalysisRunStatus,
    AnalysisScope,
    ContentBasis,
    NewsRssArticleSample,
    NewsRssSentimentAnalyzerInput,
)
from app.analysis.news_rss_sentiment import AnalysisCancelled, build_news_rss_sentiment_inputs
from app.analysis.news_rss_topics import NewsRssTopicAnalyzer
from app.collections.contracts import NewsRssArticleRecord
from app.collections.preprocessing import preprocess_records
from app.schemas.analysis_results import AnalysisJobResult
from app.schemas.query_understanding import QuerySubject


NOW = datetime(2026, 12, 2, 10, tzinfo=timezone.utc)


def samsung_subject():
    return QuerySubject(name="Samsung", subject_type="company_or_brand", context="smartphones", aspects=["camera"])


def article_sample(article_id, title, summary, subject_index=0, full_text=None):
    return NewsRssArticleSample(
        article_id=article_id,
        title=title,
        summary=summary,
        licensed_full_text=full_text,
        rights_reference="licensed:test" if full_text else None,
        published_at=NOW,
        subject_index=subject_index,
    )


def analyzer_input(samples, *, subject="Samsung", subject_index=0, preexcluded=None):
    return NewsRssSentimentAnalyzerInput(
        content_basis=ContentBasis.NEWS_RSS_SUMMARY,
        scope=AnalysisScope(subject_index=subject_index, subject_name=subject),
        samples=samples,
        preexcluded=preexcluded or [],
    )


def themed_samples():
    return [
        article_sample("cam-1", "Samsung camera report", "Samsung camera sensor captures portraits with optical stabilization and balanced exposures."),
        article_sample("cam-2", "Samsung camera report", "Samsung camera sensor handles portraits using optical stabilization and balanced exposure."),
        article_sample("bat-1", "Samsung battery report", "Samsung battery endurance lasts long through efficient charging and thermal control."),
        article_sample("bat-2", "Samsung battery report", "Samsung battery endurance remains long through efficient charging and thermal management."),
        article_sample("bat-3", "Samsung battery report", "Samsung battery endurance stays long with efficient charging and thermal safeguards."),
    ]


def test_shared_phrase_topics_group_articles_and_return_opaque_aggregates_only():
    result = NewsRssTopicAnalyzer().analyze(analyzer_input(themed_samples()))
    assert result.metadata.status == AnalysisRunStatus.SUCCESS
    assert result.metadata.coverage == AnalysisCoverage.COMPLETE
    assert result.metadata.method == "tfidf_shared_phrase_grouping"
    assert result.metadata.version == "realitylens-topic-tfidf-v1"
    assert len(result.topics) == 2
    assert sorted(topic.sample_count for topic in result.topics) == [2, 3]
    assert sum(topic.sample_share for topic in result.topics) == pytest.approx(1)
    assert all(len(topic.topic_id) == len("topic_") + 16 for topic in result.topics)
    assert "camera" not in result.model_dump_json()
    assert "battery" not in result.model_dump_json()


def test_topic_analyzer_ignores_licensed_full_text_and_persisted_schema_rejects_raw_text():
    record = NewsRssArticleRecord(
        feed_url="https://publisher.example/feed",
        article_url="https://publisher.example/camera",
        guid="camera-1",
        publisher="Publisher",
        title="Samsung camera report",
        description="Samsung camera sensor produces detailed photographs with stable color and focus.",
        published_at=NOW,
        retrieved_at=NOW,
        full_text="PRIVATE LICENSED ARTICLE BODY contains unrelated hidden topics.",
        full_text_rights_reference="licensed:test",
    )
    prepared = preprocess_records([record], [samsung_subject()]).records
    projected = build_news_rss_sentiment_inputs(prepared, [samsung_subject()], source_records=[record])[0]
    assert projected.samples[0].licensed_full_text is None
    result = NewsRssTopicAnalyzer().analyze(projected)
    assert result.metadata.sample_count == 1
    saved = AnalysisJobResult(analysis_results=[result]).model_dump_json()
    assert "PRIVATE LICENSED ARTICLE BODY" not in saved
    assert "Samsung camera sensor" not in saved


def test_duplicate_articles_are_counted_once_and_irrelevant_articles_are_not_projected():
    same_text = "Samsung camera systems capture reliable images during demanding night photography tests."
    duplicate_result = NewsRssTopicAnalyzer().analyze(analyzer_input([
        article_sample("one", "Samsung camera systems", same_text),
        article_sample("two", "Samsung camera systems", same_text),
    ]))
    assert duplicate_result.metadata.records_seen == 2
    assert duplicate_result.metadata.sample_count == 1
    assert AnalysisLimitation.SMALL_SAMPLE in duplicate_result.metadata.limitations

    unrelated = NewsRssArticleRecord(
        feed_url="https://publisher.example/feed",
        article_url="https://publisher.example/unrelated",
        guid="unrelated",
        publisher="Publisher",
        title="City council plans new transit routes",
        description="Regional officials discuss public transportation investments and schedules.",
        published_at=NOW,
        retrieved_at=NOW,
    )
    prepared = preprocess_records([unrelated], [samsung_subject()]).records
    projected = build_news_rss_sentiment_inputs(prepared, [samsung_subject()], source_records=[unrelated])[0]
    result = NewsRssTopicAnalyzer().analyze(projected)
    assert result.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert result.metadata.sample_count == 0
    assert result.topics == []


@pytest.mark.parametrize("samples", [[], [article_sample("short", "Samsung", "Samsung camera.")]])
def test_empty_or_insufficient_topic_content_is_unavailable_or_partial(samples):
    result = NewsRssTopicAnalyzer().analyze(analyzer_input(samples))
    if not samples:
        assert result.metadata.status == AnalysisRunStatus.UNAVAILABLE
        assert result.metadata.coverage == AnalysisCoverage.UNAVAILABLE
        assert result.metadata.method is None
    else:
        assert result.metadata.status == AnalysisRunStatus.UNAVAILABLE
        assert result.topics == []


def test_under_five_samples_are_partial_with_small_sample_limitation():
    result = NewsRssTopicAnalyzer().analyze(analyzer_input(themed_samples()[:4]))
    assert result.metadata.status == AnalysisRunStatus.PARTIAL
    assert AnalysisLimitation.SMALL_SAMPLE in result.metadata.limitations
    assert sum(topic.sample_count for topic in result.topics) == result.metadata.sample_count


def test_topic_analysis_stops_when_lease_is_lost_between_articles():
    class CancelAfterFirstCheck:
        def __init__(self):
            self.checks = 0

        def is_set(self):
            self.checks += 1
            return self.checks >= 2

    with pytest.raises(AnalysisCancelled):
        NewsRssTopicAnalyzer().analyze(
            analyzer_input(themed_samples()), cancel_event=CancelAfterFirstCheck()
        )
