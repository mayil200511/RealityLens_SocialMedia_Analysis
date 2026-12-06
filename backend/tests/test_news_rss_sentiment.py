"""Offline, deterministic tests for RSS summary sentiment; no feeds are called."""

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisExclusionReason,
    AnalysisLimitation,
    AnalysisRunStatus,
    AnalysisScope,
    AnalysisTimeWindow,
    ContentBasis,
    NewsRssArticleSample,
    NewsRssSentimentAnalyzerInput,
)
from app.analysis.news_rss_sentiment import (
    LanguageDecision,
    MAX_ANALYZER_SAMPLES,
    MAX_SUMMARY_CHARACTERS,
    NewsRssVaderSentimentAnalyzer,
    OfflineLinguaLanguageDetector,
    build_news_rss_sentiment_inputs,
)
from app.collections.contracts import NewsRssArticleRecord
from app.collections.preprocessing import preprocess_records, relevance_for_subjects
from app.schemas.analysis_results import AnalysisJobResult
from app.schemas.query_understanding import QuerySubject


NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
WINDOW = AnalysisTimeWindow(start=NOW - timedelta(days=10), end=NOW)


def subject(name="Samsung", *, context=None, aspects=None):
    return QuerySubject(
        name=name,
        subject_type="company_or_brand",
        context=context,
        aspects=aspects or [],
    )


def sample(article_id, summary, *, title="", subject_index=0, full_text=None):
    return NewsRssArticleSample(
        article_id=article_id,
        title=title or None,
        summary=summary or None,
        licensed_full_text=full_text,
        rights_reference="licensed:test" if full_text is not None else None,
        published_at=NOW,
        subject_index=subject_index,
    )


def request(samples, *, name="Samsung", subject_index=0, preexcluded=None):
    return NewsRssSentimentAnalyzerInput(
        content_basis=ContentBasis.NEWS_RSS_SUMMARY,
        scope=AnalysisScope(
            subject_index=subject_index,
            subject_name=name,
            time_window=WINDOW,
            matched_aspects=["camera"],
        ),
        samples=samples,
        preexcluded=preexcluded or [],
    )


class FixedEnglishDetector:
    def __init__(self, language="en", confidence=0.98, margin=0.8):
        self.decision = LanguageDecision(language, confidence, margin)
        self.seen = []

    def detect(self, text):
        self.seen.append(text)
        return self.decision


class FixedScorer:
    def __init__(self, scores=None):
        self.scores = scores or {}
        self.seen = []

    def polarity_scores(self, text):
        self.seen.append(text)
        if "not good" in text.casefold() or "terrible" in text.casefold():
            score = -0.7
        elif "excellent" in text.casefold() or "great" in text.casefold():
            score = 0.7
        else:
            score = self.scores.get(text, 0.0)
        return {"compound": score}


def long_summary(index=0, prefix="Samsung"):
    return f"{prefix} review {index} reports excellent camera quality and reliable everyday battery performance."


def make_analyzer(*, detector=None, scorer=None):
    return NewsRssVaderSentimentAnalyzer(
        scorer=scorer or FixedScorer(),
        language_detector=detector or FixedEnglishDetector(),
    )


def test_summary_projection_never_passes_rights_gated_full_article_text():
    record = NewsRssArticleRecord(
        feed_url="https://publisher.example/feed",
        article_url="https://publisher.example/story/1",
        guid="story-1",
        publisher="Publisher",
        title="Samsung reports an excellent new camera system",
        description="Samsung users describe excellent camera quality in the latest product update.",
        published_at=NOW,
        retrieved_at=NOW,
        full_text="The private body says Samsung was not good and contains unrelated article details.",
        full_text_rights_reference="licensed:test",
    )
    prepared = preprocess_records([record], [subject()]).records
    projected = build_news_rss_sentiment_inputs(prepared, [subject()])[0]
    assert projected.content_basis == ContentBasis.NEWS_RSS_SUMMARY
    assert projected.samples[0].licensed_full_text is None
    assert "private body" not in (projected.samples[0].title or "") + (projected.samples[0].summary or "")

    scorer = FixedScorer()
    result = NewsRssVaderSentimentAnalyzer(scorer=scorer, language_detector=FixedEnglishDetector()).analyze(projected)
    assert result.distribution.positive_count == 1
    assert all("private body" not in text for text in scorer.seen)
    with pytest.raises(ValidationError, match="cannot include full article text"):
        request([sample("licensed", long_summary(), full_text="Rights-cleared article body")])


def test_real_offline_lingua_detects_english_and_excludes_unsupported_language():
    detector = OfflineLinguaLanguageDetector()
    english = detector.detect(
        "The technology company released a reliable smartphone with an improved camera system."
    )
    spanish = detector.detect(
        "La empresa tecnológica presentó un teléfono inteligente confiable con una cámara mejorada."
    )
    assert english.language == "en"
    assert spanish.language == "es"

    result = make_analyzer(detector=FixedEnglishDetector("es", 0.99, 0.7)).analyze(
        request([sample("es-1", long_summary())])
    )
    assert result.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert result.exclusions[0].reason == AnalysisExclusionReason.UNSUPPORTED_LANGUAGE
    assert result.distribution is None


def test_uncertain_language_and_insufficient_text_are_excluded_not_neutral():
    analyzer = make_analyzer(detector=FixedEnglishDetector("en", 0.55, 0.03))
    result = analyzer.analyze(request([
        sample("uncertain", long_summary(1)),
        sample("short", "Samsung is good."),
        sample("empty-after-cleaning", "<script>hidden words not visible</script>"),
    ]))
    reasons = {entry.reason: entry.count for entry in result.exclusions}
    assert result.metadata.sample_count == 0
    assert result.distribution is None
    assert result.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert reasons[AnalysisExclusionReason.LANGUAGE_UNCERTAIN] == 1
    assert reasons[AnalysisExclusionReason.TOO_SHORT] == 1
    assert reasons[AnalysisExclusionReason.EMPTY_TEXT] == 1


def test_vader_negation_and_documented_compound_thresholds_are_used():
    from vader_sentiment.vader_sentiment import SentimentIntensityAnalyzer

    analyzer = NewsRssVaderSentimentAnalyzer(
        scorer=SentimentIntensityAnalyzer(),
        language_detector=FixedEnglishDetector(),
    )
    result = analyzer.analyze(request([
        sample("positive", "Samsung excellent camera quality brings reliable everyday performance."),
        sample("negative", "Samsung camera quality is not good and battery performance is terrible."),
        sample("neutral", "Samsung camera, battery and display are described in this detailed review."),
    ]))
    assert result.distribution.positive_count == 1
    assert result.distribution.negative_count == 1
    assert result.distribution.neutral_count == 1
    assert result.distribution.positive_share + result.distribution.neutral_share + result.distribution.negative_share == pytest.approx(1)


def test_duplicate_article_id_or_summary_fingerprint_only_counts_once():
    text = long_summary(1)
    result = make_analyzer().analyze(request([
        sample("id-1", text),
        sample("id-1", long_summary(2)),
        sample("id-2", text),
    ]))
    assert result.metadata.sample_count == 1
    assert result.metadata.records_seen == 3
    assert len(result.exclusions) == 1
    assert result.exclusions[0].reason == AnalysisExclusionReason.DUPLICATE
    assert result.exclusions[0].count == 2


def test_aspect_only_match_does_not_qualify_an_article_for_subject():
    samsung = subject(context="smartphones", aspects=["camera"])
    assert relevance_for_subjects("Camera performance improved over previous models.", [samsung]) == ()
    record = NewsRssArticleRecord(
        feed_url="https://publisher.example/feed", article_url="https://publisher.example/story",
        guid="camera-only", publisher="Publisher", title="Camera performance improved",
        description="The camera performs well in low light and records clear video.",
        published_at=NOW, retrieved_at=NOW,
    )
    prepared = preprocess_records([record], []).records
    projected = build_news_rss_sentiment_inputs(prepared, [samsung])[0]
    assert projected.samples == []
    assert projected.preexcluded[0].reason == AnalysisExclusionReason.IRRELEVANT


def test_subjects_are_scored_and_aggregated_independently():
    subjects = [subject("Samsung"), subject("Apple")]
    records = []
    for i in range(5):
        for item in subjects:
            records.append(NewsRssArticleRecord(
                feed_url="https://publisher.example/feed",
                article_url=f"https://publisher.example/{item.name}/{i}",
                guid=f"{item.name}-{i}",
                publisher="Publisher",
                title=f"{item.name} publishes report {i}",
                description=f"{item.name} excellent camera results show reliable performance in this detailed report.",
                published_at=NOW,
                retrieved_at=NOW,
            ))
    prepared = preprocess_records(records, subjects).records
    requests = build_news_rss_sentiment_inputs(prepared, subjects)
    results = make_analyzer().analyze_many(requests.values())
    assert [(r.metadata.subject_index, r.metadata.subject_name, r.metadata.sample_count) for r in results] == [
        (0, "Samsung", 5), (1, "Apple", 5),
    ]
    assert all(r.metadata.status == AnalysisRunStatus.SUCCESS for r in results)


@pytest.mark.parametrize(
    "sample_count,expected_status,expected_coverage",
    [
        (0, AnalysisRunStatus.UNAVAILABLE, AnalysisCoverage.UNAVAILABLE),
        (4, AnalysisRunStatus.PARTIAL, AnalysisCoverage.PARTIAL),
        (5, AnalysisRunStatus.SUCCESS, AnalysisCoverage.COMPLETE),
    ],
)
def test_five_article_boundary_controls_complete_status(sample_count, expected_status, expected_coverage):
    result = make_analyzer().analyze(request([
        sample(f"article-{i}", long_summary(i)) for i in range(sample_count)
    ]))
    assert result.metadata.status == expected_status
    assert result.metadata.coverage == expected_coverage
    if sample_count == 4:
        assert AnalysisLimitation.SMALL_SAMPLE in result.metadata.limitations
    if sample_count == 0:
        assert result.distribution is None


def test_exclusions_make_coverage_partial_even_with_five_scored_articles_and_raw_text_is_not_persisted():
    result = make_analyzer().analyze(request([
        *(sample(f"article-{i}", long_summary(i)) for i in range(5)),
        sample("too-short", "Samsung is good."),
    ]))
    assert result.metadata.sample_count == 5
    assert result.metadata.records_seen == 6
    assert result.metadata.status == AnalysisRunStatus.PARTIAL
    assert AnalysisLimitation.SOURCE_COVERAGE_INCOMPLETE in result.metadata.limitations
    saved = AnalysisJobResult(analysis_results=[result]).model_dump(mode="json")
    serialized = str(saved)
    assert long_summary(0) not in serialized
    assert "Samsung is good." not in serialized
    assert result.metadata.method == "vader_compound_three_class"
    assert "vader-sentiment" in result.metadata.version


def test_summary_analyzer_accepts_empty_request_as_unavailable():
    result = make_analyzer().analyze(request([]))
    assert result.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert result.metadata.records_seen == 0
    assert result.metadata.method is None
    assert result.distribution is None


def test_builder_excludes_overlong_summary_without_truncation_and_marks_partial():
    valid = NewsRssArticleRecord(
        feed_url="https://publisher.example/feed",
        article_url="https://publisher.example/valid",
        guid="valid",
        publisher="Publisher",
        title="Samsung camera report",
        description=long_summary(1),
        published_at=NOW,
        retrieved_at=NOW,
    )
    oversized = NewsRssArticleRecord(
        feed_url="https://publisher.example/feed",
        article_url="https://publisher.example/oversized",
        guid="oversized",
        publisher="Publisher",
        title="Samsung camera report",
        description="Samsung " + ("x" * MAX_SUMMARY_CHARACTERS),
        published_at=NOW,
        retrieved_at=NOW,
    )
    records = [valid, oversized]
    prepared = preprocess_records(records, [subject()]).records
    projected = build_news_rss_sentiment_inputs(prepared, [subject()], source_records=records)[0]
    assert len(projected.samples) == 1
    assert projected.samples[0].article_id != "oversized"
    assert len(projected.samples[0].summary) <= MAX_SUMMARY_CHARACTERS
    assert [(item.reason, item.count) for item in projected.preexcluded] == [
        (AnalysisExclusionReason.TEXT_TOO_LONG, 1),
    ]
    result = make_analyzer().analyze(projected)
    assert result.metadata.status == AnalysisRunStatus.PARTIAL
    assert result.metadata.records_seen == 2
    assert result.metadata.sample_count == 1


def test_builder_caps_each_subject_at_500_and_counts_overflow():
    records = [NewsRssArticleRecord(
        feed_url="https://publisher.example/feed",
        article_url=f"https://publisher.example/{index}",
        guid=f"story-{index}",
        publisher="Publisher",
        title=f"Samsung camera report {index}",
        description=long_summary(index),
        published_at=NOW,
        retrieved_at=NOW,
    ) for index in range(MAX_ANALYZER_SAMPLES + 1)]
    prepared = preprocess_records(records, [subject()]).records
    projected = build_news_rss_sentiment_inputs(prepared, [subject()], source_records=records)[0]
    assert len(projected.samples) == MAX_ANALYZER_SAMPLES
    assert [(item.reason, item.count) for item in projected.preexcluded] == [
        (AnalysisExclusionReason.SAMPLE_LIMIT, 1),
    ]
    result = make_analyzer().analyze(projected)
    assert result.metadata.status == AnalysisRunStatus.PARTIAL
    assert result.metadata.sample_count == MAX_ANALYZER_SAMPLES
    assert result.metadata.records_seen == MAX_ANALYZER_SAMPLES + 1


def test_zero_scored_articles_remain_unavailable_when_scoring_fails():
    class BrokenScorer:
        def polarity_scores(self, text):
            raise RuntimeError("local scorer failure")

    result = NewsRssVaderSentimentAnalyzer(
        scorer=BrokenScorer(), language_detector=FixedEnglishDetector()
    ).analyze(request([sample("broken", long_summary())]))
    assert result.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert result.metadata.coverage == AnalysisCoverage.UNAVAILABLE
    assert result.metadata.sample_count == 0
    assert result.distribution is None
    assert result.exclusions[0].reason == AnalysisExclusionReason.SCORING_ERROR
