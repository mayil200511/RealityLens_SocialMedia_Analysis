"""In-memory preprocessing and mocked Wikipedia context tests."""

from datetime import datetime, timezone
from urllib.error import HTTPError

import pytest
from pydantic import ValidationError

from app.collections.contracts import (
    CollectionSource,
    NewsRssArticleRecord,
    SafeSourceErrorCode,
    SourceOutcome,
    SourceOutcomeStatus,
    WikipediaContextRecord,
    YouTubeCommentRecord,
    YouTubeVideoRecord,
)
from app.collections.preprocessing import (
    clean_text,
    normalize_timestamp,
    normalized_text_fingerprint,
    preprocess_outcome,
    preprocess_records,
)
from app.collections.wikipedia import SecureWikipediaTransport, WikipediaContextProvider, WikipediaRequestError
from app.core.config import Settings, generate_auth_secret
from app.query_understanding.engine import RuleBasedQueryInterpreter
from app.schemas.analysis_results import AnalysisJobResult
from app.schemas.analyses import ConfirmedAnalysisConfiguration
from app.schemas.query_understanding import QuerySubject


def subjects():
    return [
        QuerySubject(name="Samsung", subject_type="company_or_brand", context="smartphones", aspects=["camera", "battery life"]),
        QuerySubject(name="Apple", subject_type="company_or_brand", aspects=["privacy"]),
    ]


def test_cleaning_removes_markup_hidden_content_controls_and_normalizes_unicode():
    value = "<p>Ｓａｍｓｕｎｇ&nbsp;camera</p><script>secret()</script>\u200b"
    assert clean_text(value) == "Samsung camera"
    assert normalized_text_fingerprint("Samsung   CAMERA") == normalized_text_fingerprint(" samsung camera ")


def test_timestamps_normalize_utc_and_invalid_values_become_none():
    assert normalize_timestamp("2026-12-01T08:00:00+05:30") == datetime(2026, 12, 1, 2, 30, tzinfo=timezone.utc)
    assert normalize_timestamp(datetime(2026, 12, 1, 2, 30)) == datetime(2026, 12, 1, 2, 30, tzinfo=timezone.utc)
    assert normalize_timestamp("not a timestamp") is None
    assert normalize_timestamp(None) is None


def test_preprocessing_deduplicates_youtube_comments_only_by_source_identity():
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    records = [
        YouTubeVideoRecord("v1", "Samsung smartphones first", None, None, 10, None, None, "https://video.example/watch/1", now),
        YouTubeVideoRecord("v2", "Samsung smartphones second", None, None, 20, None, None, "https://video.example/watch/1", now),
        YouTubeCommentRecord("c1", "v1", "Samsung camera is clear", None, now, 2, now),
        YouTubeCommentRecord("c2", "v2", " Samsung camera is clear ", now, None, 1, now),
        YouTubeCommentRecord("c1", "v3", "Samsung camera differs", now, None, 1, now),
    ]
    result = preprocess_records(records, subjects())
    assert len(result.records) == 3
    assert result.dropped_duplicates == 2
    assert result.records[0].source_record.view_count == 10
    assert result.records[1].timestamp == now
    assert result.records[1].provider_id == "c1"
    assert result.records[2].provider_id == "c2"
    assert result.records[1].source_record.text == "Samsung camera is clear"
    assert result.decisions[-1].reason == "duplicate_platform_comment_id"


def test_youtube_relevance_uses_confirmed_alias_and_parent_video_context():
    now = datetime.now(timezone.utc)
    subject = QuerySubject(
        name="Mysore Palace", subject_type="topic", aliases=["Amba Vilas Palace"],
    )
    video = YouTubeVideoRecord(
        "palace-video", "Mysore Palace illumination ceremony", "Night lighting event",
        now, None, None, None, "https://video.example/palace", now,
    )
    alias_comment = YouTubeCommentRecord(
        "alias", "elsewhere", "Amba Vilas Palace looks beautiful at night", now, None, 0, now,
    )
    contextual = YouTubeCommentRecord(
        "contextual", "palace-video", "The illumination looks beautiful at night", now, None, 0, now,
    )
    uncertain = YouTubeCommentRecord(
        "uncertain", "palace-video", "Thanks for sharing this video", now, None, 0, now,
    )
    irrelevant = YouTubeCommentRecord(
        "irrelevant", "other", "I enjoyed a recipe for lemon cake", now, None, 0, now,
    )

    result = preprocess_records(
        [alias_comment, contextual, uncertain, irrelevant], [subject], parent_records=[video],
    )

    assert [item.provider_id for item in result.records] == ["alias", "contextual"]
    assert result.records[0].relevance[0].classification.value == "DIRECT"
    assert result.records[0].relevance[0].reason == "confirmed_alias_match"
    assert result.records[1].relevance[0].classification.value == "CONTEXTUAL"
    assert result.records[1].relevance[0].reason == "comment_overlaps_linked_video_metadata"
    assert [item.provider_id for item in result.review_records] == ["uncertain"]
    assert result.review_records[0].relevance_decisions[0].classification.value == "UNCERTAIN"
    assert result.review_records[0].relevance_decisions[0].reason
    assert result.dropped_uncertain == 1
    assert result.dropped_irrelevant == 1
    assert result.decisions[-1].relevance[0].classification.value == "IRRELEVANT"


def test_youtube_subject_relevance_remains_isolated_for_arbitrary_subjects():
    now = datetime.now(timezone.utc)
    subjects_for_test = [
        QuerySubject(name="Arbor Mobility", subject_type="company_or_brand", aliases=["Arbor EV"]),
        QuerySubject(name="Copper Audio", subject_type="product", aliases=["Copper Headphones"]),
    ]
    records = [
        YouTubeCommentRecord("a", "av", "Arbor EV battery range is excellent", now, None, 0, now),
        YouTubeCommentRecord("c", "cv", "Copper Headphones sound quality is excellent", now, None, 0, now),
    ]
    result = preprocess_records(records, subjects_for_test)
    assert [item.provider_id for item in result.records] == ["a", "c"]
    assert [item.relevance[0].subject_index for item in result.records] == [0, 1]
    assert [item.relevance[0].subject_name for item in result.records] == ["Arbor Mobility", "Copper Audio"]
    assert all(len(item.relevance) == 1 for item in result.records)


def test_relevance_is_scoped_to_subject_and_aspects():
    now = datetime.now(timezone.utc)
    record = YouTubeCommentRecord("c1", "v1", "Samsung camera quality is good", now, now, 0, now)
    result = preprocess_records([record], subjects())
    assert len(result.records) == 1
    relevance = result.records[0].relevance
    assert len(relevance) == 1
    assert relevance[0].subject_name == "Samsung"
    assert relevance[0].subject_matched is True
    assert relevance[0].matched_aspects == ("camera",)
    assert relevance[0].context_matched is False


def test_space_x_research_query_matches_confirmed_entity_not_query_tail():
    interpretation = RuleBasedQueryInterpreter().interpret(
        "SpaceX owner", settings()
    )
    candidate = interpretation.subjects[0]
    confirmed_subject = QuerySubject(
        name=candidate.name,
        subject_type=candidate.subject_type,
        context=candidate.context,
        aspects=list(candidate.aspects),
    )
    now = datetime.now(timezone.utc)
    records = [
        NewsRssArticleRecord(
            "https://feed.example/rss", "https://feed.example/spacex", "spacex",
            "Publisher", "SpaceX announces a new launch", "Rocket programme update", now, now,
        ),
        NewsRssArticleRecord(
            "https://feed.example/rss", "https://feed.example/other", "other",
            "Publisher", "Company owner discusses a new launch", "Owner interview", now, now,
        ),
    ]

    assert confirmed_subject.name == "SpaceX"
    assert confirmed_subject.context is None
    result = preprocess_records(records, [confirmed_subject])

    assert [item.source_record.guid for item in result.records] == ["spacex"]
    assert result.dropped_irrelevant == 1


def test_canonical_entity_alias_matches_without_research_query_terms():
    now = datetime.now(timezone.utc)
    record = NewsRssArticleRecord(
        "https://feed.example/rss", "https://feed.example/space-x", "space-x",
        "Publisher", "Space X launches a new vehicle", "Mission update", now, now,
    )

    result = preprocess_records(
        [record], [QuerySubject(name="SpaceX", subject_type="company_or_brand", aliases=["Space X"])]
    )

    assert len(result.records) == 1
    assert result.records[0].relevance[0].subject_matched is True


def test_empty_and_irrelevant_content_are_counted_without_losing_source_outcome():
    now = datetime.now(timezone.utc)
    empty = YouTubeCommentRecord("c-empty", "v", "<script>hidden</script>", None, None, None, now)
    irrelevant = YouTubeCommentRecord("c-other", "v", "A story about gardening", now, None, 0, now)
    result = preprocess_records([empty, irrelevant], subjects())
    assert result.records == ()
    assert result.dropped_empty == 1
    assert result.dropped_irrelevant == 1


def test_source_outcome_status_errors_and_identity_are_preserved():
    now = datetime.now(timezone.utc)
    record = YouTubeCommentRecord("c", "v", "Samsung camera sample", now, None, 0, now)
    source_outcome = SourceOutcome(
        source=CollectionSource.YOUTUBE,
        status=SourceOutcomeStatus.PARTIAL,
        records=(record,),
        error_codes=(SafeSourceErrorCode.CONTENT_UNAVAILABLE,),
    )
    processed = preprocess_outcome(source_outcome, subjects())
    assert processed.source == source_outcome.source
    assert processed.status == source_outcome.status
    assert processed.error_codes == source_outcome.error_codes
    assert processed.preprocessing.records[0].source_record is record


def test_invalid_published_timestamp_falls_back_to_retrieval_timestamp():
    retrieved = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
    record = NewsRssArticleRecord("https://feed.test/rss", None, None, "Publisher", "Samsung report", "Summary", "invalid", retrieved)  # type: ignore[arg-type]
    prepared = preprocess_records([record], subjects()).records[0]
    assert prepared.timestamp == retrieved
    assert prepared.source_record is record
    assert prepared.source == CollectionSource.NEWS_RSS


def wikipedia_config(enabled=True):
    payload = {
        "interpretation": {
            "original_query": "Samsung smartphones camera",
            "intent": "product_reviews",
            "subjects": [{"name": "Samsung", "subject_type": "company_or_brand", "context": "smartphones", "aspects": ["camera"]}],
            "interpretation_version": "6.1",
        },
        "sources": {"wikipedia_background_context": enabled},
    }
    return ConfirmedAnalysisConfiguration.model_validate(payload).model_dump(mode="json")


class MockWikipediaTransport:
    def __init__(self, response):
        self.response = response
        self.params = None

    def get_json(self, params, timeout, max_bytes):
        self.params = (params, timeout, max_bytes)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def settings():
    return Settings(_env_file=None, auth_secret_key=generate_auth_secret())


def test_wikipedia_provider_returns_attributed_revision_and_license_metadata_separately():
    transport = MockWikipediaTransport({
        "query": {
            "rightsinfo": {"url": "https://creativecommons.org/licenses/by-sa/4.0/"},
            "pages": [{
                "pageid": 123,
                "title": "Samsung Electronics",
                "extract": "Samsung is a company producing smartphones and cameras.",
                "fullurl": "https://untrusted.example/ignore",
                "revisions": [{"revid": 456, "timestamp": "2026-11-30T12:00:00+05:30"}],
            }],
        }
    })
    outcome = WikipediaContextProvider(settings(), transport).collect(wikipedia_config())
    assert outcome.source == CollectionSource.WIKIPEDIA
    assert outcome.status == SourceOutcomeStatus.SUCCESS
    record = outcome.records[0]
    assert record.page_title == "Samsung Electronics"
    assert record.page_url == "https://en.wikipedia.org/wiki/Samsung_Electronics"
    assert record.revision_id == 456
    assert record.revision_at == datetime(2026, 11, 30, 6, 30, tzinfo=timezone.utc)
    assert record.license_url == "https://creativecommons.org/licenses/by-sa/4.0/"
    assert record.retrieved_at.tzinfo == timezone.utc
    assert transport.params[0]["gsrlimit"] == "3"
    prepared = preprocess_records(outcome.records, subjects())
    assert prepared.records[0].source == CollectionSource.WIKIPEDIA
    assert prepared.records[0].opinion_eligible is False


def test_wikipedia_is_unavailable_when_not_selected_and_makes_no_request():
    transport = MockWikipediaTransport({})
    outcome = WikipediaContextProvider(settings(), transport).collect(wikipedia_config(False))
    assert outcome.status == SourceOutcomeStatus.UNAVAILABLE
    assert outcome.error_codes == (SafeSourceErrorCode.POLICY_BLOCKED,)
    assert transport.params is None


def test_wikipedia_errors_are_safe_and_optional_license_gaps_are_partial():
    failed = WikipediaContextProvider(settings(), MockWikipediaTransport(WikipediaRequestError(SafeSourceErrorCode.TIMEOUT))).collect(wikipedia_config())
    assert failed.status == SourceOutcomeStatus.FAILED
    assert failed.error_codes == (SafeSourceErrorCode.TIMEOUT,)
    response = {"query": {"pages": [{"title": "Samsung", "extract": "Samsung smartphone background", "revisions": [{"revid": 1}]}]}}
    partial = WikipediaContextProvider(settings(), MockWikipediaTransport(response)).collect(wikipedia_config())
    assert partial.status == SourceOutcomeStatus.PARTIAL
    assert partial.records[0].license_url is None
    assert partial.error_codes == (SafeSourceErrorCode.CONTENT_UNAVAILABLE,)


def test_wikipedia_rejects_success_response_without_expected_query_pages_shape():
    outcome = WikipediaContextProvider(
        settings(), MockWikipediaTransport({"query": {"rightsinfo": {"url": "https://creativecommons.org/licenses/by-sa/4.0/"}}})
    ).collect(wikipedia_config())
    assert outcome.status == SourceOutcomeStatus.FAILED
    assert outcome.records == ()
    assert outcome.error_codes == (SafeSourceErrorCode.INVALID_RESPONSE,)


def test_wikipedia_transport_uses_fixed_api_and_rejects_redirects(monkeypatch):
    import app.collections.wikipedia as wikipedia_module

    observed = {}

    class Opener:
        def open(self, request, timeout):
            observed["url"] = request.full_url
            observed["user_agent"] = request.get_header("User-agent")
            observed["timeout"] = timeout
            raise HTTPError(request.full_url, 302, "redirect", {}, None)

    monkeypatch.setattr(wikipedia_module, "build_opener", lambda *_args: Opener())
    with pytest.raises(WikipediaRequestError) as error:
        SecureWikipediaTransport().get_json({"action": "query"}, 4, 1024)
    assert error.value.code == SafeSourceErrorCode.POLICY_BLOCKED
    assert observed["url"].startswith("https://en.wikipedia.org/w/api.php?")
    assert observed["user_agent"].startswith("RealityLens/")
    assert observed["timeout"] == 4


def test_raw_wikipedia_context_is_rejected_by_persisted_result_schema():
    with pytest.raises(ValidationError):
        AnalysisJobResult.model_validate({"source_outcomes": {"wikipedia": {"status": "success", "raw_text": "raw encyclopedia context"}}})
    with pytest.raises(ValidationError):
        AnalysisJobResult.model_validate({"analysis_summaries": [{"source": "wikipedia", "analysis": "sentiment_analysis", "subject_index": 0, "sample_count": 1}]})
    for raw_field in ("description", "article_text", "comment_text", "wikipedia_text"):
        with pytest.raises(ValidationError):
            AnalysisJobResult.model_validate({raw_field: "temporary external content"})
