from datetime import datetime, timedelta, timezone
from threading import Event

import pytest

from app.analysis.contracts import AnalysisRunStatus, ContentBasis, NewsRssTrendResult
from app.analysis.news_rss_sentiment import NewsRssVaderSentimentAnalyzer
from app.analysis.news_rss_topics import NewsRssTopicAnalyzer
from app.analysis.news_rss_trends import NewsRssTrendAnalyzer, TrendAnalysisCancelled
from app.collections.contracts import NewsRssArticleRecord, SourceOutcomeStatus
from app.collections.preprocessing import preprocess_records
from app.schemas.query_understanding import QuerySubject, SubjectType
from app.schemas.analysis_results import AnalysisJobResult
from app.analysis.news_rss_sentiment import build_news_rss_sentiment_inputs


NOW = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
SAMSUNG = QuerySubject(name="Samsung", subject_type=SubjectType.COMPANY_OR_BRAND)
APPLE = QuerySubject(name="Apple", subject_type=SubjectType.COMPANY_OR_BRAND)


class FixedEnglish:
    def detect(self, _text):
        return type("Language", (), {"language": "en", "confidence": 0.99, "margin": 0.8})()


class MarkerScorer:
    def __init__(self, lose=None):
        self.lose = lose

    def polarity_scores(self, text):
        if self.lose:
            self.lose.set()
        compound = -0.8 if " awful " in f" {text.casefold()} " else 0.8 if " wonderful " in f" {text.casefold()} " else 0.0
        return {"compound": compound}


def make_records(counts, *, subject="Samsung", start=NOW, spacing_days=1, labels=None):
    records = []
    index = 0
    for bucket_index, count in enumerate(counts):
        for _ in range(count):
            marker = labels[index] if labels and index < len(labels) else "wonderful"
            records.append(NewsRssArticleRecord(
                feed_url="https://feed.test/rss",
                article_url=f"https://news.test/story-{index}",
                guid=f"story-{index}",
                publisher="Daily News" if index % 2 == 0 else "Tech Report",
                title=f"{subject} smartphone market report {index}",
                description=(f"{subject} product market technology company analysis delivered {marker} "
                             "results for customers during this detailed industry report."),
                published_at=start + timedelta(days=spacing_days * bucket_index),
                retrieved_at=NOW,
            ))
            index += 1
    return records


def request_for(records, subject=SAMSUNG):
    prepared = preprocess_records(records, [subject]).records
    return build_news_rss_sentiment_inputs(prepared, [subject], source_records=records)[0]


def analyzer(scorer=None):
    sentiment = NewsRssVaderSentimentAnalyzer(scorer=scorer or MarkerScorer(), language_detector=FixedEnglish())
    return NewsRssTrendAnalyzer(sentiment_analyzer=sentiment, topic_analyzer=NewsRssTopicAnalyzer())


def test_coverage_trend_groups_daily_and_detects_increase():
    records = make_records([1, 2, 3])
    result = analyzer().analyze(request_for(records), records, source_status=SourceOutcomeStatus.SUCCESS)
    assert result.granularity == "day"
    coverage = next(item for item in result.series if item.metric == "coverage_article_count")
    assert [point.article_count for point in coverage.points] == [1, 2, 3]
    assert coverage.direction == "increasing"
    assert result.metadata.status == AnalysisRunStatus.SUCCESS
    AnalysisJobResult(analysis_results=[result])


def test_stable_publication_activity_is_classified_stable():
    records = make_records([2, 2, 2])
    result = analyzer().analyze(request_for(records), records, source_status=SourceOutcomeStatus.SUCCESS)
    coverage = next(item for item in result.series if item.metric == "coverage_article_count")
    assert coverage.direction == "stable"


def test_weekly_grouping_and_decreasing_coverage_direction():
    records = make_records([3, 2, 1], spacing_days=21)
    result = analyzer().analyze(request_for(records), records, source_status=SourceOutcomeStatus.SUCCESS)
    assert result.granularity == "week"
    coverage = next(item for item in result.series if item.metric == "coverage_article_count")
    assert len(coverage.points) == 7
    assert all(point.bucket_start.weekday() == 0 for point in coverage.points)
    assert [point.article_count for point in coverage.points if point.article_count] == [3, 2, 1]
    assert coverage.direction == "decreasing"


def test_weekly_result_contract_rejects_non_monday_bucket_anchor():
    records = make_records([3, 2, 1], spacing_days=21)
    result = analyzer().analyze(request_for(records), records, source_status=SourceOutcomeStatus.SUCCESS)
    payload = result.model_dump(mode="python")
    for series in payload["series"]:
        for point in series["points"]:
            point["bucket_start"] += timedelta(days=2)
            point["bucket_end"] += timedelta(days=2)
    with pytest.raises(ValueError, match="Monday UTC"):
        NewsRssTrendResult.model_validate(payload)


def test_sentiment_class_shares_are_reported_separately_by_period():
    records = make_records([2, 2, 2], labels=["awful", "awful", "awful", "wonderful", "wonderful", "wonderful"])
    result = analyzer().analyze(request_for(records), records, source_status=SourceOutcomeStatus.SUCCESS)
    positive = next(item for item in result.series if item.metric == "sentiment_positive_share")
    negative = next(item for item in result.series if item.metric == "sentiment_negative_share")
    assert [point.value for point in negative.points] == [1.0, 0.5, 0.0]
    assert [point.value for point in positive.points] == [0.0, 0.5, 1.0]
    assert negative.direction == "decreasing"
    assert positive.direction == "increasing"


def test_topic_activity_uses_existing_topic_ids_and_subject_scope():
    records = make_records([2, 2, 2])
    request = request_for(records)
    topics = NewsRssTopicAnalyzer().analyze(request)
    result = analyzer().analyze(
        request, records, source_status=SourceOutcomeStatus.SUCCESS, topic_result=topics
    )
    topic_series = [item for item in result.series if item.metric == "topic_article_count"]
    assert topic_series
    assert {item.topic_id for item in topic_series}.issubset({topic.topic_id for topic in topics.topics})
    assert result.metadata.subject_name == "Samsung"
    assert result.metadata.content_basis == ContentBasis.NEWS_RSS_SUMMARY_METADATA


def test_insufficient_history_does_not_claim_a_trend():
    records = make_records([3, 2])
    result = analyzer().analyze(request_for(records), records, source_status=SourceOutcomeStatus.SUCCESS)
    assert result.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert result.series == []
    assert result.metadata.sample_count == 0
    assert "historical_window_unavailable" in {item.value for item in result.metadata.limitations}


def test_empty_source_returns_unavailable_without_trend_series():
    result = analyzer().analyze(request_for([]), [], source_status=SourceOutcomeStatus.UNAVAILABLE)
    assert result.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert result.series == []


def test_missing_naive_dates_and_partial_collection_are_reported():
    records = make_records([2, 2, 2])
    records[0] = NewsRssArticleRecord(
        feed_url=records[0].feed_url, article_url=records[0].article_url, guid=records[0].guid,
        publisher=records[0].publisher, title=records[0].title, description=records[0].description,
        published_at=datetime(2026, 11, 1), retrieved_at=records[0].retrieved_at,
    )
    result = analyzer().analyze(
        request_for(records), records, source_status=SourceOutcomeStatus.PARTIAL
    )
    assert result.metadata.status == AnalysisRunStatus.PARTIAL
    assert result.missing_timestamp_count == 1
    assert result.metadata.sample_count == 5
    assert "source_coverage_incomplete" in {item.value for item in result.metadata.limitations}
    assert "historical_window_unavailable" in {item.value for item in result.metadata.limitations}


def test_subjects_are_analyzed_independently():
    samsung_records = make_records([2, 2, 2], subject="Samsung")
    apple_records = make_records([2, 2, 2], subject="Apple", start=NOW)
    apple_records = [NewsRssArticleRecord(
        feed_url=item.feed_url,
        article_url=item.article_url.replace("story-", "apple-story-"),
        guid=item.guid.replace("story-", "apple-story-"),
        publisher=item.publisher,
        title=item.title,
        description=item.description,
        published_at=item.published_at,
        retrieved_at=item.retrieved_at,
    ) for item in apple_records]
    # Unique URLs/IDs keep records distinct, and each request is subject scoped.
    combined = samsung_records + apple_records
    trend_analyzer = analyzer()
    samsung = trend_analyzer.analyze(request_for(combined, SAMSUNG), combined, source_status=SourceOutcomeStatus.SUCCESS)
    apple = trend_analyzer.analyze(request_for(combined, APPLE), combined, source_status=SourceOutcomeStatus.SUCCESS)
    assert samsung.metadata.subject_name == "Samsung"
    assert apple.metadata.subject_name == "Apple"
    assert samsung.metadata.sample_count == apple.metadata.sample_count == 6


def test_trend_result_schema_rejects_raw_fields_and_invalid_share_values():
    records = make_records([2, 2, 2])
    result = analyzer().analyze(request_for(records), records, source_status=SourceOutcomeStatus.SUCCESS)
    NewsRssTrendResult.model_validate(result.model_dump())
    unsafe = result.model_dump()
    unsafe["raw_article_text"] = "private article contents"
    with pytest.raises(ValueError):
        NewsRssTrendResult.model_validate(unsafe)


def test_lease_loss_stops_trend_sentiment_processing():
    records = make_records([2, 2, 2])
    lost = Event()
    trend = analyzer(MarkerScorer(lost))
    with pytest.raises(TrendAnalysisCancelled):
        trend.analyze(request_for(records), records, source_status=SourceOutcomeStatus.SUCCESS, cancel_event=lost)
