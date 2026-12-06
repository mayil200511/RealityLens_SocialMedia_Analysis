"""Offline tests for subject-scoped RSS aspect sentiment."""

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
from app.analysis.news_rss_sentiment import AnalysisCancelled, LanguageDecision, build_news_rss_sentiment_inputs
from app.analysis.news_rss_aspects import NewsRssAspectSentimentAnalyzer
from app.collections.contracts import NewsRssArticleRecord
from app.collections.preprocessing import preprocess_records
from app.schemas.analysis_results import AnalysisJobResult
from app.schemas.query_understanding import QuerySubject


NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)


class EnglishDetector:
    def detect(self, _text):
        return LanguageDecision("en", 0.99, 0.8)


class PhraseScorer:
    def polarity_scores(self, text):
        lowered = text.casefold()
        if "not good" in lowered or "terrible" in lowered:
            return {"compound": -0.7}
        if "acceptable" in lowered:
            return {"compound": 0.0}
        return {"compound": 0.7}


def subject(name="Samsung", aspects=None):
    return QuerySubject(
        name=name,
        subject_type="company_or_brand",
        context="smartphones",
        aspects=aspects or ["camera quality", "battery life"],
    )


def sample(article_id, text, matches, subject_index=0):
    return NewsRssArticleSample(
        article_id=article_id,
        title=f"Samsung {text.split()[0]} report",
        summary=text,
        published_at=NOW,
        subject_index=subject_index,
        matched_aspects=matches,
    )


def request(samples, *, name="Samsung", aspects=None, subject_index=0, preexcluded=None):
    return NewsRssSentimentAnalyzerInput(
        content_basis=ContentBasis.NEWS_RSS_SUMMARY,
        scope=AnalysisScope(
            subject_index=subject_index,
            subject_name=name,
            matched_aspects=aspects or ["camera quality", "battery life"],
        ),
        samples=samples,
        preexcluded=preexcluded or [],
    )


def analyzer():
    return NewsRssAspectSentimentAnalyzer(PhraseScorer(), EnglishDetector())


def aspect_records():
    records = []
    camera_texts = [
        "Samsung camera quality is excellent and delivers clear images under low light.",
        "Samsung camera quality is excellent and captures detailed portraits with stable focus.",
        "Samsung camera quality is not good and causes blurry images during night photography.",
        "Samsung camera quality is terrible and produces noisy images in dim environments.",
        "Samsung camera quality is acceptable with consistent color and ordinary image detail.",
    ]
    battery_texts = [
        "Samsung battery life is excellent and lasts through a full day of regular use.",
        "Samsung battery life is excellent and supports efficient charging during travel.",
        "Samsung battery life is not good and drains quickly during ordinary daily use.",
        "Samsung battery life is terrible and requires repeated charging every afternoon.",
        "Samsung battery life is acceptable with moderate use and a stable charge level.",
    ]
    for aspect, texts in (("camera", camera_texts), ("battery", battery_texts)):
        for index, text in enumerate(texts):
            records.append(NewsRssArticleRecord(
                feed_url="https://publisher.example/feed",
                article_url=f"https://publisher.example/{aspect}/{index}",
                guid=f"{aspect}-{index}",
                publisher="Publisher",
                title=f"Samsung {aspect} report {index}",
                description=text,
                published_at=NOW,
                retrieved_at=NOW,
            ))
    return records


def test_aspect_extraction_and_sentiment_are_separate_per_aspect():
    chosen_subject = subject(aspects=["camera quality", "battery life"])
    records = aspect_records()
    prepared = preprocess_records(records, [chosen_subject]).records
    projected = build_news_rss_sentiment_inputs(prepared, [chosen_subject], source_records=records)[0]
    result = analyzer().analyze(projected)

    assert result.metadata.subject_index == 0
    assert result.metadata.subject_name == "Samsung"
    assert result.metadata.status == AnalysisRunStatus.SUCCESS
    assert result.metadata.coverage == AnalysisCoverage.COMPLETE
    assert result.metadata.method == "vader_compound_per_confirmed_aspect"
    assert len(result.aspects) == 2
    distributions = {item.aspect_id: item.distribution for item in result.aspects}
    assert all(len(item.aspect_id) == len("aspect_") + 16 for item in result.aspects)
    assert sorted((item.distribution.positive_count, item.distribution.neutral_count, item.distribution.negative_count) for item in result.aspects) == [
        (2, 1, 2), (2, 1, 2),
    ]
    assert all(sum((d.positive_share, d.neutral_share, d.negative_share)) == pytest.approx(1) for d in distributions.values())
    serialized = result.model_dump_json()
    assert "camera quality" not in serialized
    assert "battery life" not in serialized


def test_vader_scores_aspect_negation_with_existing_local_scorer():
    from vader_sentiment.vader_sentiment import SentimentIntensityAnalyzer

    sample = NewsRssArticleSample(
        article_id="negative-camera",
        title="Samsung camera review",
        summary="Samsung camera quality is not good and causes blurry images during night photography.",
        published_at=NOW,
        subject_index=0,
        matched_aspects=["camera quality"],
    )
    result = NewsRssAspectSentimentAnalyzer(
        SentimentIntensityAnalyzer(), EnglishDetector()
    ).analyze(request([sample], aspects=["camera quality"]))
    assert result.aspects[0].distribution.negative_count == 1
    assert result.aspects[0].distribution.positive_count == 0


def test_aspects_use_their_own_local_sentiment_context():
    sample = NewsRssArticleSample(
        article_id="mixed-review",
        title="Samsung camera and battery report",
        summary="Samsung camera quality is excellent, but battery life is terrible.",
        published_at=NOW,
        subject_index=0,
        matched_aspects=["camera quality", "battery life"],
    )
    result = analyzer().analyze(request([sample]))
    battery, camera = result.aspects
    assert battery.distribution.negative_count == 1
    assert battery.distribution.positive_count == 0
    assert camera.distribution.positive_count == 1
    assert camera.distribution.negative_count == 0


def test_aspect_ids_are_scoped_to_confirmed_subject():
    article_sample = NewsRssArticleSample(
        article_id="same-article",
        title="Samsung camera report",
        summary="Samsung camera quality is excellent and produces clear images during detailed low-light tests.",
        published_at=NOW,
        subject_index=0,
        matched_aspects=["camera quality"],
    )
    first = analyzer().analyze(request([article_sample], aspects=["camera quality"], subject_index=0))
    second_sample = article_sample.model_copy(update={"subject_index": 1})
    second = analyzer().analyze(request([second_sample], name="Apple", aspects=["camera quality"], subject_index=1))
    assert first.metadata.subject_name == "Samsung"
    assert second.metadata.subject_name == "Apple"
    assert first.aspects[0].aspect_id != second.aspects[0].aspect_id


def test_duplicates_empty_and_irrelevant_articles_are_handled():
    text = "Samsung camera quality produces clear images and stable focus in low light."
    duplicated = analyzer().analyze(request([
        sample("one", text, ["camera quality"]),
        sample("two", text, ["camera quality"]),
    ], aspects=["camera quality"]))
    assert duplicated.metadata.records_seen == 2
    assert duplicated.metadata.sample_count == 1
    assert duplicated.metadata.status == AnalysisRunStatus.PARTIAL

    unrelated = NewsRssArticleRecord(
        feed_url="https://publisher.example/feed",
        article_url="https://publisher.example/city",
        guid="city",
        publisher="Publisher",
        title="City council approves a new transit plan",
        description="Regional officials discuss transportation budgets and service schedules.",
        published_at=NOW,
        retrieved_at=NOW,
    )
    prepared = preprocess_records([unrelated], [subject()]).records
    projected = build_news_rss_sentiment_inputs(prepared, [subject()], source_records=[unrelated])[0]
    empty = analyzer().analyze(projected)
    assert empty.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert empty.aspects == []


def test_insufficient_and_partial_aspect_samples_are_not_complete():
    samples = [sample(f"camera-{i}", f"Samsung camera quality is excellent and produces clear detailed images in low light {i}.", ["camera quality"]) for i in range(3)]
    result = analyzer().analyze(request(samples, aspects=["camera quality"]))
    assert result.metadata.status == AnalysisRunStatus.PARTIAL
    assert AnalysisLimitation.SMALL_SAMPLE in result.metadata.limitations


def test_partial_preexcluded_data_marks_result_partial():
    from app.analysis.contracts import AnalysisExclusionCount, AnalysisExclusionReason

    samples = [sample(f"camera-{i}", f"Samsung camera quality is excellent and produces clear detailed images in low light {i}.", ["camera quality"]) for i in range(5)]
    result = analyzer().analyze(request(
        samples,
        aspects=["camera quality"],
        preexcluded=[AnalysisExclusionCount(reason=AnalysisExclusionReason.SAMPLE_LIMIT, count=1)],
    ))
    assert result.metadata.status == AnalysisRunStatus.PARTIAL
    assert AnalysisLimitation.SOURCE_COVERAGE_INCOMPLETE in result.metadata.limitations


def test_aspect_result_persists_only_validated_aggregate_data():
    records = aspect_records()
    chosen_subject = subject(aspects=["camera quality", "battery life"])
    projected = build_news_rss_sentiment_inputs(
        preprocess_records(records, [chosen_subject]).records,
        [chosen_subject],
        source_records=records,
    )[0]
    result = analyzer().analyze(projected)
    persisted = AnalysisJobResult(analysis_results=[result]).model_dump_json()
    assert "Samsung camera quality" not in persisted
    assert "camera report" not in persisted
    assert "result_type" in persisted and "news_rss_aspect_sentiment" in persisted


def test_aspect_analyzer_stops_when_lease_is_lost_between_articles():
    class CancelAfterFirstCheck:
        def __init__(self):
            self.checks = 0

        def is_set(self):
            self.checks += 1
            return self.checks >= 2

    with pytest.raises(AnalysisCancelled):
        analyzer().analyze(
            request([sample(f"id-{i}", f"Samsung camera quality is excellent with detailed images under low light {i}.", ["camera quality"]) for i in range(3)], aspects=["camera quality"]),
            cancel_event=CancelAfterFirstCheck(),
        )
