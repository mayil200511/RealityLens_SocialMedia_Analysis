"""Mocked tests for the temporary YouTube metadata collector."""

from datetime import datetime, timezone
from threading import Event

import pytest

from app.collections.contracts import CollectionSource, SafeSourceErrorCode, SourceOutcomeStatus
from app.collections.youtube import (
    UrllibYouTubeTransport,
    YouTubeRequestError,
    YouTubeVideoMetadataCollector,
    _map_http_error,
)
from app.collections.youtube_quota import YouTubeCommentPageBudget
from app.worker.processor import CollectionAnalysisProcessor
from app.collections.preprocessing import CollectionCancelled
from app.analysis.contracts import (
    YouTubeApprovalStatus,
    YouTubeDerivedMetricsPolicyGate,
    YouTubeExternalApprovalEvidence,
    YouTubePolicyUse,
)
from app.core.config import Settings, generate_auth_secret


def config_payload(**sampling):
    payload = {
        "interpretation": {
            "original_query": "Samsung Galaxy S26 reviews",
            "intent": "product_reviews",
            "subjects": [{"name": "Samsung Galaxy S26", "subject_type": "product", "context": "reviews"}],
            "interpretation_version": "6.1",
        },
    }
    if sampling:
        payload["youtube_sampling"] = sampling.get("youtube_sampling", sampling)
    return payload


def metadata_only_config():
    payload = config_payload()
    payload["analyses"] = {
        "sentiment_enabled": False,
        "engagement_enabled": True,
        "optional_analyses": [],
    }
    return payload


class MockTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get_json(self, path, params, api_key, timeout, max_bytes):
        self.calls.append((path, params, timeout, max_bytes))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def settings(**kwargs):
    return Settings(_env_file=None, auth_secret_key=generate_auth_secret(), youtube_api_key="mock-key-not-real", **kwargs)


def approval_evidence(uses, *, status=YouTubeApprovalStatus.APPROVED, client="client", project="project"):
    from datetime import timedelta

    now = datetime.now(timezone.utc)
    return YouTubeExternalApprovalEvidence(
        authority="youtube_api_services", case_reference="synthetic-test-evidence",
        client_id=client, project_id=project, status=status,
        permitted_uses=frozenset(uses) if status == YouTubeApprovalStatus.APPROVED else frozenset(),
        signed_evidence="synthetic-test-evidence-material-1234567890",
        valid_from=now - timedelta(minutes=1), expires_at=now + timedelta(minutes=5),
    )


class FakeQuotaBudget:
    def __init__(self):
        self.reservations = []
        self.exhausted = []

    def reserve(self, project_id, bucket, units, limit, *, now=None):
        self.reservations.append((project_id, bucket, units, limit))
        return True

    def mark_exhausted(self, project_id, bucket, limit, *, now=None):
        self.exhausted.append((project_id, bucket, limit))


def new_collector(active_settings, transport, **kwargs):
    kwargs.setdefault("quota_budget", FakeQuotaBudget())
    return YouTubeVideoMetadataCollector(active_settings, transport, **kwargs)


def test_collects_video_metadata_and_available_statistics_only():
    transport = MockTransport([
        {"items": [{"id": {"videoId": "abc_123"}, "snippet": {"title": "Galaxy S26", "description": "temporary description", "publishedAt": "2026-11-30T12:00:00Z"}}]},
        {"items": [{"id": "abc_123", "snippet": {"title": "Galaxy S26", "description": "temporary description", "publishedAt": "2026-11-30T12:00:00Z"}, "statistics": {"viewCount": "1234", "likeCount": "25"}}]},
    ])
    outcome = approved_collector(transport).collect(metadata_only_config())
    assert outcome.status == SourceOutcomeStatus.SUCCESS
    assert len(outcome.records) == 1
    record = outcome.records[0]
    assert record.title == "Galaxy S26"
    assert record.description == "temporary description"
    assert record.published_at == datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
    assert (record.view_count, record.like_count, record.comment_count) == (1234, 25, None)
    assert record.canonical_url == "https://www.youtube.com/watch?v=abc_123"
    assert transport.calls[0][0] == "search"
    assert transport.calls[0][1]["type"] == "video"
    assert transport.calls[0][1]["maxResults"] == "50"
    assert "Samsung Galaxy S26 reviews" in transport.calls[0][1]["q"]
    assert "Samsung Galaxy S26" in transport.calls[0][1]["q"]


def test_comment_collection_is_skipped_when_no_comment_analysis_is_selected():
    transport = MockTransport(metadata_responses(["v1"]))
    config = config_payload()
    config["analyses"] = {
        "sentiment_enabled": False,
        "engagement_enabled": True,
        "optional_analyses": ["trend_analysis"],
    }
    result = approved_collector(transport).collect(config)
    assert result.status == SourceOutcomeStatus.SUCCESS
    assert [path for path, *_ in transport.calls] == ["search", "videos"]


def test_search_is_capped_at_five_and_preserves_result_order():
    search_items = [{"id": {"videoId": f"v{i}"}, "snippet": {"title": f"Video {i}"}} for i in range(8)]
    details = [{"id": f"v{i}", "statistics": {}} for i in range(5)]
    transport = MockTransport([{"items": search_items}, {"items": details}])
    outcome = approved_collector(transport).collect(metadata_only_config())
    assert len(outcome.records) == 5
    assert [record.video_id for record in outcome.records] == [f"v{i}" for i in range(5)]
    assert transport.calls[0][1]["maxResults"] == "50"


def multi_subject_config(sampling):
    return {
        "interpretation": {
            "original_query": "Compare Alpha camera and Beta camera",
            "intent": "comparison",
            "subjects": [
                {"name": "Alpha", "subject_type": "product", "context": "Alpha camera"},
                {"name": "Beta", "subject_type": "product", "context": "Beta camera"},
            ],
            "comparison_relationships": [
                {"first_subject": "Alpha", "second_subject": "Beta", "relationship": "compared_with"}
            ],
            "interpretation_version": "6.1",
        },
        "youtube_sampling": sampling,
    }


def search_item(video_id):
    return {"id": {"videoId": video_id}, "snippet": {"title": f"Video {video_id}"}}


def test_video_sampling_is_fair_per_subject_and_round_robin_deduplicates():
    ids = ["alpha-1", "shared", "alpha-2", "beta-1", "shared", "beta-2"]
    transport = MockTransport([
        {"items": [search_item(value) for value in ("alpha-1", "shared", "alpha-2")]},
        {"items": [search_item(value) for value in ("beta-1", "shared", "beta-2")]},
        {"items": [{"id": value, "snippet": {"title": f"Video {value}"}, "statistics": {}} for value in ids if value != "shared"]
         + [{"id": "shared", "snippet": {"title": "Video shared"}, "statistics": {}}]},
    ])
    config = multi_subject_config({
        "max_relevant_videos": 2, "comments_per_video": 100, "max_target_comments": 400,
    })
    result = approved_collector(transport).collect(config)
    selected = {record.video_id for record in result.records}
    assert selected == {"alpha-1", "beta-1", "shared", "beta-2"}
    search_calls = [call for call in transport.calls if call[0] == "search"]
    assert len(search_calls) == 2
    assert "Alpha" in search_calls[0][1]["q"] and "Beta" not in search_calls[0][1]["q"]
    assert "Beta" in search_calls[1][1]["q"] and "Alpha" not in search_calls[1][1]["q"]
    assert all(call[1]["maxResults"] == "50" for call in search_calls)
    assert len([call for call in transport.calls if call[0] == "videos"]) == 1


def test_comment_sampling_splits_total_budget_evenly_between_subjects():
    transport = MockTransport([
        {"items": [search_item("alpha-video")]},
        {"items": [search_item("beta-video")]},
        {"items": [
            {"id": "alpha-video", "snippet": {"title": "Alpha camera"}, "statistics": {}},
            {"id": "beta-video", "snippet": {"title": "Beta camera"}, "statistics": {}},
        ]},
        {"items": [comment_thread(f"a{i}", "alpha-video", "alpha comment") for i in range(3)]},
        {"items": [comment_thread(f"b{i}", "beta-video", "beta comment") for i in range(3)]},
    ])
    config = multi_subject_config({
        "max_relevant_videos": 1, "comments_per_video": 100, "max_target_comments": 4,
    })
    result = approved_collector(transport).collect(config)
    comments = [record for record in result.records if record.__class__.__name__ == "YouTubeCommentRecord"]
    counts = {video_id: sum(record.video_id == video_id for record in comments)
              for video_id in ("alpha-video", "beta-video")}
    assert counts == {"alpha-video": 2, "beta-video": 2}
    calls = [call for call in transport.calls if call[0] == "commentThreads"]
    assert [call[1]["videoId"] for call in calls] == ["alpha-video", "beta-video"]
    assert [call[1]["maxResults"] for call in calls] == ["2", "2"]


@pytest.mark.parametrize("error,expected", [
    (YouTubeRequestError(SafeSourceErrorCode.INVALID_API_KEY), SafeSourceErrorCode.INVALID_API_KEY),
    (YouTubeRequestError(SafeSourceErrorCode.QUOTA_EXHAUSTED), SafeSourceErrorCode.QUOTA_EXHAUSTED),
    (YouTubeRequestError(SafeSourceErrorCode.TIMEOUT), SafeSourceErrorCode.TIMEOUT),
    (YouTubeRequestError(SafeSourceErrorCode.NETWORK_ERROR), SafeSourceErrorCode.NETWORK_ERROR),
])
def test_search_failures_return_safe_codes(error, expected):
    outcome = approved_collector(MockTransport([error])).collect(config_payload())
    assert outcome.status == SourceOutcomeStatus.FAILED
    assert outcome.error_codes == (expected,)
    assert "mock-key-not-real" not in repr(outcome)


def public_collector(transport, *, quota_budget=None, **settings_overrides):
    return new_collector(
        settings(
            youtube_public_data_enabled=True,
            youtube_api_project_id="public-project",
            **settings_overrides,
        ),
        transport,
        **({"quota_budget": quota_budget} if quota_budget is not None else {}),
    )


def test_public_api_key_policy_collects_video_metadata_without_oauth_identity():
    transport = MockTransport(metadata_responses(["public_video_1"]))
    quota = FakeQuotaBudget()
    collector = public_collector(transport, quota_budget=quota)

    outcome = collector.collect(metadata_only_config())

    assert outcome.status == SourceOutcomeStatus.SUCCESS
    assert [call[0] for call in transport.calls] == ["search", "videos"]
    assert all(call[2] for call in transport.calls)
    assert collector._settings.youtube_api_client_id is None
    assert collector._approval_evidence is None
    assert quota.reservations == [
        ("public-project", "search", 1, 100),
        ("public-project", "other", 1, 10_000),
    ]


def test_public_api_key_policy_collects_only_published_comments_for_searched_video():
    transport = MockTransport([
        *metadata_responses(["public_video_1"]),
        {"items": [comment_thread("public_comment_1", "public_video_1", "published text")]},
    ])
    quota = FakeQuotaBudget()
    collector = public_collector(transport, quota_budget=quota)
    config = config_payload()
    config["analyses"] = {
        "sentiment_enabled": True,
        "engagement_enabled": False,
        "optional_analyses": [],
    }

    outcome = collector.collect(config)

    assert outcome.status == SourceOutcomeStatus.SUCCESS
    assert [call[0] for call in transport.calls] == ["search", "videos", "commentThreads"]
    comment_call = transport.calls[-1][1]
    assert comment_call["videoId"] == "public_video_1"
    assert comment_call["moderationStatus"] == "published"
    assert any(getattr(record, "comment_id", None) == "public_comment_1" for record in outcome.records)
    assert quota.reservations == [
        ("public-project", "search", 1, 100),
        ("public-project", "other", 1, 10_000),
        ("public-project", "other", 1, 10_000),
    ]


def test_public_api_key_policy_is_disabled_by_default():
    transport = MockTransport([])
    quota = FakeQuotaBudget()
    collector = new_collector(
        settings(youtube_api_project_id="public-project"),
        transport,
        quota_budget=quota,
    )

    outcome = collector.collect(metadata_only_config())

    assert outcome.status == SourceOutcomeStatus.FAILED
    assert outcome.error_codes == (SafeSourceErrorCode.POLICY_BLOCKED,)
    assert transport.calls == []
    assert quota.reservations == []


@pytest.mark.parametrize(
    ("endpoint", "params"),
    [
        ("videos", {"part": "snippet", "myRating": "like"}),
        ("videos", {"part": "snippet,fileDetails", "id": "public_video_1"}),
        ("commentThreads", {
            "part": "snippet", "videoId": "public_video_1", "maxResults": "10",
            "textFormat": "plainText", "moderationStatus": "heldForReview",
        }),
        ("commentThreads", {
            "part": "snippet", "videoId": "unsearched_video_1", "maxResults": "10",
            "textFormat": "plainText", "moderationStatus": "published",
        }),
        ("playlistItems", {"part": "snippet", "playlistId": "playlist_1"}),
    ],
    ids=["private-rating", "owner-only-video-part", "held-comments", "unverified-video-id", "unsupported-endpoint"],
)
def test_public_api_key_policy_rejects_private_or_unsupported_operations(endpoint, params):
    transport = MockTransport([])
    quota = FakeQuotaBudget()
    collector = public_collector(transport, quota_budget=quota)

    with pytest.raises(YouTubeRequestError) as error:
        collector._request_json(endpoint, params)

    assert error.value.code == SafeSourceErrorCode.POLICY_BLOCKED
    assert transport.calls == []
    assert quota.reservations == []


@pytest.mark.parametrize(
    ("api_key", "project_id", "expected_code"),
    [
        (None, "public-project", SafeSourceErrorCode.AUTH_REQUIRED),
        ("mock-key-not-real", None, SafeSourceErrorCode.QUOTA_BUDGET_UNAVAILABLE),
    ],
    ids=["missing-api-key", "missing-quota-project"],
)
def test_public_api_key_policy_fails_closed_on_invalid_configuration(api_key, project_id, expected_code):
    active_settings = Settings(
        _env_file=None,
        auth_secret_key=generate_auth_secret(),
        youtube_api_key=api_key,
        youtube_public_data_enabled=True,
        youtube_api_project_id=project_id,
    )
    transport = MockTransport([])
    quota = FakeQuotaBudget()
    collector = new_collector(active_settings, transport, quota_budget=quota)

    outcome = collector.collect(metadata_only_config())

    assert outcome.status == SourceOutcomeStatus.FAILED
    assert outcome.error_codes == (expected_code,)
    assert transport.calls == []
    assert quota.reservations == []


def test_public_api_key_policy_stops_when_shared_quota_is_exhausted():
    class ExhaustedQuotaBudget(FakeQuotaBudget):
        def reserve(self, project_id, bucket, units, limit, *, now=None):
            super().reserve(project_id, bucket, units, limit, now=now)
            return False

    transport = MockTransport([])
    quota = ExhaustedQuotaBudget()
    outcome = public_collector(transport, quota_budget=quota).collect(metadata_only_config())

    assert outcome.status == SourceOutcomeStatus.FAILED
    assert outcome.error_codes == (SafeSourceErrorCode.QUOTA_EXHAUSTED,)
    assert quota.reservations == [("public-project", "search", 1, 100)]
    assert transport.calls == []


def test_missing_approval_is_denied_before_api_key_lookup_or_request():
    no_key = Settings(_env_file=None, auth_secret_key=generate_auth_secret())
    transport = MockTransport([])
    outcome = new_collector(no_key, transport).collect(config_payload())
    assert outcome.status == SourceOutcomeStatus.FAILED
    assert outcome.error_codes == (SafeSourceErrorCode.POLICY_BLOCKED,)
    assert transport.calls == []


def test_missing_shared_quota_budget_fails_closed_without_api_request():
    from app.collections.youtube_quota import FailClosedYouTubeQuotaBudget

    transport = MockTransport([{"items": []}])
    collector = approved_collector(transport, quota_budget=FailClosedYouTubeQuotaBudget())
    outcome = collector.collect(config_payload())
    assert outcome.status == SourceOutcomeStatus.FAILED
    assert SafeSourceErrorCode.QUOTA_BUDGET_UNAVAILABLE in outcome.error_codes
    assert transport.calls == []


def test_comment_page_is_denied_before_transport_without_external_verifier():
    transport = MockTransport([])
    collector = new_collector(
        settings(youtube_api_client_id="client", youtube_api_project_id="project"), transport
    )
    with pytest.raises(YouTubeRequestError) as error:
        collector.fetch_comment_page("video_123")
    assert error.value.code == SafeSourceErrorCode.POLICY_BLOCKED
    assert transport.calls == []


@pytest.mark.parametrize("endpoint", ["search", "videos", "commentThreads"])
def test_every_youtube_endpoint_requires_external_verifier_before_quota(endpoint):
    quota = FakeQuotaBudget()
    transport = MockTransport([])
    collector = new_collector(
        settings(youtube_api_client_id="client", youtube_api_project_id="project"),
        transport, quota_budget=quota,
    )
    with pytest.raises(YouTubeRequestError) as error:
        collector._request_json(endpoint, {}, page_video_id="video_1" if endpoint == "commentThreads" else None)
    assert error.value.code == SafeSourceErrorCode.POLICY_BLOCKED
    assert transport.calls == []
    assert quota.reservations == []


@pytest.mark.parametrize(
    ("endpoint", "granted_use"),
    [
        ("search", YouTubePolicyUse.COMMENT_COLLECTION),
        ("videos", YouTubePolicyUse.COMMENT_COLLECTION),
        ("commentThreads", YouTubePolicyUse.VIDEO_METADATA_COLLECTION),
    ],
)
def test_endpoint_requires_its_matching_permission_scope(endpoint, granted_use):
    class Verifier:
        def verify(self, _evidence):
            return True

    quota = FakeQuotaBudget()
    transport = MockTransport([])
    collector = new_collector(
        settings(youtube_api_client_id="client", youtube_api_project_id="project"), transport,
        quota_budget=quota,
        policy_gate=YouTubeDerivedMetricsPolicyGate(Verifier(), client_id="client", project_id="project"),
        approval_evidence=approval_evidence({granted_use}),
    )
    with pytest.raises(YouTubeRequestError) as error:
        collector._request_json(endpoint, {}, page_video_id="video_1" if endpoint == "commentThreads" else None)
    assert error.value.code == SafeSourceErrorCode.POLICY_BLOCKED
    assert quota.reservations == []
    assert transport.calls == []


@pytest.mark.parametrize("status", [
    YouTubeApprovalStatus.UNVERIFIED, YouTubeApprovalStatus.PENDING,
    YouTubeApprovalStatus.REJECTED, YouTubeApprovalStatus.REVOKED,
])
def test_nonapproved_evidence_denies_metadata_requests(status):
    class Verifier:
        def verify(self, _evidence):
            return True

    quota = FakeQuotaBudget()
    transport = MockTransport([])
    collector = new_collector(
        settings(youtube_api_client_id="client", youtube_api_project_id="project"), transport,
        quota_budget=quota,
        policy_gate=YouTubeDerivedMetricsPolicyGate(Verifier(), client_id="client", project_id="project"),
        approval_evidence=approval_evidence({YouTubePolicyUse.VIDEO_METADATA_COLLECTION}, status=status),
    )
    with pytest.raises(YouTubeRequestError) as error:
        collector._request_json("search", {})
    assert error.value.code == SafeSourceErrorCode.POLICY_BLOCKED
    assert quota.reservations == []
    assert transport.calls == []


def test_expired_mismatched_or_unverifiable_evidence_denies_without_sensitive_error():
    from datetime import timedelta

    class AllowVerifier:
        def verify(self, _evidence):
            return True

    class RaisingVerifier:
        def verify(self, _evidence):
            raise RuntimeError("sensitive verifier detail")

    class RejectingVerifier:
        def verify(self, _evidence):
            return False

    class AcceptingVerifier:
        def verify(self, _evidence):
            return True

    for evidence, verifier in (
        (approval_evidence({YouTubePolicyUse.VIDEO_METADATA_COLLECTION}, client="other"), AcceptingVerifier()),
        (approval_evidence({YouTubePolicyUse.VIDEO_METADATA_COLLECTION}, project="other"), AcceptingVerifier()),
        (approval_evidence({YouTubePolicyUse.VIDEO_METADATA_COLLECTION}), RejectingVerifier()),
        (approval_evidence({YouTubePolicyUse.VIDEO_METADATA_COLLECTION}), RaisingVerifier()),
    ):
        quota = FakeQuotaBudget()
        transport = MockTransport([])
        collector = new_collector(
            settings(youtube_api_client_id="client", youtube_api_project_id="project"), transport,
            quota_budget=quota,
            policy_gate=YouTubeDerivedMetricsPolicyGate(verifier, client_id="client", project_id="project"),
            approval_evidence=evidence,
        )
        with pytest.raises(YouTubeRequestError) as error:
            collector._request_json("search", {})
        assert error.value.code == SafeSourceErrorCode.POLICY_BLOCKED
        assert "sensitive" not in str(error.value)
        assert quota.reservations == []
        assert transport.calls == []

    now = datetime.now(timezone.utc)
    expired = YouTubeExternalApprovalEvidence(
        authority="youtube_api_services", case_reference="synthetic-test-evidence",
        client_id="client", project_id="project", status=YouTubeApprovalStatus.APPROVED,
        permitted_uses=frozenset({YouTubePolicyUse.VIDEO_METADATA_COLLECTION}),
        signed_evidence="synthetic-test-evidence-material-1234567890",
        valid_from=now - timedelta(days=2), expires_at=now - timedelta(days=1),
    )
    collector = new_collector(
        settings(youtube_api_client_id="client", youtube_api_project_id="project"), MockTransport([]),
        policy_gate=YouTubeDerivedMetricsPolicyGate(
            AllowVerifier(), client_id="client", project_id="project"
        ), approval_evidence=expired,
    )
    with pytest.raises(YouTubeRequestError) as error:
        collector._request_json("search", {})
    assert error.value.code == SafeSourceErrorCode.POLICY_BLOCKED


def test_approval_is_rechecked_on_each_comment_retry():
    class OneAttemptVerifier:
        def __init__(self):
            self.calls = 0

        def verify(self, _evidence):
            self.calls += 1
            return self.calls == 1

    verifier = OneAttemptVerifier()
    quota = FakeQuotaBudget()
    transport = MockTransport([YouTubeRequestError(SafeSourceErrorCode.TIMEOUT)])
    collector = new_collector(
        settings(youtube_api_client_id="client", youtube_api_project_id="project"), transport,
        quota_budget=quota,
        policy_gate=YouTubeDerivedMetricsPolicyGate(verifier, client_id="client", project_id="project"),
        approval_evidence=approval_evidence({YouTubePolicyUse.COMMENT_COLLECTION}),
    )
    with pytest.raises(YouTubeRequestError) as error:
        collector._fetch_comment_page_with_retry("video_1", None, 100, None, None)
    assert error.value.code == SafeSourceErrorCode.POLICY_BLOCKED
    assert verifier.calls == 2
    assert len(transport.calls) == 1
    assert len(quota.reservations) == 1


def test_approval_is_rechecked_on_metadata_source_retry():
    class OneAttemptVerifier:
        def __init__(self):
            self.calls = 0

        def verify(self, _evidence):
            self.calls += 1
            return self.calls == 1

    verifier = OneAttemptVerifier()
    quota = FakeQuotaBudget()
    transport = MockTransport([YouTubeRequestError(SafeSourceErrorCode.NETWORK_ERROR)])
    collector = new_collector(
        settings(
            youtube_api_client_id="client", youtube_api_project_id="project",
            collection_max_source_retries=1, collection_retry_backoff_seconds=0,
        ), transport, quota_budget=quota,
        policy_gate=YouTubeDerivedMetricsPolicyGate(verifier, client_id="client", project_id="project"),
        approval_evidence=approval_evidence({YouTubePolicyUse.VIDEO_METADATA_COLLECTION}),
    )
    processor = CollectionAnalysisProcessor(
        settings(collection_max_source_retries=1, collection_retry_backoff_seconds=0),
        youtube_collector=collector,
    )
    result = processor._collect_with_retry(
        CollectionSource.YOUTUBE, collector, metadata_only_config(), None
    )
    assert verifier.calls == 2
    assert len(transport.calls) == 1
    assert len(quota.reservations) == 1
    assert result.error_codes == (
        SafeSourceErrorCode.NETWORK_ERROR, SafeSourceErrorCode.POLICY_BLOCKED
    )


def test_unknown_youtube_endpoint_is_denied_before_quota_or_transport():
    class Verifier:
        def verify(self, _evidence):
            return True

    quota = FakeQuotaBudget()
    transport = MockTransport([])
    collector = new_collector(
        settings(youtube_api_client_id="client", youtube_api_project_id="project"), transport,
        quota_budget=quota,
        policy_gate=YouTubeDerivedMetricsPolicyGate(Verifier(), client_id="client", project_id="project"),
        approval_evidence=approval_evidence({YouTubePolicyUse.VIDEO_METADATA_COLLECTION}),
    )
    with pytest.raises(YouTubeRequestError) as error:
        collector._request_json("channels", {})
    assert error.value.code == SafeSourceErrorCode.POLICY_BLOCKED
    assert quota.reservations == []
    assert transport.calls == []


def test_full_collection_denies_metadata_requests_when_approval_is_unavailable():
    transport = MockTransport(metadata_responses(["video_123"]))
    collector = new_collector(
        settings(youtube_api_client_id="client", youtube_api_project_id="project"), transport
    )
    outcome = collector.collect(config_payload(youtube_sampling={
        "max_relevant_videos": 1, "comments_per_video": 5, "max_target_comments": 5,
    }))
    assert outcome.status == SourceOutcomeStatus.FAILED
    assert outcome.error_codes == (SafeSourceErrorCode.POLICY_BLOCKED,)
    assert transport.calls == []


def test_comment_entitlement_denial_returns_metadata_partial_with_safe_code():
    class Verifier:
        def verify(self, _evidence):
            return True

    transport = MockTransport(metadata_responses(["video_123"]))
    collector = new_collector(
        settings(youtube_api_client_id="client", youtube_api_project_id="project"), transport,
        policy_gate=YouTubeDerivedMetricsPolicyGate(Verifier(), client_id="client", project_id="project"),
        approval_evidence=approval_evidence({YouTubePolicyUse.VIDEO_METADATA_COLLECTION}),
    )
    result = collector.collect(config_payload(youtube_sampling={
        "max_relevant_videos": 1, "comments_per_video": 5, "max_target_comments": 5,
    }))
    assert result.status == SourceOutcomeStatus.PARTIAL
    assert result.error_codes == (SafeSourceErrorCode.POLICY_BLOCKED,)
    assert len(result.records) == 1
    assert [path for path, *_ in transport.calls] == ["search", "videos"]


def test_comment_page_requires_exact_verified_collection_entitlement():
    class Verifier:
        def __init__(self, result):
            self.result = result
        def verify(self, evidence):
            return self.result

    evidence = YouTubeExternalApprovalEvidence(
        authority="youtube_api_services", case_reference="external-case",
        client_id="client", project_id="project", status=YouTubeApprovalStatus.APPROVED,
        permitted_uses=frozenset({YouTubePolicyUse.COMMENT_COLLECTION}),
        signed_evidence="externally-verified-material-1234567890",
        valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
        expires_at=datetime(2027, 1, 1, tzinfo=timezone.utc),
    )
    transport = MockTransport([{"items": [], "nextPageToken": "next"}])
    collector = new_collector(
        settings(youtube_api_client_id="client", youtube_api_project_id="project"), transport,
        policy_gate=YouTubeDerivedMetricsPolicyGate(
            Verifier(True), client_id="client", project_id="project"
        ),
        approval_evidence=evidence,
    )
    result = collector.fetch_comment_page("video_123", "opaque-page-token")
    assert result == {"items": [], "nextPageToken": "next"}
    assert len(transport.calls) == 1
    assert transport.calls[0][0] == "commentThreads"
    assert transport.calls[0][1] == {
        "part": "snippet", "videoId": "video_123", "maxResults": "100",
        "textFormat": "plainText", "moderationStatus": "published",
        "pageToken": "opaque-page-token",
    }


def test_comment_page_denies_mismatched_entitlement_and_failed_verification_without_call():
    class Verifier:
        def verify(self, _evidence):
            return False

    evidence = YouTubeExternalApprovalEvidence(
        authority="youtube_api_services", case_reference="external-case",
        client_id="other-client", project_id="project", status=YouTubeApprovalStatus.APPROVED,
        permitted_uses=frozenset({YouTubePolicyUse.SENTIMENT}),
        signed_evidence="externally-verified-material-1234567890",
        valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
        expires_at=datetime(2027, 1, 1, tzinfo=timezone.utc),
    )
    transport = MockTransport([])
    collector = new_collector(
        settings(youtube_api_client_id="client", youtube_api_project_id="project"), transport,
        policy_gate=YouTubeDerivedMetricsPolicyGate(
            Verifier(), client_id="client", project_id="project"
        ), approval_evidence=evidence,
    )
    with pytest.raises(YouTubeRequestError) as error:
        collector.fetch_comment_page("video_123")
    assert error.value.code == SafeSourceErrorCode.POLICY_BLOCKED
    assert transport.calls == []


def approved_collector(transport, *, retries=0, quota_budget=None, **settings_overrides):
    from app.analysis.contracts import YouTubeApprovalStatus

    evidence = YouTubeExternalApprovalEvidence(
        authority="youtube_api_services", case_reference="external-case",
        client_id="client", project_id="project", status=YouTubeApprovalStatus.APPROVED,
        permitted_uses=frozenset({
            YouTubePolicyUse.COMMENT_COLLECTION,
            YouTubePolicyUse.VIDEO_METADATA_COLLECTION,
        }),
        signed_evidence="externally-verified-material-1234567890",
        valid_from=datetime(2025, 1, 1, tzinfo=timezone.utc),
        expires_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
    )

    class Verifier:
        def verify(self, _evidence):
            return True

    gate = YouTubeDerivedMetricsPolicyGate(Verifier(), client_id="client", project_id="project")
    return new_collector(
        settings(
            youtube_api_client_id="client", youtube_api_project_id="project",
            collection_max_source_retries=retries, collection_retry_backoff_seconds=0,
            **settings_overrides,
        ),
        transport, policy_gate=gate, approval_evidence=evidence,
        **({"quota_budget": quota_budget} if quota_budget is not None else {}),
    )


def comment_thread(comment_id, video_id, text):
    return {
        "id": f"thread-{comment_id}",
        "snippet": {
            "topLevelComment": {
                "id": comment_id,
                "snippet": {
                    "textDisplay": text,
                    "authorDisplayName": "PRIVATE AUTHOR SHOULD NOT BE KEPT",
                    "publishedAt": "2026-11-30T12:00:00Z",
                    "updatedAt": "2026-11-30T12:30:00Z",
                    "likeCount": 3,
                },
            },
        },
    }


def metadata_responses(video_ids):
    return [
        {"items": [{"id": {"videoId": video_id}, "snippet": {"title": f"Video {video_id}"}} for video_id in video_ids]},
        {"items": [{"id": video_id, "snippet": {"title": f"Video {video_id}"}, "statistics": {}} for video_id in video_ids]},
    ]


def test_collect_comments_paginates_and_obeys_per_video_and_job_caps():
    transport = MockTransport([
        *metadata_responses(["v1", "v2"]),
        {"items": [comment_thread("c1", "v1", "text 1"), comment_thread("c2", "v1", "text 2")], "nextPageToken": "p2"},
        {"items": [comment_thread("c3", "v1", "text 3"), comment_thread("c4", "v1", "text 4")], "nextPageToken": "p3"},
    ])
    config = config_payload(youtube_sampling={
        "max_relevant_videos": 2, "comments_per_video": 3, "max_target_comments": 3,
    })
    outcome = approved_collector(transport).collect(config)
    comments = [record for record in outcome.records if record.__class__.__name__ == "YouTubeCommentRecord"]
    assert [record.comment_id for record in comments] == ["c1", "c2", "c3"]
    assert [record.text for record in comments] == ["text 1", "text 2", "text 3"]
    assert "PRIVATE AUTHOR" not in repr(comments)
    calls = [call for call in transport.calls if call[0] == "commentThreads"]
    assert [call[1]["videoId"] for call in calls] == ["v1", "v1"]
    assert [call[1]["maxResults"] for call in calls] == ["3", "1"]
    assert [call[1].get("pageToken") for call in calls] == [None, "p2"]


def test_comment_parser_accepts_valid_original_text_when_display_text_is_absent():
    payload = comment_thread("c-original", "v1", "ignored")
    snippet = payload["snippet"]["topLevelComment"]["snippet"]
    snippet.pop("textDisplay")
    snippet["textOriginal"] = "valid original comment text"
    transport = MockTransport([
        *metadata_responses(["v1"]), {"items": [payload]},
    ])
    outcome = approved_collector(transport).collect(config_payload(youtube_sampling={
        "max_relevant_videos": 1, "comments_per_video": 2, "max_target_comments": 2,
    }))
    comments = [record for record in outcome.records if getattr(record, "comment_id", None)]
    assert [record.text for record in comments] == ["valid original comment text"]
    assert outcome.status == SourceOutcomeStatus.SUCCESS


def test_empty_search_and_comment_responses_are_valid_empty_results():
    search_empty = MockTransport([{"items": []}])
    outcome = approved_collector(search_empty).collect(metadata_only_config())
    assert outcome.status == SourceOutcomeStatus.SUCCESS
    assert outcome.records == ()
    assert outcome.error_codes == ()


def test_malformed_comment_diagnostics_report_safe_shape_reason(caplog):
    malformed = comment_thread("c-bad", "v1", "ignored")
    malformed["snippet"]["topLevelComment"]["snippet"].pop("textDisplay")
    malformed["snippet"]["topLevelComment"]["snippet"].pop("textOriginal", None)
    malformed["snippet"]["topLevelComment"]["snippet"]["private"] = "PRIVATE COMMENT CONTENT"
    transport = MockTransport([*metadata_responses(["v1"]), {"items": [malformed]}])
    outcome = approved_collector(transport).collect(config_payload(youtube_sampling={
        "max_relevant_videos": 1, "comments_per_video": 2, "max_target_comments": 2,
    }))
    assert outcome.status == SourceOutcomeStatus.PARTIAL
    assert SafeSourceErrorCode.INVALID_RESPONSE in outcome.error_codes
    assert "comment_text_missing:1" in caplog.text
    assert "PRIVATE COMMENT CONTENT" not in caplog.text

    comments_empty = MockTransport([*metadata_responses(["v1"]), {"items": []}])
    outcome = approved_collector(comments_empty).collect(config_payload(youtube_sampling={
        "max_relevant_videos": 1, "comments_per_video": 2, "max_target_comments": 2,
    }))
    assert outcome.status == SourceOutcomeStatus.SUCCESS
    assert len(outcome.records) == 1
    assert outcome.error_codes == ()


@pytest.mark.parametrize("code", [SafeSourceErrorCode.COMMENTS_DISABLED, SafeSourceErrorCode.CONTENT_UNAVAILABLE])
def test_comment_unavailable_on_one_video_keeps_other_video_comments(code, caplog):
    transport = MockTransport([
        *metadata_responses(["v1", "v2"]),
        YouTubeRequestError(code),
        {"items": [comment_thread("c2", "v2", "available") ]},
    ])
    outcome = approved_collector(transport).collect(config_payload(youtube_sampling={
        "max_relevant_videos": 2, "comments_per_video": 2, "max_target_comments": 4,
    }))
    comments = [record for record in outcome.records if record.__class__.__name__ == "YouTubeCommentRecord"]
    assert [record.comment_id for record in comments] == ["c2"]
    assert outcome.status == SourceOutcomeStatus.PARTIAL
    assert code in outcome.error_codes
    assert "available" not in caplog.text


def test_quota_error_stops_comment_requests_and_returns_partial_metadata():
    transport = MockTransport([
        *metadata_responses(["v1", "v2"]),
        YouTubeRequestError(SafeSourceErrorCode.QUOTA_EXHAUSTED),
    ])
    outcome = approved_collector(transport).collect(config_payload(youtube_sampling={
        "max_relevant_videos": 2, "comments_per_video": 2, "max_target_comments": 4,
    }))
    assert outcome.status == SourceOutcomeStatus.PARTIAL
    assert outcome.error_codes == (SafeSourceErrorCode.QUOTA_EXHAUSTED,)
    assert len([call for call in transport.calls if call[0] == "commentThreads"]) == 1
    assert len([record for record in outcome.records if record.__class__.__name__ == "YouTubeVideoRecord"]) == 2


def test_transient_comment_request_is_retried_with_bounded_retry_policy():
    transport = MockTransport([
        *metadata_responses(["v1"]),
        YouTubeRequestError(SafeSourceErrorCode.TIMEOUT),
        {"items": [comment_thread("c1", "v1", "retried")]},
    ])
    quota = FakeQuotaBudget()
    outcome = approved_collector(transport, retries=1, quota_budget=quota).collect(config_payload(youtube_sampling={
        "max_relevant_videos": 1, "comments_per_video": 2, "max_target_comments": 2,
    }))
    assert any(getattr(record, "comment_id", None) == "c1" for record in outcome.records)
    assert len([call for call in transport.calls if call[0] == "commentThreads"]) == 2
    assert sum(bucket == "other" for _, bucket, _, _ in quota.reservations) == 3  # details + both attempts


def test_page_budget_is_shared_across_worker_source_retries():
    transport = MockTransport([
        *metadata_responses(["v1"]),
        YouTubeRequestError(SafeSourceErrorCode.TIMEOUT),
        *metadata_responses(["v1"]),
    ])
    collector = approved_collector(
        transport, retries=0, youtube_comment_max_pages_per_video=5,
        youtube_comment_max_pages_per_job=1,
    )
    processor = CollectionAnalysisProcessor(settings(
        collection_max_source_retries=1, collection_retry_backoff_seconds=0,
    ), youtube_collector=collector)
    page_budget = YouTubeCommentPageBudget(per_video_limit=5, per_job_limit=1)
    result = processor._collect_with_retry(
        CollectionSource.YOUTUBE, collector, config_payload(), None, page_budget
    )
    assert result.status == SourceOutcomeStatus.PARTIAL
    assert SafeSourceErrorCode.PAGINATION_LIMIT_REACHED in result.error_codes
    assert page_budget.job_requests == 1
    assert len([call for call in transport.calls if call[0] == "commentThreads"]) == 1


def test_per_video_comment_page_budget_stops_even_when_comment_limit_remains():
    transport = MockTransport([
        *metadata_responses(["v1"]),
        {"items": [comment_thread("c1", "v1", "one")], "nextPageToken": "p2"},
        {"items": [comment_thread("c2", "v1", "two")], "nextPageToken": "p3"},
    ])
    result = approved_collector(
        transport, youtube_comment_max_pages_per_video=2,
        youtube_comment_max_pages_per_job=10,
    ).collect(config_payload(youtube_sampling={
        "max_relevant_videos": 1, "comments_per_video": 10, "max_target_comments": 10,
    }))
    assert result.status == SourceOutcomeStatus.PARTIAL
    assert SafeSourceErrorCode.PAGINATION_LIMIT_REACHED in result.error_codes
    assert len([call for call in transport.calls if call[0] == "commentThreads"]) == 2
    assert len([record for record in result.records if getattr(record, "comment_id", None)]) == 2


def test_per_job_comment_page_budget_stops_pagination_across_videos():
    transport = MockTransport([
        *metadata_responses(["v1", "v2"]),
        {"items": [comment_thread("c1", "v1", "one")], "nextPageToken": "p2"},
    ])
    result = approved_collector(
        transport, youtube_comment_max_pages_per_video=10,
        youtube_comment_max_pages_per_job=1,
    ).collect(config_payload(youtube_sampling={
        "max_relevant_videos": 2, "comments_per_video": 10, "max_target_comments": 10,
    }))
    assert result.status == SourceOutcomeStatus.PARTIAL
    assert result.error_codes == (SafeSourceErrorCode.PAGINATION_LIMIT_REACHED,)
    assert len([call for call in transport.calls if call[0] == "commentThreads"]) == 1
    assert len([record for record in result.records if getattr(record, "comment_id", None)]) == 1


def test_malformed_pages_with_continuing_tokens_are_bounded_and_partial():
    transport = MockTransport([
        *metadata_responses(["v1"]),
        {"items": [{"invalid": True}], "nextPageToken": "p2"},
        {"items": [{"invalid": True}], "nextPageToken": "p3"},
        {"items": [{"invalid": True}], "nextPageToken": "p4"},
    ])
    result = approved_collector(
        transport, youtube_comment_max_pages_per_video=2,
        youtube_comment_max_pages_per_job=5,
    ).collect(config_payload(youtube_sampling={
        "max_relevant_videos": 1, "comments_per_video": 20, "max_target_comments": 20,
    }))
    assert result.status == SourceOutcomeStatus.PARTIAL
    assert SafeSourceErrorCode.PAGINATION_LIMIT_REACHED in result.error_codes
    assert SafeSourceErrorCode.INVALID_RESPONSE in result.error_codes
    assert len([call for call in transport.calls if call[0] == "commentThreads"]) == 2
    assert len(result.records) == 1  # metadata only; malformed comment rows were discarded


def test_lease_loss_during_comment_page_stops_pagination():
    lease_lost = Event()

    class LoseLeaseTransport(MockTransport):
        def get_json(self, path, params, api_key, timeout, max_bytes):
            result = super().get_json(path, params, api_key, timeout, max_bytes)
            if path == "commentThreads":
                lease_lost.set()
            return result

    transport = LoseLeaseTransport([
        *metadata_responses(["v1"]),
        {"items": [comment_thread("c1", "v1", "temporary")], "nextPageToken": "p2"},
    ])
    with pytest.raises(CollectionCancelled):
        approved_collector(transport).collect_cancellable(config_payload(youtube_sampling={
            "max_relevant_videos": 1, "comments_per_video": 3, "max_target_comments": 3,
        }), cancel_event=lease_lost)
    assert len([call for call in transport.calls if call[0] == "commentThreads"]) == 1


def test_disabled_comments_and_unavailable_video_errors_are_safely_mapped():
    assert _map_http_error(403, b'{"error":{"errors":[{"reason":"commentsDisabled"}]}}') == SafeSourceErrorCode.COMMENTS_DISABLED
    assert _map_http_error(404, b'{"error":{"errors":[{"reason":"videoNotFound"}]}}') == SafeSourceErrorCode.CONTENT_UNAVAILABLE


def test_invalid_api_key_http_response_maps_without_reflecting_body():
    code = _map_http_error(400, b'{"error":{"errors":[{"reason":"keyInvalid","message":"secret"}]}}')
    assert code == SafeSourceErrorCode.INVALID_API_KEY


def test_quota_error_from_http_response_maps_to_safe_code():
    code = _map_http_error(403, b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}')
    assert code == SafeSourceErrorCode.QUOTA_EXHAUSTED


def test_urllib_transport_uses_fixed_https_origin_and_bounded_response(monkeypatch):
    import app.collections.youtube as youtube_module

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, size):
            assert size == 5  # configured cap plus one byte to detect overflow
            return b"12345"

    observed = {}

    def fake_urlopen(request, timeout):
        observed["url"] = request.full_url
        observed["timeout"] = timeout
        return Response()

    monkeypatch.setattr(youtube_module, "urlopen", fake_urlopen)
    with pytest.raises(YouTubeRequestError) as error:
        UrllibYouTubeTransport().get_json("search", {}, settings().youtube_api_key, 3, 4)
    assert error.value.code == SafeSourceErrorCode.RESPONSE_TOO_LARGE
    assert observed["url"].startswith("https://www.googleapis.com/youtube/v3/search?")
    assert "mock-key-not-real" in observed["url"]
    assert observed["timeout"] == 3


def test_urllib_transport_timeout_is_safe_and_does_not_include_url(monkeypatch):
    import app.collections.youtube as youtube_module

    def timeout(*_args, **_kwargs):
        raise TimeoutError("request included secret")

    monkeypatch.setattr(youtube_module, "urlopen", timeout)
    with pytest.raises(YouTubeRequestError) as error:
        UrllibYouTubeTransport().get_json("search", {}, settings().youtube_api_key, 1, 100)
    assert error.value.code == SafeSourceErrorCode.TIMEOUT
    assert "secret" not in str(error.value)


def test_details_failure_returns_partial_metadata_without_statistics():
    transport = MockTransport([
        {"items": [{"id": {"videoId": "v1"}, "snippet": {"title": "Video 1", "description": "d"}}]},
        YouTubeRequestError(SafeSourceErrorCode.NETWORK_ERROR),
    ])
    outcome = approved_collector(transport).collect(metadata_only_config())
    assert outcome.status == SourceOutcomeStatus.PARTIAL
    assert outcome.records[0].title == "Video 1"
    assert outcome.records[0].view_count is None
    assert outcome.error_codes == (SafeSourceErrorCode.NETWORK_ERROR,)


def test_policy_exceeding_video_limit_is_rejected_before_request():
    transport = MockTransport([])
    outcome = new_collector(settings(youtube_api_project_id="project"), transport).collect(
        config_payload(youtube_sampling={"max_relevant_videos": 6, "comments_per_video": 100, "max_target_comments": 500})
    )
    assert outcome.status == SourceOutcomeStatus.FAILED
    assert outcome.error_codes == (SafeSourceErrorCode.POLICY_BLOCKED,)
    assert transport.calls == []

