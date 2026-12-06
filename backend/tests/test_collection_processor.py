"""Mocked source orchestration tests; no HTTP or database service calls."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from threading import Event

import pytest
from sqlalchemy import select

from app.collections.contracts import (
    CollectionSource,
    NewsRssArticleRecord,
    SafeSourceErrorCode,
    SourceOutcome,
    SourceOutcomeStatus,
    YouTubeCommentRecord,
    WikipediaContextRecord,
    YouTubeVideoRecord,
)
from app.collections.preprocessing import preprocess_outcome as actual_preprocess
from app.collections.news_rss import NewsRssCollector, NewsRssRequestError
from app.analysis.contracts import (
    AnalysisExclusionReason, AnalysisRunStatus, YouTubeApprovalStatus,
    YouTubeDerivedMetricsPolicyGate, YouTubeExternalApprovalEvidence, YouTubePolicyUse,
)
from app.analysis.news_rss_sentiment import AnalysisCancelled, LanguageDecision, NewsRssVaderSentimentAnalyzer
from app.analysis.news_rss_aspects import NewsRssAspectSentimentAnalyzer
from app.analysis.news_rss_topics import NewsRssTopicAnalyzer
from app.analysis.news_rss_trends import NewsRssTrendAnalyzer
from app.analysis.youtube_sentiment import YouTubeCommentSentimentAnalyzer
from app.core.config import Settings, generate_auth_secret
from app.db.models.analysis_job import AnalysisJob
from app.db.models.analysis_result import AnalysisResult
from app.db.models.user import User
from app.schemas.analyses import AnalysisSource
from app.schemas.analysis_results import AnalysisJobResult
from app.summaries.service import rule_based_summary
from app.worker.processor import CollectionAnalysisProcessor, LeaseLostDuringCollection
from app.worker.service import AnalysisWorker


NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def snapshot(*, wikipedia=False):
    return {
        "configuration_version": 1,
        "interpretation": {
            "original_query": "Compare Samsung smartphones and Apple iPhone camera quality",
            "intent": "comparison",
            "subjects": [
                {"name": "Samsung", "subject_type": "company_or_brand", "context": "smartphones", "aspects": ["camera"]},
                {"name": "Apple iPhone", "subject_type": "product", "context": "camera quality", "aspects": ["camera quality"]},
            ],
            "comparison_relationships": [{"first_subject": "Samsung", "second_subject": "Apple iPhone", "relationship": "compared_with"}],
            "interpretation_version": "6.1",
        },
        "sources": {"youtube_required": True, "news_rss_required": True, "wikipedia_background_context": wikipedia},
        "youtube_sampling": {"max_relevant_videos": 5, "comments_per_video": 100, "max_target_comments": 500},
        "analyses": {"sentiment_enabled": True, "engagement_enabled": True, "optional_analyses": ["topic_analysis"]},
    }


def settings(**kwargs):
    values = {"collection_max_source_retries": 2, "collection_retry_backoff_seconds": 0}
    values.update(kwargs)
    return Settings(_env_file=None, auth_secret_key=generate_auth_secret(), **values)


def youtube_record():
    return YouTubeVideoRecord("video-1", "Samsung smartphone camera review", "Raw video description must remain temporary", NOW, 10, 2, 1, "https://youtube.test/watch?v=video-1", NOW)


def news_record():
    return NewsRssArticleRecord("https://feed.test/rss", "https://feed.test/samsung-story", "news-1", "Publisher", "Samsung smartphone camera report", "Raw RSS summary must remain temporary", NOW, NOW)


class FakeCollector:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def collect(self, config):
        self.calls += 1
        outcome = self.outcomes[min(self.calls - 1, len(self.outcomes) - 1)]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def success(source, record):
    return SourceOutcome(source, SourceOutcomeStatus.SUCCESS, (record,))


def failed(source, code):
    return SourceOutcome(source, SourceOutcomeStatus.FAILED, (), (code,))


def test_both_required_sources_succeed_and_remain_separate():
    youtube = FakeCollector(success(CollectionSource.YOUTUBE, youtube_record()))
    news = FakeCollector(success(CollectionSource.NEWS_RSS, news_record()))
    result = CollectionAnalysisProcessor(settings(), youtube, news).process(
        type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})()
    )
    assert result.coverage_status == "complete"
    assert result.comparison_ready is False
    assert "RSS summary sentiment ran" in result.coverage_note
    assert result.source_outcomes[CollectionSource.YOUTUBE].records_used == 1
    assert result.source_outcomes[CollectionSource.NEWS_RSS].records_used == 1
    assert result.analysis_summaries == []
    assert result.selected_sources == [AnalysisSource.YOUTUBE, AnalysisSource.NEWS_RSS]
    assert youtube.calls == news.calls == 1
    serialized = result.model_dump_json()
    assert "Raw video description" not in serialized
    assert "Raw RSS summary" not in serialized


def test_processor_emits_stage_timings_without_source_content(caplog):
    processor = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        FakeCollector(success(CollectionSource.NEWS_RSS, news_record())),
    )
    with caplog.at_level("INFO", logger="app.worker.processor"):
        processor.process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})())

    for stage in (
        "processor.total", "collection.youtube", "preprocessing.youtube",
        "collection.news_rss", "preprocessing.news_rss", "analysis.youtube",
        "analysis.youtube.engagement", "analysis.youtube.comments", "analysis.youtube.trend",
        "analysis.news_rss", "analysis.news_rss.input_building",
        "analysis.news_rss.sentiment_topic_aspect", "analysis.news_rss.coverage",
        "analysis.news_rss.trend", "aggregation", "summary",
    ):
        assert f"analysis_stage_timing stage={stage} duration_ms=" in caplog.text
    assert "Raw video description" not in caplog.text
    assert "Raw RSS summary" not in caplog.text


def test_summary_failure_does_not_fail_job_or_forward_denied_youtube_metrics():
    class SummarySpy:
        seen = None

        def summarize(self, input_result):
            self.seen = input_result
            raise RuntimeError("mock summary provider failure")

    summary = SummarySpy()
    result = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        FakeCollector(success(CollectionSource.NEWS_RSS, news_record())),
        summary_service=summary,
    ).process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})())

    assert result.coverage_status == "complete"
    assert result.comparative_summary is not None
    assert result.comparative_summary.generation_method == "rule_based"
    assert result.comparative_summary.fallback_reason == "provider_failure"
    assert summary.seen is not None
    assert result.comparative_summary.summary_text == rule_based_summary(
        summary.seen, "provider_failure"
    ).summary_text
    assert not any(metric.source == "youtube" for subject in summary.seen.subjects for metric in subject.metrics)


def test_worker_runs_only_analysis_selections_in_confirmed_snapshot():
    config = snapshot()
    config["analyses"] = {
        "sentiment_enabled": False,
        "engagement_enabled": False,
        "optional_analyses": [],
    }

    class NeverCalledAnalyzer:
        def analyze(self, *_args, **_kwargs):
            raise AssertionError("An analysis omitted from the confirmed snapshot ran.")

    result = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        FakeCollector(success(CollectionSource.NEWS_RSS, news_record())),
        youtube_sentiment_analyzer=NeverCalledAnalyzer(),
        youtube_engagement_analyzer=NeverCalledAnalyzer(),
        news_sentiment_analyzer=NeverCalledAnalyzer(),
    ).process(type("Job", (), {"configuration_snapshot": config, "lease_lost": None})())
    assert all(item.result_type == "news_rss_coverage" for item in result.analysis_results)
    assert result.selected_optional_techniques == []


def test_selected_engagement_persists_rss_unavailable_for_every_subject():
    result = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(failed(CollectionSource.YOUTUBE, SafeSourceErrorCode.POLICY_BLOCKED)),
        FakeCollector(SourceOutcome(
            CollectionSource.NEWS_RSS,
            SourceOutcomeStatus.UNAVAILABLE,
            (),
            (SafeSourceErrorCode.NO_MATCHING_FEED,),
        )),
    ).process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})())

    rss_engagement = [
        item for item in result.analysis_results
        if item.result_type == "news_rss_engagement_unavailable"
    ]
    assert [(item.metadata.subject_index, item.metadata.subject_name) for item in rss_engagement] == [
        (0, "Samsung"), (1, "Apple iPhone"),
    ]
    assert all(item.metadata.status == AnalysisRunStatus.UNAVAILABLE for item in rss_engagement)
    assert all(item.metadata.sample_count == 0 for item in rss_engagement)
    assert all(item.metadata.limitations == ["metrics_not_provided_by_source"] for item in rss_engagement)
    persisted = AnalysisJobResult.model_validate(result.model_dump(mode="json"))
    assert [item.result_type for item in persisted.analysis_results].count(
        "news_rss_engagement_unavailable"
    ) == 2
    assert persisted.source_outcomes[CollectionSource.YOUTUBE].error_codes == [
        SafeSourceErrorCode.POLICY_BLOCKED
    ]


def test_worker_rejects_incomplete_execution_snapshot_before_collection():
    config = snapshot()
    config.pop("analyses")
    youtube = FakeCollector(success(CollectionSource.YOUTUBE, youtube_record()))
    news = FakeCollector(success(CollectionSource.NEWS_RSS, news_record()))
    result = CollectionAnalysisProcessor(settings(), youtube, news).process(
        type("Job", (), {"configuration_snapshot": config, "lease_lost": None})()
    )
    assert result.coverage_status == "unavailable"
    assert youtube.calls == news.calls == 0


@pytest.mark.parametrize(
    "failing_source,code",
    [
        (CollectionSource.YOUTUBE, SafeSourceErrorCode.AUTH_REQUIRED),
        (CollectionSource.YOUTUBE, SafeSourceErrorCode.POLICY_BLOCKED),
        (CollectionSource.NEWS_RSS, SafeSourceErrorCode.INVALID_FEED),
    ],
)
def test_one_required_source_failure_yields_partial_not_complete_coverage(failing_source, code):
    youtube = FakeCollector(failed(CollectionSource.YOUTUBE, code) if failing_source == CollectionSource.YOUTUBE else success(CollectionSource.YOUTUBE, youtube_record()))
    news = FakeCollector(failed(CollectionSource.NEWS_RSS, code) if failing_source == CollectionSource.NEWS_RSS else success(CollectionSource.NEWS_RSS, news_record()))
    result = CollectionAnalysisProcessor(settings(), youtube, news).process(
        type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})()
    )
    assert result.coverage_status == "partial"
    assert result.comparison_ready is False
    assert "do not treat this as a complete comparison" in result.coverage_note
    assert result.source_outcomes[failing_source].status == SourceOutcomeStatus.FAILED
    assert result.source_outcomes[failing_source].error_codes == [code]
    other_source = CollectionSource.NEWS_RSS if failing_source == CollectionSource.YOUTUBE else CollectionSource.YOUTUBE
    assert result.source_outcomes[other_source].records_used == 1
    assert result.source_outcomes[other_source].error_codes == []
    assert (youtube.calls if failing_source == CollectionSource.YOUTUBE else news.calls) == 1


def test_transient_source_error_retries_but_permanent_authentication_error_does_not():
    recovered_youtube = FakeCollector(
        failed(CollectionSource.YOUTUBE, SafeSourceErrorCode.NETWORK_ERROR),
        success(CollectionSource.YOUTUBE, youtube_record()),
    )
    processor = CollectionAnalysisProcessor(
        settings(), recovered_youtube,
        FakeCollector(success(CollectionSource.NEWS_RSS, news_record())),
    )
    result = processor.process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})())
    assert recovered_youtube.calls == 2
    assert result.source_outcomes[CollectionSource.YOUTUBE].status == SourceOutcomeStatus.SUCCESS

    permanent_youtube = FakeCollector(failed(CollectionSource.YOUTUBE, SafeSourceErrorCode.AUTH_REQUIRED))
    result = CollectionAnalysisProcessor(
        settings(), permanent_youtube,
        FakeCollector(success(CollectionSource.NEWS_RSS, news_record())),
    ).process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})())
    assert permanent_youtube.calls == 1
    assert result.source_outcomes[CollectionSource.YOUTUBE].error_codes == [SafeSourceErrorCode.AUTH_REQUIRED]


def test_unavailable_source_status_is_preserved_and_coverage_is_partial():
    unavailable = SourceOutcome(
        CollectionSource.YOUTUBE,
        SourceOutcomeStatus.UNAVAILABLE,
        (),
        (SafeSourceErrorCode.AUTH_REQUIRED,),
    )
    result = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(unavailable),
        FakeCollector(success(CollectionSource.NEWS_RSS, news_record())),
    ).process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})())
    assert result.source_outcomes[CollectionSource.YOUTUBE].status == SourceOutcomeStatus.UNAVAILABLE
    assert result.coverage_status == "partial"


def test_partial_source_results_are_retained_after_transient_retry_exhaustion():
    partial = SourceOutcome(
        CollectionSource.NEWS_RSS,
        SourceOutcomeStatus.PARTIAL,
        (news_record(),),
        (SafeSourceErrorCode.TIMEOUT,),
    )
    news = FakeCollector(partial)
    result = CollectionAnalysisProcessor(
        settings(collection_max_source_retries=1),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        news,
    ).process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})())
    assert news.calls == 2
    assert result.source_outcomes[CollectionSource.NEWS_RSS].status == SourceOutcomeStatus.PARTIAL
    assert result.source_outcomes[CollectionSource.NEWS_RSS].records_seen == 2
    assert result.source_outcomes[CollectionSource.NEWS_RSS].records_used == 1
    assert result.coverage_status == "partial"


def test_wikipedia_runs_only_when_selected_and_remains_background_only():
    wiki_record = WikipediaContextRecord("Samsung", "https://en.wikipedia.org/wiki/Samsung", 12, NOW, "Samsung is a technology company.", "https://creativecommons.org/licenses/by-sa/4.0/", NOW)
    wiki = FakeCollector(success(CollectionSource.WIKIPEDIA, wiki_record))
    processor = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        FakeCollector(success(CollectionSource.NEWS_RSS, news_record())),
        wiki,
    )
    no_wiki = processor.process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})())
    assert wiki.calls == 0
    assert CollectionSource.WIKIPEDIA not in no_wiki.source_outcomes
    with_wiki = processor.process(type("Job", (), {"configuration_snapshot": snapshot(wikipedia=True), "lease_lost": None})())
    assert wiki.calls == 1
    assert with_wiki.source_outcomes[CollectionSource.WIKIPEDIA].records_used == 1
    assert AnalysisSource.WIKIPEDIA in with_wiki.selected_sources
    assert with_wiki.analysis_summaries == []
    assert with_wiki.comparison_ready is False


def test_lease_loss_during_collection_stops_before_other_sources():
    lost = Event()

    class LoseLeaseCollector:
        def collect(self, _snapshot):
            lost.set()
            return success(CollectionSource.YOUTUBE, youtube_record())

    news = FakeCollector(success(CollectionSource.NEWS_RSS, news_record()))
    with pytest.raises(LeaseLostDuringCollection):
        CollectionAnalysisProcessor(settings(), LoseLeaseCollector(), news).process(
            type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": lost})()
        )
    assert news.calls == 0


def test_lease_loss_during_preprocessing_is_cooperative(monkeypatch):
    import app.worker.processor as processor_module

    lost = Event()

    def lose_during_preprocess(outcome, subjects, cancel_event):
        lost.set()
        return actual_preprocess(outcome, subjects, cancel_event)

    monkeypatch.setattr(processor_module, "preprocess_outcome", lose_during_preprocess)
    with pytest.raises(LeaseLostDuringCollection):
        CollectionAnalysisProcessor(
            settings(),
            FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
            FakeCollector(success(CollectionSource.NEWS_RSS, news_record())),
        ).process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": lost})())


def test_missing_or_invalid_snapshot_fails_closed_without_calling_collectors():
    youtube = FakeCollector(success(CollectionSource.YOUTUBE, youtube_record()))
    news = FakeCollector(success(CollectionSource.NEWS_RSS, news_record()))
    processor = CollectionAnalysisProcessor(settings(), youtube, news)
    for config in (None, {"configuration_version": 1}):
        result = processor.process(type("Job", (), {"configuration_snapshot": config, "lease_lost": None})())
        assert result.coverage_status == "unavailable"
        assert result.source_outcomes[CollectionSource.YOUTUBE].error_codes == [SafeSourceErrorCode.POLICY_BLOCKED]
    assert youtube.calls == news.calls == 0


class FixedEnglish:
    def detect(self, _text):
        return LanguageDecision("en", 0.99, 0.8)


class RecordingScorer:
    def __init__(self, on_score=None):
        self.seen = []
        self.on_score = on_score

    def polarity_scores(self, text):
        self.seen.append(text)
        if self.on_score:
            self.on_score()
        return {"compound": 0.7}


def rss_records():
    records = []
    for subject_name, phrase in (("Samsung", "Samsung smartphone"), ("Apple iPhone", "Apple iPhone")):
        for index in range(5):
            records.append(NewsRssArticleRecord(
                feed_url="https://feed.test/rss",
                article_url=f"https://feed.test/{subject_name.replace(' ', '-')}/{index}",
                guid=f"{subject_name}-{index}",
                publisher="Publisher",
                title=f"{phrase} report {index}",
                description=f"{phrase} delivers excellent camera results across detailed tests with reliable battery performance {index}.",
                published_at=NOW,
                retrieved_at=NOW,
                full_text=f"PRIVATE FULL ARTICLE {phrase} {index}",
                full_text_rights_reference="licensed:test",
            ))
    return records


def space_x_fixture_outcome():
    """Small deterministic RSS fixture shared by processor and persistence tests."""
    records = tuple(NewsRssArticleRecord(
        feed_url="https://feed.test/spaceflight/rss",
        article_url=f"https://news.test/spacex/report-{index}",
        guid=f"spacex-report-{index}",
        publisher=("Orbital Desk", "Launch Ledger")[index % 2],
        title=f"SpaceX launch update {index}",
        description=f"SpaceX reports a successful launch and continued work on reusable rockets, update {index}.",
        published_at=NOW - timedelta(days=index),
        retrieved_at=NOW,
    ) for index in range(6))
    return SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.SUCCESS, records)


def make_rss_analyzer(scorer=None):
    return NewsRssVaderSentimentAnalyzer(
        scorer=scorer or RecordingScorer(), language_detector=FixedEnglish()
    )


class AspectScorer:
    def polarity_scores(self, _text):
        return {"compound": 0.7}


def make_aspect_analyzer():
    return NewsRssAspectSentimentAnalyzer(AspectScorer(), FixedEnglish())


def aspect_snapshot(*, techniques=None, wikipedia=False):
    config = snapshot(wikipedia=wikipedia)
    config["analyses"]["optional_analyses"] = techniques or ["aspect_based_sentiment"]
    config["interpretation"]["subjects"][1]["aspects"] = ["camera"]
    return config


def test_processor_runs_summary_only_rss_sentiment_for_each_subject():
    scorer = RecordingScorer()
    news = FakeCollector(SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.SUCCESS, tuple(rss_records())))
    result = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        news,
        news_sentiment_analyzer=make_rss_analyzer(scorer),
    ).process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})())

    sentiments = [item for item in result.analysis_results if item.result_type == "news_rss_sentiment"]
    topics = [item for item in result.analysis_results if item.result_type == "news_rss_topic"]
    coverages = [item for item in result.analysis_results if item.result_type == "news_rss_coverage"]
    assert [(item.metadata.subject_index, item.metadata.subject_name, item.metadata.sample_count) for item in sentiments] == [
        (0, "Samsung", 5), (1, "Apple iPhone", 5),
    ]
    assert [(item.metadata.subject_index, item.metadata.subject_name, item.metadata.sample_count) for item in topics] == [
        (0, "Samsung", 5), (1, "Apple iPhone", 5),
    ]
    assert all(item.metadata.status == AnalysisRunStatus.SUCCESS for item in sentiments + topics)
    assert [(item.metadata.subject_index, item.metadata.sample_count) for item in coverages] == [(0, 5), (1, 5)]
    assert not any(item.result_type == "news_rss_aspect_sentiment" for item in result.analysis_results)
    assert not any(item.result_type == "news_rss_trend" for item in result.analysis_results)
    assert len(scorer.seen) == 10
    assert all("PRIVATE FULL ARTICLE" not in text for text in scorer.seen)
    serialized = result.model_dump_json()
    assert "PRIVATE FULL ARTICLE" not in serialized
    assert "excellent camera results" not in serialized
    validated = AnalysisJobResult.model_validate(result)
    assert len(validated.analysis_results) == 14
    assert all(item.metadata.status == AnalysisRunStatus.BLOCKED for item in validated.analysis_results if item.result_type == "youtube_policy_blocked")


def test_processor_runs_rss_trends_only_when_selected_and_keeps_subjects_separate():
    config = snapshot()
    config["analyses"]["optional_analyses"] = ["trend_analysis"]
    dated_records = []
    for subject_name, phrase in (("Samsung", "Samsung smartphone"), ("Apple iPhone", "Apple iPhone")):
        for day in range(3):
            for within_day in range(2):
                index = day * 2 + within_day
                dated_records.append(NewsRssArticleRecord(
                    feed_url="https://feed.test/rss",
                    article_url=f"https://feed.test/{subject_name.replace(' ', '-')}/{index}",
                    guid=f"trend-{subject_name}-{index}",
                    publisher="News Desk",
                    title=f"{phrase} technology report {index}",
                    description=f"{phrase} market technology review delivers detailed product analysis and results {index}.",
                    published_at=NOW + timedelta(days=day),
                    retrieved_at=NOW,
                ))
    result = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        FakeCollector(SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.SUCCESS, tuple(dated_records))),
        news_sentiment_analyzer=make_rss_analyzer(),
        news_trend_analyzer=NewsRssTrendAnalyzer(sentiment_analyzer=make_rss_analyzer()),
    ).process(type("Job", (), {"configuration_snapshot": config, "lease_lost": None})())
    trends = [item for item in result.analysis_results if item.result_type == "news_rss_trend"]
    assert [(item.metadata.subject_index, item.metadata.subject_name) for item in trends] == [
        (0, "Samsung"), (1, "Apple iPhone"),
    ]
    assert all(item.metadata.status == AnalysisRunStatus.SUCCESS for item in trends)
    assert all(item.granularity == "day" for item in trends)
    assert all(any(series.metric == "coverage_article_count" for series in item.series) for item in trends)
    assert not any(item.result_type == "news_rss_topic" for item in result.analysis_results)
    assert "market technology review delivers" not in result.model_dump_json()


@pytest.mark.parametrize(
    ("sentiment_enabled", "trend_enabled", "expected_builder_calls", "expected_trend_calls", "expected_sentiments"),
    [
        (False, True, 1, 2, 0),
        (True, True, 1, 2, 2),
        (False, False, 0, 0, 0),
    ],
    ids=["trend-only", "trend-and-sentiment", "trend-disabled"],
)
def test_rss_trend_input_preparation_respects_selected_analyses(
    monkeypatch, sentiment_enabled, trend_enabled, expected_builder_calls,
    expected_trend_calls, expected_sentiments,
):
    import app.worker.processor as processor_module

    config = snapshot()
    config["analyses"]["sentiment_enabled"] = sentiment_enabled
    config["analyses"]["optional_analyses"] = ["trend_analysis"] if trend_enabled else []
    dated_records = []
    for subject_name, phrase in (("Samsung", "Samsung smartphone"), ("Apple iPhone", "Apple iPhone")):
        for day in range(3):
            for within_day in range(2):
                index = day * 2 + within_day
                dated_records.append(NewsRssArticleRecord(
                    feed_url="https://feed.test/rss",
                    article_url=f"https://feed.test/{subject_name.replace(' ', '-')}/{index}",
                    guid=f"trend-{subject_name}-{index}",
                    publisher="News Desk",
                    title=f"{phrase} technology report {index}",
                    description=f"{phrase} market technology review delivers detailed product analysis and results {index}.",
                    published_at=NOW + timedelta(days=day),
                    retrieved_at=NOW,
                ))

    original_builder = processor_module.build_news_rss_sentiment_inputs

    class TrendSpy:
        def __init__(self):
            self.requests = []
            self.delegate = NewsRssTrendAnalyzer(sentiment_analyzer=make_rss_analyzer())

        def analyze(self, request, records, *, source_status, topic_result=None, cancel_event=None):
            self.requests.append(request)
            return self.delegate.analyze(
                request,
                records,
                source_status=source_status,
                topic_result=topic_result,
                cancel_event=cancel_event,
            )

    builder_calls = []

    def recording_builder(*args, **kwargs):
        builder_calls.append(True)
        return original_builder(*args, **kwargs)

    monkeypatch.setattr(processor_module, "build_news_rss_sentiment_inputs", recording_builder)
    trend_spy = TrendSpy()
    result = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        FakeCollector(SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.SUCCESS, tuple(dated_records))),
        news_sentiment_analyzer=make_rss_analyzer(),
        news_trend_analyzer=trend_spy,
    ).process(type("Job", (), {"configuration_snapshot": config, "lease_lost": None})())

    assert len(builder_calls) == expected_builder_calls
    assert len(trend_spy.requests) == expected_trend_calls
    assert all(request.samples for request in trend_spy.requests)
    trend_results = [item for item in result.analysis_results if item.result_type == "news_rss_trend"]
    sentiment_results = [item for item in result.analysis_results if item.result_type == "news_rss_sentiment"]
    assert len(trend_results) == expected_trend_calls
    assert len(sentiment_results) == expected_sentiments
    if trend_enabled:
        assert all(item.metadata.status == AnalysisRunStatus.SUCCESS for item in trend_results)
    else:
        assert not trend_results


def test_deterministic_rss_fixture_runs_through_trend_only_processor_pipeline(monkeypatch):
    import app.worker.processor as processor_module

    rss_outcome = space_x_fixture_outcome()
    records = rss_outcome.records
    assert len(records) == 6

    config = snapshot()
    config["interpretation"]["original_query"] = "SpaceX news coverage"
    config["interpretation"]["intent"] = "general_information"
    config["interpretation"]["subjects"] = [{
        "name": "SpaceX",
        "subject_type": "company_or_brand",
        "aliases": ["Space X"],
        "confidence": 1.0,
        "context": None,
        "aspects": [],
    }]
    config["interpretation"]["comparison_relationships"] = []
    config["analyses"]["sentiment_enabled"] = False
    config["analyses"]["engagement_enabled"] = False
    config["analyses"]["optional_analyses"] = ["trend_analysis"]

    rss_collector = FakeCollector(rss_outcome)
    preprocessing_calls = []
    actual_processor_preprocess = processor_module.preprocess_outcome

    def record_preprocessing(outcome, subjects, cancel_event=None):
        processed = actual_processor_preprocess(outcome, subjects, cancel_event)
        preprocessing_calls.append((outcome.source, len(outcome.records), len(processed.preprocessing.records)))
        return processed

    monkeypatch.setattr(processor_module, "preprocess_outcome", record_preprocessing)

    class TrendSpy:
        def __init__(self):
            self.requests = []
            self.analyzer = NewsRssTrendAnalyzer()

        def analyze(self, request, source_records, *, source_status, topic_result=None, cancel_event=None):
            self.requests.append((request, tuple(source_records)))
            return self.analyzer.analyze(
                request,
                source_records,
                source_status=source_status,
                topic_result=topic_result,
                cancel_event=cancel_event,
            )

    trend_spy = TrendSpy()
    result = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        rss_collector,
        news_trend_analyzer=trend_spy,
    ).process(type("Job", (), {"configuration_snapshot": config, "lease_lost": None})())

    # Collection -> the production preprocessing function -> the real trend
    # analyzer -> the typed AnalysisJobResult contract.
    assert rss_collector.calls == 1
    assert (CollectionSource.NEWS_RSS, 6, 6) in preprocessing_calls
    assert sum(item[0] == CollectionSource.NEWS_RSS for item in preprocessing_calls) == 1
    assert len(trend_spy.requests) == 1
    request, trend_records = trend_spy.requests[0]
    assert request.scope.subject_name == "SpaceX"
    assert len(request.samples) == len(trend_records) == 6

    typed_result = AnalysisJobResult.model_validate(result)
    trend_results = [item for item in typed_result.analysis_results if item.result_type == "news_rss_trend"]
    assert len(trend_results) == 1
    assert trend_results[0].metadata.status == AnalysisRunStatus.SUCCESS
    assert trend_results[0].metadata.sample_count == 6
    assert not any(item.result_type == "news_rss_sentiment" for item in typed_result.analysis_results)
    assert any(
        item.result_type == "news_rss_coverage"
        and item.metadata.subject_name == "SpaceX"
        and item.metadata.sample_count == 6
        for item in typed_result.analysis_results
    )
    serialized = typed_result.model_dump_json()
    for record in records:
        if record.title:
            assert record.title not in serialized
        if record.description:
            assert record.description not in serialized


def test_deterministic_rss_fixture_runs_all_selected_analyses_through_processor(monkeypatch):
    import app.worker.processor as processor_module

    rss_outcome = space_x_fixture_outcome()
    records = rss_outcome.records
    assert len(records) == 6

    config = snapshot()
    config["interpretation"]["original_query"] = "SpaceX news coverage"
    config["interpretation"]["intent"] = "general_information"
    config["interpretation"]["subjects"] = [{
        "name": "SpaceX",
        "subject_type": "company_or_brand",
        "aliases": ["Space X"],
        "confidence": 1.0,
        "context": None,
        "aspects": [],
    }]
    config["interpretation"]["comparison_relationships"] = []
    config["analyses"].update({
        "sentiment_enabled": True,
        "engagement_enabled": True,
        "optional_analyses": [
            "topic_analysis",
            "aspect_based_sentiment",
            "trend_analysis",
        ],
    })

    rss_collector = FakeCollector(rss_outcome)
    preprocessing_calls = []
    actual_processor_preprocess = processor_module.preprocess_outcome

    def record_preprocessing(outcome, subjects, cancel_event=None):
        processed = actual_processor_preprocess(outcome, subjects, cancel_event)
        preprocessing_calls.append((outcome.source, len(outcome.records), len(processed.preprocessing.records)))
        return processed

    monkeypatch.setattr(processor_module, "preprocess_outcome", record_preprocessing)
    processor_result = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        rss_collector,
    ).process(type("Job", (), {"configuration_snapshot": config, "lease_lost": None})())

    assert rss_collector.calls == 1
    assert (CollectionSource.NEWS_RSS, 6, 6) in preprocessing_calls
    typed_result = AnalysisJobResult.model_validate(processor_result)
    rss_results = [
        item for item in typed_result.analysis_results
        if item.source == CollectionSource.NEWS_RSS
    ]
    by_type = {item.result_type: item for item in rss_results}
    assert set(by_type) == {
        "news_rss_sentiment",
        "news_rss_engagement_unavailable",
        "news_rss_topic",
        "news_rss_aspect_sentiment",
        "news_rss_coverage",
        "news_rss_trend",
    }

    for result_type in (
        "news_rss_sentiment", "news_rss_topic", "news_rss_coverage", "news_rss_trend",
    ):
        assert by_type[result_type].metadata.status == AnalysisRunStatus.SUCCESS
        assert by_type[result_type].metadata.sample_count == 6
    assert by_type["news_rss_sentiment"].metadata.coverage.value == "complete"
    assert {item.value for item in by_type["news_rss_sentiment"].metadata.limitations} == {
        "sampled_data_not_population", "summary_only",
    }
    assert by_type["news_rss_topic"].metadata.coverage.value == "complete"
    assert {item.value for item in by_type["news_rss_topic"].metadata.limitations} == {
        "sampled_data_not_population", "summary_only",
    }
    assert by_type["news_rss_coverage"].metadata.coverage.value == "complete"
    assert by_type["news_rss_coverage"].metadata.limitations == []
    assert by_type["news_rss_trend"].metadata.coverage.value == "complete"
    assert {item.value for item in by_type["news_rss_trend"].metadata.limitations} == {
        "sampled_data_not_population",
    }

    engagement = by_type["news_rss_engagement_unavailable"]
    assert engagement.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert engagement.metadata.coverage.value == "unavailable"
    assert engagement.metadata.sample_count == 0
    assert [item.value for item in engagement.metadata.limitations] == ["metrics_not_provided_by_source"]
    assert engagement.unavailable_reason == "rss_feeds_do_not_provide_audience_engagement_metrics"

    aspect = by_type["news_rss_aspect_sentiment"]
    assert aspect.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert aspect.metadata.coverage.value == "unavailable"
    assert aspect.metadata.sample_count == 0
    assert [item.value for item in aspect.metadata.limitations] == ["summary_only"]
    assert aspect.aspects == []

    serialized = typed_result.model_dump_json()
    for record in records:
        if record.title:
            assert record.title not in serialized
        if record.description:
            assert record.description not in serialized


def test_partial_rss_collection_cannot_produce_complete_sentiment_coverage():
    partial = SourceOutcome(
        CollectionSource.NEWS_RSS,
        SourceOutcomeStatus.PARTIAL,
        tuple(rss_records()),
        (SafeSourceErrorCode.INVALID_FEED,),
    )
    result = CollectionAnalysisProcessor(
        settings(collection_max_source_retries=0),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        FakeCollector(partial),
        news_sentiment_analyzer=make_rss_analyzer(),
    ).process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})())
    rss_results = [item for item in result.analysis_results if item.source == CollectionSource.NEWS_RSS]
    assert all(
        item.metadata.status == AnalysisRunStatus.PARTIAL
        for item in rss_results if item.result_type != "news_rss_engagement_unavailable"
    )
    assert all(
        item.metadata.coverage.value == "partial"
        for item in rss_results if item.result_type != "news_rss_engagement_unavailable"
    )
    assert all(
        item.metadata.status == AnalysisRunStatus.UNAVAILABLE
        for item in rss_results if item.result_type == "news_rss_engagement_unavailable"
    )
    assert all(item.metadata.status == AnalysisRunStatus.BLOCKED for item in result.analysis_results if item.result_type == "youtube_policy_blocked")


def test_aspect_analysis_runs_only_when_selected_and_stays_subject_scoped():
    config = aspect_snapshot()
    result = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        FakeCollector(SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.SUCCESS, tuple(rss_records()))),
        news_aspect_analyzer=make_aspect_analyzer(),
    ).process(type("Job", (), {"configuration_snapshot": config, "lease_lost": None})())
    aspects = [item for item in result.analysis_results if item.result_type == "news_rss_aspect_sentiment"]
    topics = [item for item in result.analysis_results if item.result_type == "news_rss_topic"]
    assert len(aspects) == 2
    assert topics == []
    assert [(item.metadata.subject_index, item.metadata.subject_name) for item in aspects] == [
        (0, "Samsung"), (1, "Apple iPhone"),
    ]
    assert all(item.metadata.status == AnalysisRunStatus.SUCCESS for item in aspects)
    assert all(len(item.aspects) == 1 and item.aspects[0].distribution.positive_count == 5 for item in aspects)


def test_partial_rss_source_marks_aspect_result_partial():
    partial = SourceOutcome(
        CollectionSource.NEWS_RSS,
        SourceOutcomeStatus.PARTIAL,
        tuple(rss_records()),
        (SafeSourceErrorCode.INVALID_FEED,),
    )
    result = CollectionAnalysisProcessor(
        settings(collection_max_source_retries=0),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        FakeCollector(partial),
        news_aspect_analyzer=make_aspect_analyzer(),
    ).process(type("Job", (), {"configuration_snapshot": aspect_snapshot(), "lease_lost": None})())
    aspects = [item for item in result.analysis_results if item.result_type == "news_rss_aspect_sentiment"]
    assert all(item.metadata.status == AnalysisRunStatus.PARTIAL for item in aspects)


def test_aspect_analysis_stops_cooperatively_on_lease_loss():
    lost = Event()

    class LoseLeaseAspectAnalyzer:
        def analyze(self, request, *, cancel_event=None):
            lost.set()
            raise AnalysisCancelled("lease lost in aspect analysis")

    with pytest.raises(LeaseLostDuringCollection):
        CollectionAnalysisProcessor(
            settings(),
            FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
            FakeCollector(SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.SUCCESS, tuple(rss_records()))),
            news_aspect_analyzer=LoseLeaseAspectAnalyzer(),
        ).process(type("Job", (), {"configuration_snapshot": aspect_snapshot(), "lease_lost": lost})())


@pytest.mark.parametrize("status", [SourceOutcomeStatus.FAILED, SourceOutcomeStatus.UNAVAILABLE, SourceOutcomeStatus.SUCCESS])
def test_failed_unavailable_and_empty_rss_outcomes_have_unavailable_sentiment(status):
    class NeverCalledAnalyzer:
        def analyze(self, *_args, **_kwargs):
            raise AssertionError("Empty subject inputs must bypass analyzer initialization and invocation.")

    errors = (SafeSourceErrorCode.INVALID_FEED,) if status != SourceOutcomeStatus.SUCCESS else ()
    empty = SourceOutcome(CollectionSource.NEWS_RSS, status, (), errors)
    result = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        FakeCollector(empty),
        news_sentiment_analyzer=NeverCalledAnalyzer(),
    ).process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})())
    assert len(result.analysis_results) == 14
    coverage_expected = AnalysisRunStatus.FAILED if status == SourceOutcomeStatus.FAILED else AnalysisRunStatus.UNAVAILABLE
    assert all(
        item.metadata.status == (coverage_expected if item.result_type == "news_rss_coverage" else AnalysisRunStatus.UNAVAILABLE)
        for item in result.analysis_results if item.source == CollectionSource.NEWS_RSS
    )
    assert all(item.metadata.status == AnalysisRunStatus.BLOCKED for item in result.analysis_results if item.result_type == "youtube_policy_blocked")
    sentiment_results = [item for item in result.analysis_results if item.result_type == "news_rss_sentiment"]
    assert all(item.distribution is None and item.metadata.sample_count == 0 for item in sentiment_results)
    assert all(not item.topics for item in result.analysis_results if item.result_type == "news_rss_topic")


def test_empty_rss_input_does_not_construct_default_analyzer(monkeypatch):
    import app.worker.processor as processor_module

    def forbidden_constructor():
        raise AssertionError("VADER/Lingua should not initialize for empty inputs.")

    monkeypatch.setattr(processor_module, "NewsRssVaderSentimentAnalyzer", forbidden_constructor)
    result = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        FakeCollector(SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.UNAVAILABLE, ())),
    ).process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})())
    assert all(item.metadata.status == AnalysisRunStatus.UNAVAILABLE for item in result.analysis_results if item.source == CollectionSource.NEWS_RSS)
    assert all(item.metadata.status == AnalysisRunStatus.BLOCKED for item in result.analysis_results if item.result_type == "youtube_policy_blocked")


def test_topic_lease_loss_is_translated_to_worker_cancellation():
    lost = Event()

    class LoseDuringTopics:
        def analyze(self, request, *, cancel_event=None):
            lost.set()
            raise AnalysisCancelled("lease lost in topic pass")

    processor = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        FakeCollector(SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.SUCCESS, tuple(rss_records()))),
        news_sentiment_analyzer=make_rss_analyzer(),
        news_topic_analyzer=LoseDuringTopics(),
    )
    with pytest.raises(LeaseLostDuringCollection):
        processor.process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": lost})())


def test_analyzer_input_validation_failure_does_not_escape_to_job_retry(monkeypatch):
    import app.worker.processor as processor_module

    def invalid_builder(*_args, **_kwargs):
        raise ValueError("invalid analyzer input details")

    monkeypatch.setattr(processor_module, "build_news_rss_sentiment_inputs", invalid_builder)
    news = FakeCollector(success(CollectionSource.NEWS_RSS, rss_records()[0]))
    result = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        news,
    ).process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})())
    assert news.calls == 1
    assert len(result.analysis_results) == 14
    assert all(
        item.metadata.status == AnalysisRunStatus.FAILED
        for item in result.analysis_results
        if item.source == CollectionSource.NEWS_RSS
        and item.result_type not in {"news_rss_coverage", "news_rss_engagement_unavailable"}
    )
    coverage = [item for item in result.analysis_results if item.result_type == "news_rss_coverage"]
    assert [item.metadata.status for item in coverage] == [AnalysisRunStatus.PARTIAL, AnalysisRunStatus.UNAVAILABLE]


def test_preprocessing_dropped_duplicates_are_counted_once_per_subject():
    record = rss_records()[0]
    duplicate = NewsRssArticleRecord(
        feed_url=record.feed_url,
        article_url=record.article_url,
        guid=record.guid,
        publisher=record.publisher,
        title=record.title,
        description=record.description,
        published_at=record.published_at,
        retrieved_at=record.retrieved_at,
        full_text=record.full_text,
        full_text_rights_reference=record.full_text_rights_reference,
    )
    news = FakeCollector(SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.SUCCESS, (record, duplicate)))
    result = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        news,
        news_sentiment_analyzer=make_rss_analyzer(),
    ).process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})())
    samsung_result = next(
        item for item in result.analysis_results
        if item.result_type == "news_rss_sentiment" and item.metadata.subject_index == 0
    )
    duplicate_counts = [entry.count for entry in samsung_result.exclusions if entry.reason == AnalysisExclusionReason.DUPLICATE]
    assert duplicate_counts == [1]
    assert samsung_result.metadata.records_seen == samsung_result.metadata.sample_count + 1


def test_analyzer_failure_does_not_retry_source_collection(caplog):
    class BrokenAnalyzer:
        def analyze(self, _request, *, cancel_event=None):
            raise RuntimeError("internal analyzer detail")

    news = FakeCollector(success(CollectionSource.NEWS_RSS, rss_records()[0]))
    result = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        news,
        news_sentiment_analyzer=BrokenAnalyzer(),
    ).process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})())
    assert news.calls == 1
    sentiment = [item for item in result.analysis_results if item.result_type == "news_rss_sentiment"]
    assert sentiment[0].metadata.status == AnalysisRunStatus.FAILED
    assert sentiment[1].metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert "internal analyzer detail" not in result.model_dump_json()
    assert "internal analyzer detail" not in caplog.text


def test_lease_loss_during_rss_scoring_stops_before_next_sample():
    lost = Event()
    scorer = RecordingScorer(on_score=lost.set)
    processor = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        FakeCollector(SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.SUCCESS, tuple(rss_records()))),
        news_sentiment_analyzer=make_rss_analyzer(scorer),
    )
    with pytest.raises(LeaseLostDuringCollection):
        processor.process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": lost})())
    assert len(scorer.seen) == 1


def test_worker_persists_only_allowlisted_counts_and_never_raw_source_text(auth_context):
    with auth_context["sessions"]() as session:
        user = User(name="Collector Test", email="collector-test@example.com", password_hash="unused", is_verified=True)
        session.add(user)
        session.flush()
        job = AnalysisJob(
            user_id=user.id,
            query="Compare Samsung and Apple",
            confirmed_query="Compare Samsung and Apple",
            status="pending",
                configuration_snapshot=aspect_snapshot(techniques=["topic_analysis", "aspect_based_sentiment"], wikipedia=True),
            source_config={"selected_sources": ["youtube", "news_rss"]},
            technique_config={},
        )
        session.add(job)
        session.commit()
        job_id = job.id

    processor = CollectionAnalysisProcessor(
        auth_context["settings"],
        FakeCollector(SourceOutcome(CollectionSource.YOUTUBE, SourceOutcomeStatus.SUCCESS, (
            youtube_record(),
            YouTubeCommentRecord("comment-1", "video-1", "Samsung camera raw comment must remain temporary", NOW, None, 1, NOW),
        ))),
        FakeCollector(SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.SUCCESS, tuple(rss_records()))),
        FakeCollector(success(CollectionSource.WIKIPEDIA, WikipediaContextRecord(
            "Samsung", "https://en.wikipedia.org/wiki/Samsung", 12, NOW,
            "Raw Wikipedia context must remain temporary", "https://creativecommons.org/licenses/by-sa/4.0/", NOW,
        ))),
        news_sentiment_analyzer=type("OneSubjectFailure", (), {
            "analyze": lambda _self, request, *, cancel_event=None: (
                (_ for _ in ()).throw(RuntimeError("private analyzer failure detail"))
                if request.scope.subject_index == 1
                else make_rss_analyzer().analyze(request, cancel_event=cancel_event)
            )
        })(),
        news_aspect_analyzer=make_aspect_analyzer(),
    )
    assert AnalysisWorker(auth_context["sessions"], auth_context["settings"], processor).process_one()
    with auth_context["sessions"]() as session:
        result = session.scalar(select(AnalysisResult).where(AnalysisResult.job_id == job_id))
        assert result is not None
        serialized = str(result.result_json)
        assert "Raw video description" not in serialized
        assert "Raw RSS summary" not in serialized
        assert "raw comment must remain temporary" not in serialized
        assert "Raw Wikipedia context" not in serialized
        assert "PRIVATE FULL ARTICLE" not in serialized
        assert "excellent camera results" not in serialized
        assert "private analyzer failure detail" not in serialized
        assert {key: (value["status"], value["records_used"]) for key, value in result.result_json["source_outcomes"].items()} == {
            "youtube": ("success", 1), "news_rss": ("success", 10), "wikipedia": ("success", 1)
        }
        analyses = result.result_json["analysis_results"]
        assert len(analyses) == 18
        assert len([item for item in analyses if item["result_type"] == "youtube_policy_blocked"]) == 8
        rss_engagement = [item for item in analyses if item["result_type"] == "news_rss_engagement_unavailable"]
        assert len(rss_engagement) == 2
        assert all(item["metadata"]["status"] == "unavailable" for item in rss_engagement)
        sentiment_results = [item for item in analyses if item["result_type"] == "news_rss_sentiment"]
        topic_results = [item for item in analyses if item["result_type"] == "news_rss_topic"]
        aspect_results = [item for item in analyses if item["result_type"] == "news_rss_aspect_sentiment"]
        coverage_results = [item for item in analyses if item["result_type"] == "news_rss_coverage"]
        assert sentiment_results[0]["metadata"]["subject_index"] == 0
        assert sentiment_results[0]["metadata"]["status"] == "success"
        assert sentiment_results[0]["metadata"]["sample_count"] == 5
        assert sentiment_results[0]["distribution"] == {
            "positive_count": 5,
            "neutral_count": 0,
            "negative_count": 0,
            "positive_share": 1.0,
            "neutral_share": 0.0,
            "negative_share": 0.0,
        }
        assert sentiment_results[1]["metadata"]["status"] == "failed"
        assert topic_results[0]["metadata"]["status"] == "success"
        assert topic_results[0]["metadata"]["sample_count"] == 5
        assert topic_results[0]["topics"]
        assert len(aspect_results) == 2
        assert aspect_results[0]["metadata"]["status"] == "success"
        assert aspect_results[0]["metadata"]["sample_count"] == 5
        assert aspect_results[0]["aspects"][0]["distribution"]["positive_count"] == 5
        assert len(coverage_results) == 2
        coverage = coverage_results[0]
        assert coverage["metadata"]["subject_index"] == 0
        assert coverage["metadata"]["status"] == "partial"
        assert coverage["metadata"]["sample_count"] == 5
        assert coverage["metadata"]["content_basis"] == "news_rss_article_metadata"
        assert coverage["publishers"][0]["article_count"] == 5
        assert coverage["dated_article_count"] == 5
        assert "PRIVATE FULL ARTICLE" not in str(coverage)
        assert result.result_json["coverage_status"] == "complete"
        assert result.result_json["comparison_ready"] is False


def test_worker_persists_all_six_fixture_rss_results_without_raw_article_content(auth_context):
    rss_outcome = space_x_fixture_outcome()
    records = rss_outcome.records
    assert len(records) == 6

    config = snapshot()
    config["interpretation"]["original_query"] = "SpaceX news coverage"
    config["interpretation"]["intent"] = "general_information"
    config["interpretation"]["subjects"] = [{
        "name": "SpaceX",
        "subject_type": "company_or_brand",
        "aliases": ["Space X"],
        "confidence": 1.0,
        "context": None,
        "aspects": [],
    }]
    config["interpretation"]["comparison_relationships"] = []
    config["analyses"].update({
        "sentiment_enabled": True,
        "engagement_enabled": True,
        "optional_analyses": [
            "topic_analysis",
            "aspect_based_sentiment",
            "trend_analysis",
        ],
    })

    class LocalSummaryService:
        def summarize(self, evidence):
            return rule_based_summary(evidence, "not_configured")

    with auth_context["sessions"]() as session:
        user = User(
            name="RSS Worker Persistence Test",
            email="rss-worker-persistence-test@example.com",
            password_hash="unused-test-hash",
            is_verified=True,
        )
        session.add(user)
        session.flush()
        job = AnalysisJob(
            user_id=user.id,
            query="SpaceX news coverage",
            confirmed_query="SpaceX news coverage",
            status="pending",
            source_config={"selected_sources": ["youtube", "news_rss"]},
            technique_config=config["analyses"],
            configuration_snapshot=config,
        )
        session.add(job)
        session.commit()
        job_id = job.id

    processor = CollectionAnalysisProcessor(
        auth_context["settings"],
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        FakeCollector(rss_outcome),
        summary_service=LocalSummaryService(),
    )
    worker = AnalysisWorker(auth_context["sessions"], auth_context["settings"], processor)
    assert worker.process_one() is True

    with auth_context["sessions"]() as session:
        saved = session.scalar(select(AnalysisResult).where(AnalysisResult.job_id == job_id))
        assert saved is not None
        persisted_json = saved.result_json
    restored = AnalysisJobResult.model_validate(persisted_json)
    rss_results = [item for item in restored.analysis_results if item.source == CollectionSource.NEWS_RSS]
    by_type = {item.result_type: item for item in rss_results}
    assert set(by_type) == {
        "news_rss_sentiment",
        "news_rss_engagement_unavailable",
        "news_rss_topic",
        "news_rss_aspect_sentiment",
        "news_rss_coverage",
        "news_rss_trend",
    }

    expected_metadata = {
        "news_rss_sentiment": ("success", "complete", {"sampled_data_not_population", "summary_only"}, 6),
        "news_rss_engagement_unavailable": ("unavailable", "unavailable", {"metrics_not_provided_by_source"}, 0),
        "news_rss_topic": ("success", "complete", {"sampled_data_not_population", "summary_only"}, 6),
        "news_rss_aspect_sentiment": ("unavailable", "unavailable", {"summary_only"}, 0),
        "news_rss_coverage": ("success", "complete", set(), 6),
        "news_rss_trend": ("success", "complete", {"sampled_data_not_population"}, 6),
    }
    for result_type, result in by_type.items():
        status, completeness, limitations, sample_count = expected_metadata[result_type]
        assert result.metadata.status.value == status
        assert result.metadata.coverage.value == completeness
        assert {item.value for item in result.metadata.limitations} == limitations
        assert result.metadata.sample_count == sample_count

    engagement = by_type["news_rss_engagement_unavailable"]
    assert engagement.unavailable_reason == "rss_feeds_do_not_provide_audience_engagement_metrics"
    assert not any(hasattr(engagement, name) for name in ("likes", "comments", "views"))
    aspect = by_type["news_rss_aspect_sentiment"]
    assert aspect.aspects == []
    assert aspect.metadata.records_seen == 6

    serialized = json.dumps(persisted_json, ensure_ascii=False)
    for record in records:
        if record.title:
            assert record.title not in serialized
        if record.description:
            assert record.description not in serialized
        if record.full_text:
            assert record.full_text not in serialized
    assert "full_text" not in serialized


def test_youtube_analysis_is_blocked_before_comment_preprocessing_without_approval():
    class NeverCalledAnalyzer:
        def analyze(self, *_args, **_kwargs):
            raise AssertionError("Denied YouTube sentiment must not invoke an analyzer.")

    comments = tuple(
        YouTubeCommentRecord(f"comment-{i}", "video-1", f"Samsung excellent camera quality and clear useful results {i}", NOW, None, 0, NOW)
        for i in range(5)
    )
    result = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(SourceOutcome(CollectionSource.YOUTUBE, SourceOutcomeStatus.SUCCESS, (youtube_record(), *comments))),
        FakeCollector(SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.UNAVAILABLE, ())),
        youtube_sentiment_analyzer=NeverCalledAnalyzer(),
    ).process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})())
    blocked = [item for item in result.analysis_results if item.result_type == "youtube_policy_blocked"]
    assert len(blocked) == 6
    assert all(item.metadata.status == AnalysisRunStatus.BLOCKED for item in blocked)
    serialized = result.model_dump_json()
    assert "comment-0" not in serialized
    assert "excellent camera quality" not in serialized
    assert result.analysis_summaries == []


def test_approved_youtube_sentiment_runs_subject_scoped_and_persists_aggregates_only():
    class Verifier:
        def verify(self, _evidence):
            return True

    class EnglishDetector:
        def detect(self, _text):
            return LanguageDecision("en", 0.99, 0.8)

    class Scorer:
        def polarity_scores(self, text):
            return {"compound": 0.8 if "excellent" in text else -0.8}

    valid_now = datetime.now(timezone.utc)
    evidence = YouTubeExternalApprovalEvidence(
        authority="youtube_api_services", case_reference="mock-external-evidence",
        client_id="client", project_id="project", status=YouTubeApprovalStatus.APPROVED,
        permitted_uses=frozenset({
            YouTubePolicyUse.COMMENT_COLLECTION, YouTubePolicyUse.SENTIMENT,
            YouTubePolicyUse.CROSS_CHANNEL_AGGREGATION,
        }), signed_evidence="mocked-evidence-for-test-only-1234567890",
        valid_from=valid_now - timedelta(days=1), expires_at=valid_now + timedelta(days=1),
    )
    gate = YouTubeDerivedMetricsPolicyGate(Verifier(), client_id="client", project_id="project")
    comments = []
    for index in range(5):
        comments.append(YouTubeCommentRecord(
            f"samsung-{index}", "video-1",
            f"Samsung excellent camera quality gives a very clear and useful experience {index}",
            NOW, None, 0, NOW,
        ))
        comments.append(YouTubeCommentRecord(
            f"apple-{index}", "video-2",
            f"Apple iPhone awful camera quality gives a very poor and frustrating experience {index}",
            NOW, None, 0, NOW,
        ))
    processor = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(SourceOutcome(CollectionSource.YOUTUBE, SourceOutcomeStatus.SUCCESS, (youtube_record(), *comments))),
        FakeCollector(SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.UNAVAILABLE, ())),
        youtube_policy_gate=gate,
        youtube_approval_evidence=evidence,
        youtube_sentiment_analyzer=YouTubeCommentSentimentAnalyzer(Scorer(), EnglishDetector()),
    )
    result = processor.process(type("Job", (), {"configuration_snapshot": snapshot(), "lease_lost": None})())
    sentiments = [item for item in result.analysis_results if item.result_type == "youtube_sentiment"]
    assert [(item.metadata.subject_index, item.metadata.sample_count) for item in sentiments] == [(0, 5), (1, 5)]
    assert [item.distribution.positive_count for item in sentiments] == [5, 0]
    assert [item.distribution.negative_count for item in sentiments] == [0, 5]
    assert len(result.analysis_summaries) == 2
    serialized = result.model_dump_json()
    assert "samsung-0" in serialized and "apple-0" in serialized
    by_subject = {item.metadata.subject_index: item for item in sentiments}
    assert {row.comment_id for row in by_subject[0].comment_results
            if row.status.value == "scored"} == {
        f"samsung-{index}" for index in range(5)
    }
    assert {row.comment_id for row in by_subject[1].comment_results
            if row.status.value == "scored"} == {
        f"apple-{index}" for index in range(5)
    }
    assert all(row.subject_index == subject_index for subject_index, result_item in by_subject.items()
               for row in result_item.comment_results)
    assert all(row.relevance_status == "IRRELEVANT" for row in by_subject[0].comment_results
               if row.comment_id.startswith("apple-"))
    assert all(row.relevance_status == "UNCERTAIN" for row in by_subject[1].comment_results
               if row.comment_id.startswith("samsung-"))
    assert all(text not in serialized for text in (
        "Samsung excellent camera quality gives a very clear and useful experience",
        "Apple iPhone awful camera quality gives a very poor and frustrating experience",
    ))
    assert "Samsung excellent camera" not in serialized
    assert "Apple iPhone awful camera" not in serialized


@pytest.mark.parametrize("indic_selected", [False, True])
def test_worker_runs_selected_indic_analysis_separately_from_vader(monkeypatch, indic_selected):
    import app.analysis.youtube_sentiment as sentiment_module

    class Verifier:
        def verify(self, _evidence):
            return True

    class EnglishDetector:
        def detect(self, _text):
            return LanguageDecision("en", 0.99, 0.8)

    class LocalClassifier:
        cfg = {"version": "worker-test-v1"}
        device = "cpu"

        def classify(self, text):
            label = "negative" if "awful" in text else "positive"
            return {
                "label": label,
                "scores": {"positive": 0.05, "negative": 0.9, "neutral": 0.05}
                if label == "negative" else {"positive": 0.9, "negative": 0.05, "neutral": 0.05},
                "truncated": False,
            }

    model_load_calls = []

    def load_model():
        model_load_calls.append(True)
        return LocalClassifier()

    monkeypatch.setattr(sentiment_module, "load_indic_36m_classifier", load_model)
    monkeypatch.setattr(sentiment_module, "OfflineLinguaLanguageDetector", EnglishDetector)
    valid_now = datetime.now(timezone.utc)
    evidence = YouTubeExternalApprovalEvidence(
        authority="youtube_api_services", case_reference="indic-worker-mock-evidence",
        client_id="client", project_id="project", status=YouTubeApprovalStatus.APPROVED,
        permitted_uses=frozenset({
            YouTubePolicyUse.COMMENT_COLLECTION, YouTubePolicyUse.SENTIMENT,
            YouTubePolicyUse.CROSS_CHANNEL_AGGREGATION,
        }), signed_evidence="mocked-indic-worker-evidence-1234567890",
        valid_from=valid_now - timedelta(days=1), expires_at=valid_now + timedelta(days=1),
    )
    config = snapshot()
    config["analyses"]["optional_analyses"] = (
        ["multilingual_sentiment_analysis"] if indic_selected else []
    )
    config["analyses"]["engagement_enabled"] = False
    comments = [
        YouTubeCommentRecord(
            f"samsung-{index}", "video-1",
            f"Samsung excellent camera quality gives a very clear and useful experience {index}",
            NOW, None, 0, NOW,
        )
        for index in range(5)
    ] + [
        YouTubeCommentRecord(
            f"apple-{index}", "video-2",
            f"Apple iPhone awful camera quality gives a very poor and frustrating experience {index}",
            NOW, None, 0, NOW,
        )
        for index in range(5)
    ]
    processor = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(SourceOutcome(CollectionSource.YOUTUBE, SourceOutcomeStatus.SUCCESS,
                                    (youtube_record(), *comments))),
        FakeCollector(SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.UNAVAILABLE, ())),
        youtube_policy_gate=YouTubeDerivedMetricsPolicyGate(Verifier(), client_id="client", project_id="project"),
        youtube_approval_evidence=evidence,
    )

    result = processor.process(type("Job", (), {"configuration_snapshot": config, "lease_lost": None})())

    sentiments = [item for item in result.analysis_results if item.result_type == "youtube_sentiment"]
    indic_sentiments = [item for item in result.analysis_results if item.result_type == "youtube_indic_sentiment"]
    assert [(item.metadata.subject_index, item.metadata.sample_count) for item in sentiments] == [(0, 5), (1, 5)]
    assert [(item.metadata.subject_index, item.metadata.sample_count) for item in indic_sentiments] == (
        [(0, 5), (1, 5)] if indic_selected else []
    )
    assert len(model_load_calls) == (1 if indic_selected else 0)
    assert all(item.metadata.method == "vader_compound_three_class" for item in sentiments)
    assert all(item.metadata.method == "indic_36m_three_class" for item in indic_sentiments)
    assert [
        [trace.comment_id for trace in item.comment_results if trace.status.value == "scored"]
        for item in indic_sentiments
    ] == (
        [
        [f"samsung-{index}" for index in range(5)], [f"apple-{index}" for index in range(5)],
        ] if indic_selected else []
    )
    assert all(len(item.comment_results) == 10 for item in sentiments)
    serialized = result.model_dump_json()
    assert "Samsung excellent camera" not in serialized
    assert "Apple iPhone awful camera" not in serialized


def test_multi_subject_rss_analysis_keeps_records_and_results_separate(monkeypatch):
    import app.worker.processor as processor_module

    config = snapshot()
    config["interpretation"]["original_query"] = "SpaceX and Samsung news coverage"
    config["interpretation"]["subjects"] = [
        {"name": "SpaceX", "subject_type": "company_or_brand", "context": "rocket launches", "aspects": []},
        {"name": "Samsung", "subject_type": "company_or_brand", "context": "smartphones", "aspects": []},
    ]
    config["interpretation"]["comparison_relationships"] = []
    config["analyses"]["optional_analyses"] = ["topic_analysis", "trend_analysis"]

    articles = []
    expected_subject_by_guid = {}
    raw_texts = []
    for subject_name, unique_terms in (
        ("SpaceX", "rocket launch reusable orbital vehicle mission operations"),
        ("Samsung", "smartphone display camera battery device mobile hardware"),
    ):
        for index in range(6):
            day = index // 2
            title = f"{subject_name} {subject_name.upper()}RAWARTICLETITLE{index} {unique_terms}"
            summary = (
                f"{subject_name} {subject_name.upper()}RAWSUMMARY{index} {unique_terms}."
            )
            guid = f"multi-{subject_name.casefold()}-{index}"
            articles.append(NewsRssArticleRecord(
                feed_url=f"https://feed.test/{subject_name.casefold()}.xml",
                article_url=f"https://feed.test/{subject_name.casefold()}/{index}",
                guid=guid,
                publisher=f"{subject_name} Publisher",
                title=title,
                description=summary,
                published_at=NOW + timedelta(days=day),
                retrieved_at=NOW,
            ))
            expected_subject_by_guid[guid] = subject_name
            raw_texts.extend((title, summary))

    preprocessing_observations = []
    actual_preprocess_outcome = processor_module.preprocess_outcome

    def record_preprocessing(outcome, subjects, cancel_event=None):
        processed = actual_preprocess_outcome(outcome, subjects, cancel_event)
        if outcome.source == CollectionSource.NEWS_RSS:
            preprocessing_observations.extend(
                (record.source_record.guid, tuple(item.subject_index for item in record.relevance))
                for record in processed.preprocessing.records
            )
        return processed

    monkeypatch.setattr(processor_module, "preprocess_outcome", record_preprocessing)

    class SubjectScorer:
        def __init__(self):
            self.seen = []

        def polarity_scores(self, text):
            self.seen.append(text)
            return {"compound": 0.8 if "SpaceX" in text else -0.8}

    class RecordingSentimentAnalyzer:
        def __init__(self):
            self.delegate = make_rss_analyzer(SubjectScorer())
            self.requests = []

        def analyze(self, request, *, cancel_event=None):
            self.requests.append((request.scope.subject_index, request.scope.subject_name, tuple(sample.article_id for sample in request.samples)))
            return self.delegate.analyze(request, cancel_event=cancel_event)

        def classify_timed_samples(self, request, *, cancel_event=None):
            return self.delegate.classify_timed_samples(request, cancel_event=cancel_event)

    class RecordingTopicAnalyzer:
        def __init__(self):
            self.delegate = NewsRssTopicAnalyzer()
            self.requests = []

        def analyze(self, request, *, cancel_event=None):
            self.requests.append((request.scope.subject_index, request.scope.subject_name, tuple(sample.article_id for sample in request.samples)))
            return self.delegate.analyze(request, cancel_event=cancel_event)

    sentiment_spy = RecordingSentimentAnalyzer()
    topic_spy = RecordingTopicAnalyzer()
    rss = FakeCollector(SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.SUCCESS, tuple(articles)))
    result = CollectionAnalysisProcessor(
        settings(),
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        rss,
        news_sentiment_analyzer=sentiment_spy,
        news_topic_analyzer=topic_spy,
        news_trend_analyzer=NewsRssTrendAnalyzer(
            sentiment_analyzer=sentiment_spy,
            topic_analyzer=topic_spy,
        ),
    ).process(type("Job", (), {"configuration_snapshot": config, "lease_lost": None})())
    assembled = AnalysisJobResult.model_validate(result)

    assert rss.calls == 1
    assert len(preprocessing_observations) == 12
    assert {
        guid: tuple(subject_indexes)
        for guid, subject_indexes in preprocessing_observations
    } == {
        guid: (0,) if subject == "SpaceX" else (1,)
        for guid, subject in expected_subject_by_guid.items()
    }

    expected_ids = {
        subject_index: {
            "rss:" + sha256(f"{article.feed_url}\0{article.guid}".encode()).hexdigest()
            for article in articles
            if expected_subject_by_guid[article.guid] == subject_name
        }
        for subject_index, subject_name in enumerate(("SpaceX", "Samsung"))
    }
    assert [(index, name, len(ids)) for index, name, ids in sentiment_spy.requests] == [
        (0, "SpaceX", 6), (1, "Samsung", 6),
    ]
    assert [set(ids) for _index, _name, ids in sentiment_spy.requests] == [expected_ids[0], expected_ids[1]]
    full_topic_requests = [item for item in topic_spy.requests if len(item[2]) == 6]
    assert [(index, name) for index, name, _ids in full_topic_requests] == [(0, "SpaceX"), (1, "Samsung")]
    assert [set(ids) for _index, _name, ids in full_topic_requests] == [expected_ids[0], expected_ids[1]]

    rss_results = [item for item in assembled.analysis_results if item.source == CollectionSource.NEWS_RSS]
    by_type_and_subject = {(item.result_type, item.metadata.subject_index): item for item in rss_results}
    for result_type in (
        "news_rss_sentiment", "news_rss_topic", "news_rss_coverage", "news_rss_trend",
    ):
        for subject_index, subject_name in enumerate(("SpaceX", "Samsung")):
            item = by_type_and_subject[(result_type, subject_index)]
            assert item.metadata.subject_name == subject_name
            assert item.metadata.sample_count == 6
            assert item.metadata.status == AnalysisRunStatus.SUCCESS

    spacex_sentiment = by_type_and_subject[("news_rss_sentiment", 0)].distribution
    samsung_sentiment = by_type_and_subject[("news_rss_sentiment", 1)].distribution
    assert spacex_sentiment.positive_count == 6 and spacex_sentiment.negative_count == 0
    assert samsung_sentiment.positive_count == 0 and samsung_sentiment.negative_count == 6

    spacex_topics = by_type_and_subject[("news_rss_topic", 0)].topics
    samsung_topics = by_type_and_subject[("news_rss_topic", 1)].topics
    assert spacex_topics and samsung_topics
    assert {topic.topic_id for topic in spacex_topics}.isdisjoint({topic.topic_id for topic in samsung_topics})
    assert sum(topic.sample_count for topic in spacex_topics) == 6
    assert sum(topic.sample_count for topic in samsung_topics) == 6

    for subject_index, publisher in ((0, "SpaceX Publisher"), (1, "Samsung Publisher")):
        coverage = by_type_and_subject[("news_rss_coverage", subject_index)]
        assert len(coverage.publishers) == 1
        assert coverage.publishers[0].publisher_name == publisher
        trend = by_type_and_subject[("news_rss_trend", subject_index)]
        volume = next(series for series in trend.series if series.metric == "coverage_article_count")
        assert len(volume.points) == 3
        assert [point.article_count for point in volume.points] == [2, 2, 2]
        assert sum(point.article_count for point in volume.points) == 6

    serialized = assembled.model_dump_json()
    assert all(raw_text not in serialized for raw_text in raw_texts)


class QueuedRssTransport:
    """Deterministic feed transport for RSS collection and worker retry tests."""

    def __init__(self, *responses, on_fetch=None):
        self.responses = list(responses)
        self.calls = []
        self.on_fetch = on_fetch

    def fetch(self, url, _timeout, _max_bytes):
        self.calls.append(url)
        if self.on_fetch is not None:
            self.on_fetch()
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _rss_resilience_snapshot():
    return {
        "configuration_version": 1,
        "interpretation": {
            "original_query": "SpaceX news coverage",
            "intent": "general_information",
            "subjects": [{
                "name": "SpaceX", "subject_type": "company_or_brand", "aliases": [],
                "confidence": 1.0, "context": None, "aspects": [],
            }],
            "comparison_relationships": [],
            "interpretation_version": "6.1",
        },
        "sources": {"youtube_required": True, "news_rss_required": True, "wikipedia_background_context": False},
        "youtube_sampling": {"max_relevant_videos": 5, "comments_per_video": 100, "max_target_comments": 500},
        "analyses": {"sentiment_enabled": True, "engagement_enabled": False, "optional_analyses": []},
    }


def _rss_resilience_settings(*, feed_count=1, retries=2):
    catalog = [{
        "publisher": f"Test Publisher {index + 1}",
        "url": f"https://feed.test/{index + 1}.xml",
        "subject_terms": ["SpaceX"],
        "article_hosts": [],
    } for index in range(feed_count)]
    return settings(
        news_rss_feed_catalog=json.dumps(catalog),
        collection_max_source_retries=retries,
    )


def _rss_item(guid, *, date="Tue, 01 Dec 2026 00:00:00 GMT", title=None):
    title = title or f"SpaceX launch coverage update {guid}"
    summary = (
        "SpaceX launch coverage describes rocket development, mission planning, "
        "vehicle testing, and aerospace operations with detailed reporting."
    )
    return (
        "<item><title>{}</title><description>{}</description><guid>{}</guid>"
        "<pubDate>{}</pubDate></item>"
    ).format(title, summary, guid, date)


def _rss_document(*items):
    return ("<rss version='2.0'><channel><title>Test Publisher</title>" + "".join(items) + "</channel></rss>").encode()


def _run_rss_resilience_pipeline(transport, *, feed_count=1, retries=2, job=None):
    worker_settings = _rss_resilience_settings(feed_count=feed_count, retries=retries)
    processor = CollectionAnalysisProcessor(
        worker_settings,
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        NewsRssCollector(worker_settings, transport),
        news_sentiment_analyzer=make_rss_analyzer(),
    )
    job = job or type("Job", (), {"configuration_snapshot": _rss_resilience_snapshot(), "lease_lost": None})()
    return processor.process(job)


def _rss_source(result):
    return result.source_outcomes[CollectionSource.NEWS_RSS]


def _rss_results(result, result_type):
    return [item for item in result.analysis_results if item.result_type == result_type]


def test_rss_transient_network_failure_retries_then_runs_analysis():
    transport = QueuedRssTransport(
        NewsRssRequestError(SafeSourceErrorCode.NETWORK_ERROR),
        _rss_document(_rss_item("retry-1")),
    )

    result = _run_rss_resilience_pipeline(transport)

    assert transport.calls == ["https://feed.test/1.xml"] * 2
    assert _rss_source(result).status == SourceOutcomeStatus.SUCCESS
    assert _rss_source(result).error_codes == []
    assert _rss_source(result).records_used == 1
    assert _rss_results(result, "news_rss_sentiment")[0].metadata.status == AnalysisRunStatus.PARTIAL
    assert _rss_results(result, "news_rss_coverage")[0].metadata.status == AnalysisRunStatus.PARTIAL


@pytest.mark.parametrize(
    ("response", "expected_code"),
    [
        (NewsRssRequestError(SafeSourceErrorCode.ACCESS_DENIED), SafeSourceErrorCode.ACCESS_DENIED),
        (b"<rss><channel><item>", SafeSourceErrorCode.INVALID_FEED),
    ],
    ids=["permanent-http-failure", "invalid-feed"],
)
def test_rss_permanent_http_or_feed_failure_is_not_retried(response, expected_code):
    transport = QueuedRssTransport(response)

    result = _run_rss_resilience_pipeline(transport, retries=2)

    assert len(transport.calls) == 1
    assert _rss_source(result).status == SourceOutcomeStatus.FAILED
    assert _rss_source(result).error_codes == [expected_code]
    assert _rss_source(result).records_used == 0
    assert _rss_results(result, "news_rss_sentiment")[0].metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert _rss_results(result, "news_rss_coverage")[0].metadata.status == AnalysisRunStatus.FAILED


def test_rss_one_feed_succeeds_and_another_fails_with_partial_analysis():
    transport = QueuedRssTransport(
        _rss_document(_rss_item("partial-1")),
        NewsRssRequestError(SafeSourceErrorCode.TIMEOUT),
    )

    result = _run_rss_resilience_pipeline(transport, feed_count=2, retries=0)

    assert transport.calls == ["https://feed.test/1.xml", "https://feed.test/2.xml"]
    assert _rss_source(result).status == SourceOutcomeStatus.PARTIAL
    assert _rss_source(result).error_codes == [SafeSourceErrorCode.TIMEOUT]
    assert _rss_source(result).records_used == 1
    assert _rss_results(result, "news_rss_sentiment")[0].metadata.status == AnalysisRunStatus.PARTIAL
    assert _rss_results(result, "news_rss_coverage")[0].metadata.status == AnalysisRunStatus.PARTIAL


def test_rss_all_feeds_fail_and_failure_diagnostics_reach_analysis():
    transport = QueuedRssTransport(
        NewsRssRequestError(SafeSourceErrorCode.ACCESS_DENIED),
        b"<rss><channel><item>",
    )

    result = _run_rss_resilience_pipeline(transport, feed_count=2, retries=2)

    assert len(transport.calls) == 2
    assert _rss_source(result).status == SourceOutcomeStatus.FAILED
    assert _rss_source(result).error_codes == [SafeSourceErrorCode.ACCESS_DENIED, SafeSourceErrorCode.INVALID_FEED]
    assert _rss_source(result).records_used == 0
    sentiment = _rss_results(result, "news_rss_sentiment")[0]
    coverage = _rss_results(result, "news_rss_coverage")[0]
    assert sentiment.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert sentiment.metadata.sample_count == 0
    assert coverage.metadata.status == AnalysisRunStatus.FAILED
    assert coverage.metadata.sample_count == 0


def test_rss_empty_feed_is_successful_collection_with_unavailable_analyses():
    transport = QueuedRssTransport(b"<rss version='2.0'><channel><title>Empty</title></channel></rss>")

    result = _run_rss_resilience_pipeline(transport)

    assert len(transport.calls) == 1
    assert _rss_source(result).status == SourceOutcomeStatus.SUCCESS
    assert _rss_source(result).error_codes == []
    assert _rss_source(result).records_used == 0
    assert _rss_results(result, "news_rss_sentiment")[0].metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert _rss_results(result, "news_rss_coverage")[0].metadata.status == AnalysisRunStatus.UNAVAILABLE


def test_rss_invalid_date_and_duplicate_are_reported_and_deduplicated():
    transport = QueuedRssTransport(_rss_document(
        _rss_item("duplicate-1", date="not a publication date", title="SpaceX first duplicate copy"),
        _rss_item("duplicate-1", title="SpaceX later duplicate copy"),
        _rss_item("unique-2"),
    ))

    result = _run_rss_resilience_pipeline(transport, retries=0)

    assert _rss_source(result).status == SourceOutcomeStatus.PARTIAL
    assert _rss_source(result).error_codes == [SafeSourceErrorCode.CONTENT_UNAVAILABLE]
    assert _rss_source(result).records_used == 2
    assert _rss_results(result, "news_rss_coverage")[0].missing_timestamp_count == 1
    assert _rss_results(result, "news_rss_coverage")[0].duplicate_count == 0
    assert _rss_results(result, "news_rss_sentiment")[0].metadata.status == AnalysisRunStatus.PARTIAL


def test_rss_lease_loss_during_feed_fetch_stops_collection_pipeline():
    lease_lost = Event()
    transport = QueuedRssTransport(
        _rss_document(_rss_item("lease-1")),
        on_fetch=lease_lost.set,
    )
    job = type("Job", (), {"configuration_snapshot": _rss_resilience_snapshot(), "lease_lost": lease_lost})()
    worker_settings = _rss_resilience_settings(retries=0)
    processor = CollectionAnalysisProcessor(
        worker_settings,
        FakeCollector(success(CollectionSource.YOUTUBE, youtube_record())),
        NewsRssCollector(worker_settings, transport),
        news_sentiment_analyzer=make_rss_analyzer(),
    )

    with pytest.raises(LeaseLostDuringCollection):
        processor.process(job)

    assert transport.calls == ["https://feed.test/1.xml"]


