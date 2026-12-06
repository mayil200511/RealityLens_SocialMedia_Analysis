"""Offline app-level YouTube preprocessing checks with tiny deterministic data."""

from datetime import datetime, timezone

from app.analysis.youtube_sentiment import build_youtube_sentiment_inputs
from app.collections.contracts import YouTubeCommentRecord, YouTubeVideoRecord
from app.collections.preprocessing import preprocess_records
from app.schemas.query_understanding import QuerySubject, SubjectType


NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)


def test_local_youtube_records_preprocess_without_network_and_keep_subjects_isolated():
    subjects = [
        QuerySubject(name="Alpha", subject_type=SubjectType.COMPANY_OR_BRAND, aspects=["battery"]),
        QuerySubject(name="Beta", subject_type=SubjectType.COMPANY_OR_BRAND, aspects=["camera"]),
    ]
    videos = [
        YouTubeVideoRecord("alpha-id", "Alpha phone battery", None, NOW, 10, 1, 1,
                           "https://www.youtube.com/watch?v=alpha-id", NOW),
        YouTubeVideoRecord("beta-id", "Beta phone camera", None, NOW, 20, 2, 1,
                           "https://www.youtube.com/watch?v=beta-id", NOW),
    ]
    comments = [
        YouTubeCommentRecord("alpha-comment", "alpha-id",
                             "The Alpha battery lasts all day and works reliably for everyday use.",
                             NOW, None, 0, NOW),
        YouTubeCommentRecord("beta-comment", "beta-id",
                             "The Beta camera takes sharp photos with clear image quality in ordinary lighting.",
                             NOW, None, 0, NOW),
    ]

    processed = preprocess_records(comments, subjects, parent_records=videos)
    ownership = {
        item.source_record.comment_id: {match.subject_index for match in item.relevance}
        for item in processed.records
    }
    assert ownership == {"alpha-comment": {0}, "beta-comment": {1}}

    requests = build_youtube_sentiment_inputs(comments, subjects, videos=videos)
    assert requests[0].scope.matched_aspects == ["battery"]
    assert requests[0].samples[0].matched_aspects == ["battery"]
    assert requests[1].scope.matched_aspects == ["camera"]
    assert requests[1].samples[0].matched_aspects == ["camera"]
