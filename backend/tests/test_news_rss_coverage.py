from datetime import datetime, timedelta, timezone
from threading import Event

import pytest

from app.analysis.contracts import AnalysisRunStatus, NewsRssCoverageResult
from app.analysis.news_rss_coverage import CoverageAnalysisCancelled, NewsRssCoverageAnalyzer
from app.collections.contracts import NewsRssArticleRecord, SourceOutcomeStatus
from app.schemas.query_understanding import QuerySubject, SubjectType


NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
SAMSUNG = QuerySubject(name="Samsung", subject_type=SubjectType.COMPANY_OR_BRAND)
APPLE = QuerySubject(name="Apple", subject_type=SubjectType.COMPANY_OR_BRAND)


def article(index, *, publisher="Publisher", published_at=None, subject="Samsung", suffix=""):
    return NewsRssArticleRecord(
        feed_url="https://feed.test/rss",
        article_url=f"https://news.test/{index}{suffix}",
        guid=f"story-{index}{suffix}",
        publisher=publisher,
        title=f"{subject} announces a new product story {index}{suffix}",
        description=f"News coverage about {subject} product availability and market response.",
        published_at=published_at if published_at is not None else NOW + timedelta(days=index),
        retrieved_at=NOW,
    )


def test_publisher_distribution_is_ranked_and_uses_counts_as_shares():
    records = [article(0, publisher="Daily News"), article(1, publisher="Daily News"), article(2, publisher="Tech Journal")]
    result = NewsRssCoverageAnalyzer().analyze(records, SAMSUNG, subject_index=0)
    assert result.metadata.status == AnalysisRunStatus.SUCCESS
    assert result.metadata.sample_count == 3
    assert [(item.publisher_name, item.article_count, item.rank) for item in result.publishers] == [
        ("Daily News", 2, 1), ("Tech Journal", 1, 2)
    ]
    assert sum(item.article_share for item in result.publishers) == pytest.approx(1.0)


def test_coverage_is_scoped_to_each_confirmed_subject():
    records = [article(1, subject="Samsung"), article(2, subject="Apple")]
    analyzer = NewsRssCoverageAnalyzer()
    samsung = analyzer.analyze(records, SAMSUNG, subject_index=0)
    apple = analyzer.analyze(records, APPLE, subject_index=1)
    assert samsung.metadata.sample_count == apple.metadata.sample_count == 1
    assert samsung.metadata.subject_name == "Samsung"
    assert apple.metadata.subject_name == "Apple"


def test_date_frequency_groups_daily_or_weekly_without_using_retrieval_time():
    daily = [article(i, published_at=NOW + timedelta(days=i)) for i in range(3)]
    daily_result = NewsRssCoverageAnalyzer().analyze(daily, SAMSUNG, subject_index=0)
    assert daily_result.date_granularity == "day"
    assert sum(bucket.article_count for bucket in daily_result.date_buckets) == 3

    weekly = [article(i, published_at=NOW + timedelta(days=20 * i)) for i in range(3)]
    weekly_result = NewsRssCoverageAnalyzer().analyze(weekly, SAMSUNG, subject_index=0)
    assert weekly_result.date_granularity == "week"
    assert all(bucket.period_start.weekday() == 0 for bucket in weekly_result.date_buckets)


def test_missing_publisher_and_timezone_naive_timestamp_are_partial_and_safe():
    result = NewsRssCoverageAnalyzer().analyze(
        [article(1, publisher="", published_at=datetime(2026, 12, 2))], SAMSUNG, subject_index=0
    )
    assert result.metadata.status == AnalysisRunStatus.PARTIAL
    assert result.missing_publisher_count == 1
    assert result.missing_timestamp_count == 1
    assert result.publishers[0].publisher_name == "Unknown publisher"
    assert result.dated_article_count == 0


def test_duplicates_irrelevant_and_empty_articles_are_counted_without_text_persistence():
    first = article(1)
    duplicate = article(9, suffix="duplicate")
    duplicate = NewsRssArticleRecord(
        feed_url=duplicate.feed_url, article_url=first.article_url, guid=duplicate.guid,
        publisher=duplicate.publisher, title=duplicate.title, description=duplicate.description,
        published_at=duplicate.published_at, retrieved_at=duplicate.retrieved_at,
    )
    irrelevant = article(2, subject="Unrelated company")
    empty = NewsRssArticleRecord("https://feed.test/rss", None, None, None, None, None, None, NOW)
    result = NewsRssCoverageAnalyzer().analyze([first, duplicate, irrelevant, empty], SAMSUNG, subject_index=0)
    assert result.metadata.sample_count == 1
    assert result.duplicate_count == 1
    assert result.irrelevant_count == 1
    assert result.empty_count == 1
    serialized = result.model_dump_json()
    assert "availability and market response" not in serialized
    assert "story-1" not in serialized


def test_partial_empty_and_failed_collection_outcomes_are_not_misrepresented():
    analyzer = NewsRssCoverageAnalyzer()
    partial = analyzer.analyze([article(1)], SAMSUNG, subject_index=0, source_status=SourceOutcomeStatus.PARTIAL)
    empty = analyzer.analyze([], SAMSUNG, subject_index=0, source_status=SourceOutcomeStatus.UNAVAILABLE)
    failed = analyzer.analyze([], SAMSUNG, subject_index=0, source_status=SourceOutcomeStatus.FAILED)
    assert partial.metadata.status == AnalysisRunStatus.PARTIAL
    assert empty.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert failed.metadata.status == AnalysisRunStatus.FAILED
    assert partial.metadata.sample_count == 1


def test_persisted_result_schema_rejects_unexpected_raw_article_fields():
    result = NewsRssCoverageAnalyzer().analyze([article(i) for i in range(3)], SAMSUNG, subject_index=0)
    NewsRssCoverageResult.model_validate(result.model_dump())
    unsafe = result.model_dump()
    unsafe["raw_articles"] = ["private article text"]
    with pytest.raises(ValueError):
        NewsRssCoverageResult.model_validate(unsafe)


def test_licensed_full_text_cannot_make_an_article_relevant():
    source = article(1, subject="Unrelated publication")
    source = NewsRssArticleRecord(
        feed_url=source.feed_url,
        article_url=source.article_url,
        guid=source.guid,
        publisher=source.publisher,
        title="Unrelated publication reports market activity",
        description="An article without the requested subject.",
        published_at=source.published_at,
        retrieved_at=source.retrieved_at,
        full_text="Samsung full text must not affect relevance or persistence.",
        full_text_rights_reference="licensed:test",
    )
    result = NewsRssCoverageAnalyzer().analyze([source], SAMSUNG, subject_index=0)
    assert result.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert result.irrelevant_count == 1
    assert "Samsung full text" not in result.model_dump_json()


def test_lease_loss_cancels_coverage_iteration():
    lost = Event()

    class LoseOnCheck(Event):
        def is_set(self):
            lost.set()
            return True

    with pytest.raises(CoverageAnalysisCancelled):
        NewsRssCoverageAnalyzer().analyze([article(1)], SAMSUNG, subject_index=0, cancel_event=LoseOnCheck())
