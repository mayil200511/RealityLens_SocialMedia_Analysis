"""Sentiment trace contract checks using the supported app analyzer."""

from app.analysis.contracts import (
    AnalysisScope,
    AnalysisExclusionReason,
    YouTubeCommentSample,
    YouTubeSentimentAnalyzerInput,
)
from app.analysis.news_rss_sentiment import LanguageDecision
from app.analysis.youtube_sentiment import YouTubeCommentSentimentAnalyzer


class TestLanguageDetector:
    def detect(self, text):
        if "uncertain" in text:
            return LanguageDecision(None, 0.0, 0.0)
        return LanguageDecision("en", 0.99, 0.8)


class TestScorer:
    def polarity_scores(self, text):
        value = 0.8 if "excellent" in text else -0.8 if "awful" in text else 0.0
        return {"compound": value}


def sample(comment_id, text, video_id):
    return YouTubeCommentSample(comment_id=comment_id, video_id=video_id, text=text, subject_index=0)


def test_trace_preserves_ids_video_ids_labels_and_scores():
    request = YouTubeSentimentAnalyzerInput(
        scope=AnalysisScope(subject_index=0, subject_name="Mysore Palace"),
        samples=[
            sample("positive-id", "Mysore Palace is a beautiful and excellent place to visit", "video-a"),
            sample("negative-id", "Mysore Palace is a terrible and awful place to visit", "video-b"),
            sample("neutral-id", "Mysore Palace is a place that people visit during the year", "video-c"),
        ],
    )
    result = YouTubeCommentSentimentAnalyzer(
        scorer=TestScorer(), language_detector=TestLanguageDetector()
    ).analyze(request)
    assert [(row.comment_id, row.video_id, row.label) for row in result.comment_results] == [
        ("positive-id", "video-a", "positive"),
        ("negative-id", "video-b", "negative"),
        ("neutral-id", "video-c", "neutral"),
    ]
    assert result.metadata.sample_count == 3


def test_trace_and_exclusion_summary_reconcile():
    request = YouTubeSentimentAnalyzerInput(
        scope=AnalysisScope(subject_index=0, subject_name="Mysore Palace"),
        samples=[
            sample("uncertain-id", "Mysore Palace has an uncertain language example with enough words", "video-a"),
            sample("short-id", "short", "video-b"),
        ],
    )
    result = YouTubeCommentSentimentAnalyzer(
        scorer=TestScorer(), language_detector=TestLanguageDetector()
    ).analyze(request)
    assert result.metadata.sample_count == 0
    assert {row.comment_id: row.reason for row in result.comment_results} == {
        "uncertain-id": AnalysisExclusionReason.LANGUAGE_UNCERTAIN,
        "short-id": AnalysisExclusionReason.TOO_SHORT,
    }
    assert result.processing_summary.records_seen == 2
    assert result.processing_summary.uncertain_count == 1
    assert result.processing_summary.excluded_count == 1
    assert result.processing_summary.scored_count + result.processing_summary.uncertain_count + result.processing_summary.excluded_count == 2
