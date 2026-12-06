"""Local-only integration tests for the optional Indic 36M YouTube analyzer."""

from datetime import datetime, timezone
import socket

import pytest

from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisExclusionCount,
    AnalysisExclusionReason,
    AnalysisRunStatus,
    AnalysisScope,
    ContentBasis,
    YouTubeCommentInputExclusion,
    YouTubeCommentSample,
    YouTubeSentimentAnalyzerInput,
    YouTubeSentimentProcessingStatus,
    YouTubeLanguageCount,
)
from app.analysis.news_rss_sentiment import LanguageDecision
from app.analysis.youtube_sentiment import (
    INDIC_MODEL_NAME,
    Indic36mYouTubeSentimentAnalyzer,
    load_indic_36m_classifier,
    make_youtube_sentiment_analyzer,
)
from app.schemas.analysis_results import AnalysisJobResult
from pydantic import ValidationError


NOW = datetime(2026, 12, 4, tzinfo=timezone.utc)


class RoutingLanguageDetector:
    def detect(self, text):
        return LanguageDecision("fr" if "unsupported" in text else "en", 0.99, 0.8)


class FakeClassifier:
    cfg = {"version": "test-v1"}
    device = "cpu"

    def __init__(self):
        self.seen = []

    def classify(self, text):
        self.seen.append(text)
        if "low confidence" in text:
            return {"label": "neutral", "scores": {"positive": 0.30, "negative": 0.30, "neutral": 0.40}, "truncated": False}
        if "truncated" in text:
            return {"label": "positive", "scores": {"positive": 0.9, "negative": 0.05, "neutral": 0.05}, "truncated": True}
        if "invalid output" in text:
            return {"label": "positive", "scores": {"positive": 0.9, "negative": 0.2, "neutral": 0.1}, "truncated": False}
        label = "negative" if "awful" in text else "positive"
        return {
            "label": label,
            "scores": {"positive": 0.05, "negative": 0.9, "neutral": 0.05}
            if label == "negative" else {"positive": 0.9, "negative": 0.05, "neutral": 0.05},
            "truncated": False,
        }


def sample(comment_id, text, *, original=None):
    return YouTubeCommentSample(
        comment_id=comment_id, video_id="video-1", text=text, original_text=original,
        published_at=NOW, subject_index=0,
    )


def request(samples, *, preexcluded=(), comment_exclusions=()):
    return YouTubeSentimentAnalyzerInput(
        scope=AnalysisScope(subject_index=0, subject_name="Confirmed Subject"),
        samples=list(samples),
        preexcluded=list(preexcluded),
        comment_exclusions=list(comment_exclusions),
    )


@pytest.mark.indic_model
def test_real_model_is_local_cached_offline_and_runs_on_cpu(monkeypatch):
    pytest.importorskip("torch", reason="Indic model integration requires the optional torch dependency")
    pytest.importorskip("transformers", reason="Indic model integration requires the optional transformers dependency")
    pytest.importorskip("safetensors", reason="Indic model integration requires the optional safetensors dependency")
    def deny_network(*_args, **_kwargs):
        raise AssertionError("The local Indic test attempted network access.")

    monkeypatch.setattr(socket, "create_connection", deny_network)
    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    load_indic_36m_classifier.cache_clear()
    classifier = load_indic_36m_classifier()
    assert load_indic_36m_classifier() is classifier
    assert str(classifier.device) == "cpu"

    texts = [
        "இந்த படம் மிகவும் அருமையாக உள்ளது, மீண்டும் பார்ப்பேன்",  # Tamil
        "यह सेवा बहुत अच्छी है और मैं खुश हूँ",  # Hindi
        "ಈ ಸಿನಿಮಾ ತುಂಬಾ ಚೆನ್ನಾಗಿದೆ, ಮತ್ತೆ ನೋಡುತ್ತೇನೆ",  # Kannada
        "The service was reliable and surprisingly helpful today",  # English
        "Bahut badhiya phone hai aur battery poora din chalti hai",  # Romanized Hindi
        "இந்த phone ரொம்ப நல்லது and battery lasts all day",  # code mixed
    ]
    result = Indic36mYouTubeSentimentAnalyzer(classifier).analyze(
        request([sample(f"native-{index}", text) for index, text in enumerate(texts)])
    )
    assert len(result.comment_results) == len(texts)
    assert all(item.model == INDIC_MODEL_NAME and item.version == "v0.1" for item in result.comment_results)
    assert all(item.status in {YouTubeSentimentProcessingStatus.SCORED,
                               YouTubeSentimentProcessingStatus.UNCERTAIN} for item in result.comment_results)
    assert all(item.status != YouTubeSentimentProcessingStatus.UNSUPPORTED for item in result.comment_results)
    assert sum(item.status == YouTubeSentimentProcessingStatus.SCORED for item in result.comment_results) == result.metadata.sample_count
    assert result.metadata.content_basis == ContentBasis.YOUTUBE_COMMENT
    assert result.metadata.status in {AnalysisRunStatus.SUCCESS, AnalysisRunStatus.PARTIAL,
                                      AnalysisRunStatus.UNAVAILABLE}
    assert result.metadata.coverage in {AnalysisCoverage.COMPLETE, AnalysisCoverage.PARTIAL,
                                        AnalysisCoverage.UNAVAILABLE}
    assert not any(text in result.model_dump_json() for text in texts)


def test_indic_traces_exclusions_uncertainty_unsupported_and_scored_only_aggregates():
    classifier = FakeClassifier()
    analyzer = Indic36mYouTubeSentimentAnalyzer(classifier, RoutingLanguageDetector())
    input_data = request(
        [
            sample("positive", "This is an excellent and reliable product"),
            sample("short", "ok"),
            sample("unsupported", "unsupported 日本語の感想です"),
            sample("uncertain", "This has low confidence from the model"),
            sample("truncated", "This model result is truncated beyond input length"),
            sample("invalid", "This model has invalid output probabilities"),
            sample("raw", "Cleaned text", original="<p>Original Tamil comment text</p>"),
        ],
        preexcluded=[
            AnalysisExclusionCount(reason=AnalysisExclusionReason.RELEVANCE_UNCERTAIN, count=1),
            AnalysisExclusionCount(reason=AnalysisExclusionReason.EMPTY_TEXT, count=1),
        ],
        comment_exclusions=[
            YouTubeCommentInputExclusion(
                comment_id="review", video_id="video-2", reason=AnalysisExclusionReason.RELEVANCE_UNCERTAIN,
            ),
            YouTubeCommentInputExclusion(
                comment_id="empty", video_id="video-2", reason=AnalysisExclusionReason.EMPTY_TEXT,
            ),
        ],
    )

    result = analyzer.analyze(input_data)

    by_id = {item.comment_id: item for item in result.comment_results}
    assert result.metadata.sample_count == 2
    assert result.distribution.positive_count == 2
    assert result.distribution.negative_count == 0
    assert result.distribution.neutral_count == 0
    assert result.distribution.positive_share == 1.0
    assert by_id["review"].status == YouTubeSentimentProcessingStatus.UNCERTAIN
    assert by_id["review"].reason == AnalysisExclusionReason.RELEVANCE_UNCERTAIN
    assert by_id["empty"].reason == AnalysisExclusionReason.EMPTY_TEXT
    assert by_id["short"].reason == AnalysisExclusionReason.TOO_SHORT
    assert by_id["unsupported"].status == YouTubeSentimentProcessingStatus.UNSUPPORTED
    assert by_id["unsupported"].reason == AnalysisExclusionReason.UNSUPPORTED_LANGUAGE
    assert by_id["uncertain"].reason == AnalysisExclusionReason.LOW_CONFIDENCE
    assert by_id["truncated"].reason == AnalysisExclusionReason.MODEL_INPUT_TRUNCATED
    assert by_id["invalid"].reason == AnalysisExclusionReason.MODEL_OUTPUT_INVALID
    assert "<p>Original Tamil comment text</p>" in classifier.seen
    assert result.metadata.status == AnalysisRunStatus.PARTIAL
    assert result.result_type == "youtube_indic_sentiment"
    assert result.language_counts == [
        YouTubeLanguageCount(language="en", count=5),
        YouTubeLanguageCount(language="fr", count=1),
    ]
    assert by_id["raw"].detected_language == "en"
    assert by_id["raw"].language_confidence == 0.99


def test_optional_dependency_failure_is_explicit_and_never_falls_back(monkeypatch):
    import app.analysis.youtube_sentiment as sentiment_module

    def missing_torch():
        raise ModuleNotFoundError("No module named 'torch'", name="torch")

    monkeypatch.setattr(sentiment_module, "load_indic_36m_classifier", missing_torch)
    result = Indic36mYouTubeSentimentAnalyzer(language_detector=RoutingLanguageDetector()).analyze(
        request([sample("private-id", "This original comment should not enter diagnostics")])
    )

    assert result.result_type == "youtube_indic_sentiment"
    assert result.diagnostic_code == "optional_dependencies_missing"
    assert result.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert result.distribution is None
    assert result.comment_results[0].status == YouTubeSentimentProcessingStatus.FAILED
    assert result.comment_results[0].reason == AnalysisExclusionReason.MODEL_UNAVAILABLE
    assert "This original comment" not in result.model_dump_json()
    restored = AnalysisJobResult.model_validate(
        AnalysisJobResult(analysis_results=[result]).model_dump(mode="json")
    )
    assert restored.analysis_results[0].result_type == "youtube_indic_sentiment"
    assert restored.analysis_results[0].diagnostic_code == "optional_dependencies_missing"


def test_no_prediction_is_emitted_for_unsupported_or_invalid_model_output():
    analyzer = Indic36mYouTubeSentimentAnalyzer(FakeClassifier(), RoutingLanguageDetector())
    result = analyzer.analyze(request([
        sample("unsupported", "unsupported 日本語の感想です"),
        sample("invalid", "This model has invalid output probabilities"),
    ]))
    assert result.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert result.distribution is None
    assert all(item.label is None and item.probabilities is None for item in result.comment_results)


def test_native_indic_and_romanized_code_mixed_text_reach_classifier_unchanged():
    class HindiAndEnglishDetector:
        def detect(self, text):
            language = "hi" if "फोन" in text else "en"
            return LanguageDecision(language, 0.98, 0.75)

    native = "यह फोन बहुत अच्छा है और बैटरी पूरे दिन चलती है"
    code_mixed = "Yeh phone bahut accha hai aur battery poora din chalti hai"
    classifier = FakeClassifier()
    result = Indic36mYouTubeSentimentAnalyzer(classifier, HindiAndEnglishDetector()).analyze(
        request([sample("hindi", native), sample("hinglish", code_mixed)])
    )

    assert classifier.seen == [native, code_mixed]
    assert [row.status for row in result.comment_results] == [
        YouTubeSentimentProcessingStatus.SCORED,
        YouTubeSentimentProcessingStatus.SCORED,
    ]
    assert {row.comment_id: row.detected_language for row in result.comment_results} == {
        "hindi": "hi", "hinglish": "en",
    }


def test_engine_factory_keeps_vader_default_and_requires_explicit_indic_selection():
    from app.analysis.youtube_sentiment import YouTubeCommentSentimentAnalyzer

    assert isinstance(make_youtube_sentiment_analyzer(), YouTubeCommentSentimentAnalyzer)
    assert isinstance(make_youtube_sentiment_analyzer("indic_36m"), Indic36mYouTubeSentimentAnalyzer)
    with pytest.raises(ValueError):
        make_youtube_sentiment_analyzer("automatic-fallback")


def test_sentiment_input_rejects_duplicate_original_comment_ids():
    repeated = sample("same-id", "This is an excellent and reliable product")
    with pytest.raises(ValidationError, match="cannot count one comment ID more than once"):
        request([repeated, repeated.model_copy(update={"video_id": "another-video"})])
