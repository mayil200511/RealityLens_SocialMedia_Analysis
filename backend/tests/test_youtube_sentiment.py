from datetime import datetime, timezone

import pytest

from app.analysis.contracts import (
    AnalysisExclusionReason,
    AnalysisRunStatus,
    AnalysisScope,
    YouTubeCommentSample,
    YouTubeSentimentAnalyzerInput,
)
from app.analysis.youtube_sentiment import (
    YouTubeCommentSentimentAnalyzer,
    build_youtube_sentiment_inputs,
)
from app.collections.contracts import YouTubeCommentRecord, YouTubeVideoRecord
from app.schemas.query_understanding import QuerySubject, SubjectType


NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
SAMSUNG = QuerySubject(name="Samsung", subject_type=SubjectType.COMPANY_OR_BRAND, context="Samsung Galaxy")
APPLE = QuerySubject(name="Apple iPhone", subject_type=SubjectType.PRODUCT, context="Apple iPhone")


def comment(comment_id, text, video_id="video-1"):
    return YouTubeCommentRecord(comment_id, video_id, text, NOW, None, None, NOW)


def long_text(subject, sentiment, index=0):
    return f"{subject} {sentiment} camera quality gives a very clear and useful experience {index}."


class EnglishDetector:
    def detect(self, _text):
        from app.analysis.news_rss_sentiment import LanguageDecision
        return LanguageDecision("en", 0.99, 0.8)


class FrenchDetector:
    def detect(self, _text):
        from app.analysis.news_rss_sentiment import LanguageDecision
        return LanguageDecision("fr", 0.99, 0.8)


class RecordingScorer:
    def __init__(self):
        self.seen = []

    def polarity_scores(self, text):
        self.seen.append(text)
        value = 0.8 if "excellent" in text else -0.8 if "awful" in text else 0.0
        return {"compound": value}


def input_for(samples, *, subject="Samsung", preexcluded=()):
    return YouTubeSentimentAnalyzerInput(
        scope=AnalysisScope(subject_index=0, subject_name=subject),
        samples=samples,
        preexcluded=list(preexcluded),
    )


def test_builder_cleans_deduplicates_and_filters_subjects_independently():
    records = [
        comment("s1", f"<b>{long_text('Samsung', 'excellent')}</b>"),
        comment("s1", long_text("Samsung", "excellent", 9)),
        comment("a1", long_text("Apple iPhone", "awful"), "video-2"),
        comment("irrelevant", long_text("Gardening", "excellent")),
        comment("empty", "<script>hidden</script>"),
    ]
    built = build_youtube_sentiment_inputs(records, [SAMSUNG, APPLE])
    samsung = built[0]
    apple = built[1]
    assert len(samsung.samples) == 1
    assert samsung.samples[0].subject_index == 0
    assert "<b>" not in samsung.samples[0].text
    assert len(apple.samples) == 1
    assert apple.samples[0].subject_index == 1
    assert apple.samples[0].video_id == "video-2"
    assert {item.reason for item in samsung.preexcluded} >= {
        AnalysisExclusionReason.DUPLICATE,
        AnalysisExclusionReason.IRRELEVANT,
        AnalysisExclusionReason.EMPTY_TEXT,
    }
    assert {item.reason for item in apple.preexcluded} >= {
        AnalysisExclusionReason.IRRELEVANT,
        AnalysisExclusionReason.EMPTY_TEXT,
    }


def test_builder_enforces_analyzer_sample_limit():
    records = [comment(f"c{i}", long_text("Samsung", "excellent", i)) for i in range(501)]
    request = build_youtube_sentiment_inputs(records, [SAMSUNG])[0]
    assert len(request.samples) == 500
    assert request.preexcluded[0].reason == AnalysisExclusionReason.SAMPLE_LIMIT
    assert request.preexcluded[0].count == 1


def test_builder_keeps_distinct_ids_with_identical_text_and_uses_video_context():
    text = "The illumination looks beautiful and bright every evening for visitors"
    subject = QuerySubject(name="Mysore Palace", subject_type=SubjectType.TOPIC)
    video = YouTubeVideoRecord(
        "palace-video", "Mysore Palace illumination ceremony", "Evening light display",
        NOW, None, None, None, "https://video.example/palace", NOW,
    )
    records = [
        comment("first", text, "palace-video"),
        comment("second", text, "palace-video"),
        comment("review", "Thanks for sharing this video", "palace-video"),
        comment("unrelated", "I like growing tomatoes in spring", "other-video"),
    ]

    request = build_youtube_sentiment_inputs(records, [subject], videos=[video])[0]

    assert [sample.comment_id for sample in request.samples] == ["first", "second"]
    assert request.samples[0].text == request.samples[1].text == text
    exclusions = {item.reason: item.count for item in request.preexcluded}
    assert exclusions[AnalysisExclusionReason.RELEVANCE_UNCERTAIN] == 1
    assert exclusions[AnalysisExclusionReason.IRRELEVANT] == 1


def test_sentiment_analyzer_scores_identical_text_for_distinct_comment_ids():
    text = long_text("Samsung", "excellent")
    samples = [
        YouTubeCommentSample(comment_id=comment_id, video_id=video_id, text=text, subject_index=0)
        for comment_id, video_id in (("c1", "v1"), ("c2", "v1"), ("c3", "v2"))
    ]
    result = YouTubeCommentSentimentAnalyzer(RecordingScorer(), EnglishDetector()).analyze(input_for(samples))
    assert result.metadata.sample_count == 3
    assert result.distribution.positive_count == 3


def test_analyzer_reports_positive_negative_neutral_counts_and_shares():
    scorer = RecordingScorer()
    samples = [
        YouTubeCommentSample(comment_id=f"c{i}", video_id="v", text=long_text("Samsung", word, i), subject_index=0)
        for i, word in enumerate(["excellent", "excellent", "awful", "clear", "clear"])
    ]
    result = YouTubeCommentSentimentAnalyzer(scorer, EnglishDetector()).analyze(input_for(samples))
    assert result.metadata.status == AnalysisRunStatus.SUCCESS
    assert result.metadata.sample_count == 5
    assert result.distribution.positive_count == 2
    assert result.distribution.negative_count == 1
    assert result.distribution.neutral_count == 2
    assert result.distribution.positive_share == pytest.approx(0.4)
    assert result.distribution.negative_share == pytest.approx(0.2)
    assert result.distribution.neutral_share == pytest.approx(0.4)
    assert [item.comment_id for item in result.comment_results] == [f"c{i}" for i in range(5)]
    assert "Samsung excellent" not in result.model_dump_json()
    assert result.chart_distribution.denominator == 5
    assert result.processing_summary.scored_count == 5
    assert result.processing_summary.records_seen == 5
    assert result.per_video[0].video_id == "v"
    assert result.per_video[0].distribution.denominator == 5


def test_empty_and_small_samples_are_reported_without_fabricated_counts():
    analyzer = YouTubeCommentSentimentAnalyzer(RecordingScorer(), EnglishDetector())
    empty = analyzer.analyze(input_for([]))
    assert empty.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert empty.distribution is None
    one = analyzer.analyze(input_for([
        YouTubeCommentSample(comment_id="c", video_id="v", text=long_text("Samsung", "excellent"), subject_index=0)
    ]))
    assert one.metadata.status == AnalysisRunStatus.PARTIAL
    assert one.metadata.sample_count == 1
    assert one.distribution.positive_count == 1


def test_unsupported_language_is_not_scored_or_mislabeled_neutral():
    scorer = RecordingScorer()
    sample = YouTubeCommentSample(comment_id="c", video_id="v", text=long_text("Samsung", "excellent"), subject_index=0)
    result = YouTubeCommentSentimentAnalyzer(scorer, FrenchDetector()).analyze(input_for([sample]))
    assert result.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert result.distribution is None
    assert result.exclusions[0].reason == AnalysisExclusionReason.UNSUPPORTED_LANGUAGE
    assert scorer.seen == []


def test_chart_sentiment_denominator_and_video_groups_reconcile_with_traces():
    samples = [
        YouTubeCommentSample(comment_id="positive", video_id="v1", text=long_text("Samsung", "excellent"), subject_index=0),
        YouTubeCommentSample(comment_id="negative", video_id="v2", text=long_text("Samsung", "awful"), subject_index=0),
        YouTubeCommentSample(comment_id="short", video_id="v2", text="ok", subject_index=0),
    ]
    result = YouTubeCommentSentimentAnalyzer(RecordingScorer(), EnglishDetector()).analyze(input_for(samples))
    assert result.chart_distribution.denominator == 2
    assert {row.label: row.percentage for row in result.chart_distribution.categories} == {
        "positive": 50.0, "negative": 50.0, "neutral": 0.0,
    }
    assert {row.video_id: row.distribution.denominator for row in result.per_video} == {"v1": 1, "v2": 1}
    summary = result.processing_summary
    assert (summary.scored_count + summary.uncertain_count + summary.excluded_count
            + summary.unsupported_count + summary.failed_count + summary.unscored_count) == 3
    assert summary.excluded_count == 1
    assert {row.comment_id for row in result.comment_results} == {"positive", "negative", "short"}


def test_persisted_sentiment_trace_contains_no_source_text_or_author():
    sample = YouTubeCommentSample(
        comment_id="opaque-comment-id", video_id="video-id", text=long_text("Samsung", "excellent"),
        original_text="SENTINEL ORIGINAL COMMENT", subject_index=0,
        relevance_status="DIRECT", relevance_reason="confirmed_alias_match",
    )
    result = YouTubeCommentSentimentAnalyzer(RecordingScorer(), EnglishDetector()).analyze(input_for([sample]))
    serialized = result.model_dump_json()
    assert "opaque-comment-id" in serialized and "video-id" in serialized
    assert "DIRECT" in serialized and "confirmed_alias_match" in serialized
    assert "SENTINEL ORIGINAL COMMENT" not in serialized
    assert "author" not in serialized
