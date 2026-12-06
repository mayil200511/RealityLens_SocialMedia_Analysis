from datetime import datetime, timezone
import pytest
from pydantic import ValidationError

from app.analysis.contracts import (
    AnalysisRunStatus,
    AnalysisScope,
    AnalysisResultMetadata,
    AnalysisCoverage,
    ContentBasis,
    YouTubeCommentSample,
    YouTubeSentimentAnalyzerInput,
    YouTubeTopicResult,
    YouTubeTopicValue,
)
from app.analysis.news_rss_sentiment import LanguageDecision
from app.analysis.youtube_sentiment import build_youtube_sentiment_inputs
from app.analysis.youtube_aspects import YouTubeCommentAspectSentimentAnalyzer
from app.analysis.youtube_topics import YouTubeCommentTopicAnalyzer
from app.collections.contracts import YouTubeCommentRecord
from app.collections.preprocessing import preprocess_records
from app.schemas.analyses import (
    ConfirmedAnalysisConfiguration,
    ConfirmedAnalysisSelection,
    ConfirmedInterpretationSnapshot,
    ConfirmedOptionalAnalysis,
    ConfirmedSourceConfiguration,
)
from app.schemas.query_understanding import QueryIntent, QuerySubject, SubjectType
from app.schemas.user_settings import YoutubeSamplingPreferences


NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


class EnglishDetector:
    def detect(self, _text):
        return LanguageDecision("en", 0.99, 0.8)


class FrenchDetector:
    def detect(self, _text):
        return LanguageDecision("fr", 0.99, 0.8)


class MixedTopicDetector:
    def detect(self, text):
        return LanguageDecision("fr" if "ह" in text else "en", 0.99, 0.8)


class TopicScorer:
    def polarity_scores(self, text):
        return {"compound": 0.8 if "excellent" in text else -0.8}


def request(samples, *, subject="Samsung", aspects=()):
    return YouTubeSentimentAnalyzerInput(
        scope=AnalysisScope(subject_index=0, subject_name=subject, matched_aspects=list(aspects)),
        samples=samples,
    )


def sample(comment_id, text, aspects=(), subject_index=0):
    return YouTubeCommentSample(
        comment_id=comment_id,
        video_id="video-1",
        text=text,
        published_at=NOW,
        subject_index=subject_index,
        matched_aspects=list(aspects),
    )


def test_topic_analyzer_groups_recurring_comment_phrases_with_readable_labels():
    samples = []
    for index in range(3):
        samples.append(sample(
            f"battery-{index}",
            f"Samsung battery endurance is excellent and battery performance lasts longer in daily use {index}",
        ))
    for index in range(3):
        samples.append(sample(
            f"camera-{index}",
            f"Samsung camera optics show sharp sensor focus and camera detail looks very clear {index}",
        ))
    result = YouTubeCommentTopicAnalyzer(EnglishDetector()).analyze(request(samples))
    assert result.metadata.status == AnalysisRunStatus.SUCCESS
    assert result.metadata.sample_count == 6
    assert sorted(item.sample_count for item in result.topics) == [3, 3]
    assert all(item.label for item in result.topics)
    assert {item.label for item in result.topics} == {"Battery", "Camera"}
    assert all(len(item.comment_ids) == item.sample_count for item in result.topics)
    assert {comment_id for item in result.topics for comment_id in item.comment_ids} == {
        *(f"battery-{index}" for index in range(3)), *(f"camera-{index}" for index in range(3)),
    }
    serialized = result.model_dump_json()
    assert '"label"' in serialized
    assert "battery-0" in serialized
    assert "Samsung battery endurance" not in serialized


def test_topic_analyzer_keeps_identical_text_when_comment_ids_differ():
    text = "Samsung camera optics show sharp sensor focus and clear detail every day"
    result = YouTubeCommentTopicAnalyzer(EnglishDetector()).analyze(request([
        sample("same-text-1", text), sample("same-text-2", text),
    ]))
    assert result.metadata.sample_count == 2


def test_topic_analysis_handles_empty_small_and_unsupported_inputs():
    analyzer = YouTubeCommentTopicAnalyzer(EnglishDetector())
    empty = analyzer.analyze(request([]))
    assert empty.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert empty.topics == []
    small = analyzer.analyze(request([
        sample("one", "Samsung battery endurance is excellent in daily use for everyone")
    ]))
    assert small.metadata.status == AnalysisRunStatus.PARTIAL
    unsupported = YouTubeCommentTopicAnalyzer(FrenchDetector()).analyze(request([
        sample("fr", "Samsung battery endurance is excellent in daily use for everyone")
    ]))
    assert unsupported.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert unsupported.topics == []
    assert unsupported.exclusions[0].reason.value == "unsupported_language"


def test_non_english_comments_are_excluded_only_from_topics_and_not_removed_from_input():
    english = sample("en", "Samsung battery endurance is excellent and performance lasts every day")
    non_english = sample("hi", "यह फोन बहुत अच्छा है और इसकी बैटरी पूरे दिन चलती है")
    input_data = request([english, non_english])
    result = YouTubeCommentTopicAnalyzer(MixedTopicDetector()).analyze(input_data)
    assert result.metadata.sample_count == 1
    assert result.unassigned_count == 1
    assert result.exclusions[0].reason.value == "unsupported_language"
    assert [item.comment_id for item in input_data.samples] == ["en", "hi"]
    assert input_data.samples[1].text == non_english.text


def test_topics_do_not_force_comments_without_shared_keyword_evidence():
    samples = [
        sample("one", "Samsung batteries overheat during regular commutes after updates"),
        sample("two", "Samsung cameras focus slowly despite bright indoor lighting"),
    ]
    result = YouTubeCommentTopicAnalyzer(EnglishDetector()).analyze(request(samples))
    assert result.metadata.status == AnalysisRunStatus.PARTIAL
    assert result.topics == []
    assert result.metadata.sample_count == 2
    assert result.unassigned_count == 2
    assert result.unassigned_comment_ids == ["one", "two"]


def test_topic_contract_rejects_double_counted_comment_ids():
    metadata = AnalysisResultMetadata(
        subject_index=0, subject_name="Samsung", status=AnalysisRunStatus.PARTIAL,
        content_basis=ContentBasis.YOUTUBE_COMMENT, method="test", version="test-v1",
        sample_count=2, records_seen=2, coverage=AnalysisCoverage.PARTIAL,
    )
    with pytest.raises(ValidationError, match="cannot be assigned to multiple topics"):
        YouTubeTopicResult(
            metadata=metadata,
            topics=[
                YouTubeTopicValue(
                    topic_id="topic_0123456789abcdef", label="Battery", sample_count=1,
                    sample_share=0.5, comment_ids=["same-comment"],
                ),
                YouTubeTopicValue(
                    topic_id="topic_abcdef0123456789", label="Camera", sample_count=1,
                    sample_share=0.5, comment_ids=["same-comment"],
                ),
            ],
        )


def test_non_english_filter_does_not_mutate_comments_used_by_sentiment_builder():
    from app.analysis.youtube_sentiment import build_youtube_sentiment_inputs
    from app.collections.contracts import YouTubeCommentRecord

    comments = [
        YouTubeCommentRecord("en", "video-1", "Samsung battery life is excellent and lasts all day", NOW, None, 0, NOW),
        YouTubeCommentRecord("ta", "video-1", "Samsung இந்த phone ரொம்ப நல்லது மற்றும் battery நீண்ட நேரம் நீடிக்கும்", NOW, None, 0, NOW),
    ]
    built = build_youtube_sentiment_inputs(comments, [QuerySubject(name="Samsung", subject_type=SubjectType.COMPANY_OR_BRAND)])
    request_data = built[0]
    original_samples = list(request_data.samples)
    YouTubeCommentTopicAnalyzer(FrenchDetector()).analyze(request_data)
    assert request_data.samples == original_samples
    assert {sample.comment_id for sample in request_data.samples} == {"en", "ta"}


def test_aspect_sentiment_counts_are_independent_and_subject_scoped():
    samples = []
    for index in range(5):
        samples.append(sample(
            f"camera-{index}",
            f"Samsung camera quality is excellent and the camera image remains clear for daily use {index}",
            ["camera"],
        ))
        samples.append(sample(
            f"battery-{index}",
            f"Samsung battery life is awful and the battery drains quickly during normal use {index}",
            ["battery"],
        ))
    result = YouTubeCommentAspectSentimentAnalyzer(TopicScorer(), EnglishDetector()).analyze(
        request(samples, aspects=["camera", "battery"])
    )
    assert result.metadata.status == AnalysisRunStatus.SUCCESS
    by_id = {item.aspect_id: item.distribution for item in result.aspects}
    assert len(by_id) == 2
    assert sorted((d.positive_count, d.negative_count) for d in by_id.values()) == [(0, 5), (5, 0)]
    serialized = result.model_dump_json()
    assert "camera-0" not in serialized and "battery-0" not in serialized
    assert '"camera"' not in serialized and '"battery"' not in serialized


def test_aspect_analyzer_keeps_identical_text_when_comment_ids_differ():
    text = "Samsung camera quality is excellent and the camera image remains clear daily"
    result = YouTubeCommentAspectSentimentAnalyzer(TopicScorer(), EnglishDetector()).analyze(
        request([sample("same-text-1", text, ["camera"]), sample("same-text-2", text, ["camera"])],
                aspects=["camera"])
    )
    assert result.metadata.sample_count == 2
    assert result.aspects[0].distribution.positive_count == 2


def test_aspect_analysis_handles_empty_and_unsupported_language_safely():
    empty = YouTubeCommentAspectSentimentAnalyzer(TopicScorer(), EnglishDetector()).analyze(
        request([], aspects=["camera"])
    )
    assert empty.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert empty.aspects == []
    sample_text = "Samsung camera quality is excellent and the camera image remains clear for daily use"
    unsupported = YouTubeCommentAspectSentimentAnalyzer(TopicScorer(), FrenchDetector()).analyze(
        request([sample("fr", sample_text, ["camera"])], aspects=["camera"])
    )
    assert unsupported.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert unsupported.aspects == []
    assert unsupported.metadata.sample_count == 0


def test_confirmed_subject_aspects_flow_independently_to_youtube_analysis_inputs():
    confirmed = ConfirmedAnalysisConfiguration(
        interpretation=ConfirmedInterpretationSnapshot(
            original_query="Compare Arbor Mobility and Copper Audio public comments",
            intent=QueryIntent.COMPARISON,
            subjects=[
                QuerySubject(
                    name="Arbor Mobility", subject_type=SubjectType.COMPANY_OR_BRAND,
                    aspects=["battery endurance"],
                ),
                QuerySubject(
                    name="Copper Audio", subject_type=SubjectType.PRODUCT,
                    aspects=["noise cancellation"],
                ),
            ],
            aspects=["unassigned global facet"],
            interpretation_version="6.2",
        ),
        sources=ConfirmedSourceConfiguration(),
        youtube_sampling=YoutubeSamplingPreferences(
            max_relevant_videos=1, comments_per_video=5, max_target_comments=10,
        ),
        analyses=ConfirmedAnalysisSelection(
            sentiment_enabled=True,
            engagement_enabled=False,
            optional_analyses=[ConfirmedOptionalAnalysis.ASPECT_BASED_SENTIMENT],
        ),
    )
    subjects = confirmed.interpretation.subjects
    comments = [
        YouTubeCommentRecord(
            comment_id=f"arbor-{index}", video_id="arbor-video",
            text=f"Arbor Mobility battery endurance is excellent and dependable during everyday travel {index}.",
            published_at=NOW, updated_at=None, like_count=0, retrieved_at=NOW,
        )
        for index in range(5)
    ] + [
        YouTubeCommentRecord(
            comment_id=f"copper-{index}", video_id="copper-video",
            text=f"Copper Audio noise cancellation is excellent and effective in a busy room {index}.",
            published_at=NOW, updated_at=None, like_count=0, retrieved_at=NOW,
        )
        for index in range(5)
    ]

    preprocessed = preprocess_records(comments, subjects)
    assert len(preprocessed.records) == 10
    assert all(len(record.relevance) == 1 for record in preprocessed.records)
    assert {
        (record.relevance[0].subject_index, record.relevance[0].matched_aspects)
        for record in preprocessed.records
    } == {
        (0, ("battery endurance",)),
        (1, ("noise cancellation",)),
    }

    requests = build_youtube_sentiment_inputs(comments, subjects)
    arbor, copper = requests[0], requests[1]
    assert (arbor.scope.subject_index, arbor.scope.subject_name, arbor.scope.matched_aspects) == (
        0, "Arbor Mobility", ["battery endurance"]
    )
    assert (copper.scope.subject_index, copper.scope.subject_name, copper.scope.matched_aspects) == (
        1, "Copper Audio", ["noise cancellation"]
    )
    assert "unassigned global facet" not in arbor.scope.matched_aspects
    assert "unassigned global facet" not in copper.scope.matched_aspects
    assert len(arbor.samples) == len(copper.samples) == 5
    assert all(sample.subject_index == 0 and sample.matched_aspects == ["battery endurance"] for sample in arbor.samples)
    assert all(sample.subject_index == 1 and sample.matched_aspects == ["noise cancellation"] for sample in copper.samples)
    assert {sample.comment_id for sample in arbor.samples}.isdisjoint(
        sample.comment_id for sample in copper.samples
    )

    analyzer = YouTubeCommentAspectSentimentAnalyzer(TopicScorer(), EnglishDetector())
    arbor_result = analyzer.analyze(arbor)
    copper_result = analyzer.analyze(copper)
    assert arbor_result.metadata.subject_index == 0
    assert copper_result.metadata.subject_index == 1
    assert arbor_result.metadata.sample_count == copper_result.metadata.sample_count == 5
    assert arbor_result.metadata.status == copper_result.metadata.status == AnalysisRunStatus.SUCCESS
    assert arbor_result.aspects[0].aspect_id != copper_result.aspects[0].aspect_id
