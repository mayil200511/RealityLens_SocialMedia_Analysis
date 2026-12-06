"""Strict analysis contract tests; no analyzers or external services run."""

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisKind,
    AnalysisLimitation,
    AnalysisResultMetadata,
    AnalysisRunStatus,
    AnalysisScope,
    AnalysisTimeWindow,
    AspectSentimentValue,
    ContentBasis,
    NewsRssArticleSample,
    NewsRssAspectSentimentResult,
    NewsRssEngagementAnalyzerInput,
    NewsRssEngagementUnavailableResult,
    NewsRssSentimentAnalyzerInput,
    NewsRssSentimentResult,
    NewsRssTopicResult,
    NewsRssTrendResult,
    SentimentDistribution,
    TopicValue,
    TrendPoint,
    YouTubeCommentSample,
    YouTubeDerivedMetricsPolicyGate,
    YouTubeApprovalStatus,
    YouTubeEngagementAnalyzerInput,
    YouTubeEngagementAnalyzerOutput,
    YouTubeEngagementObservation,
    YouTubeExternalApprovalEvidence,
    YouTubePolicyBlockedResult,
    YouTubePolicyUse,
    YouTubeSentimentAnalyzerInput,
    YouTubeVideoStatisticsSample,
)
from app.collections.contracts import YouTubeDerivedMetricsApproval
from app.schemas.analysis_results import AnalysisJobResult
from app.schemas.analyses import ConfirmedAnalysisConfiguration


NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def scope() -> AnalysisScope:
    return AnalysisScope(
        subject_index=0,
        subject_name="Samsung",
        time_window=AnalysisTimeWindow(start=NOW - timedelta(days=7), end=NOW),
        matched_aspects=["camera"],
    )


def metadata(*, source_basis=ContentBasis.NEWS_RSS_SUMMARY, status=AnalysisRunStatus.SUCCESS, sample_count=4, records_seen=4):
    coverage = {
        AnalysisRunStatus.SUCCESS: AnalysisCoverage.COMPLETE,
        AnalysisRunStatus.PARTIAL: AnalysisCoverage.PARTIAL,
        AnalysisRunStatus.UNAVAILABLE: AnalysisCoverage.UNAVAILABLE,
        AnalysisRunStatus.FAILED: AnalysisCoverage.UNAVAILABLE,
        AnalysisRunStatus.BLOCKED: AnalysisCoverage.UNAVAILABLE,
    }[status]
    executable = status in (AnalysisRunStatus.SUCCESS, AnalysisRunStatus.PARTIAL)
    return AnalysisResultMetadata(
        subject_index=0,
        subject_name="Samsung",
        time_window=scope().time_window,
        status=status,
        content_basis=source_basis,
        method="test-method" if executable else None,
        version="1.0" if executable else None,
        sample_count=sample_count,
        records_seen=records_seen,
        coverage=coverage,
        limitations=[AnalysisLimitation.SAMPLED_DATA_NOT_POPULATION],
    )


def distribution():
    return SentimentDistribution(
        positive_count=2,
        neutral_count=1,
        negative_count=1,
        positive_share=0.5,
        neutral_share=0.25,
        negative_share=0.25,
    )


def test_time_window_normalizes_offsets_to_utc_and_rejects_invalid_window():
    window = AnalysisTimeWindow(
        start="2026-11-30T18:30:00+05:30",
        end="2026-12-01T12:00:00Z",
    )
    assert window.start == datetime(2026, 11, 30, 13, tzinfo=timezone.utc)
    with pytest.raises(ValidationError):
        AnalysisTimeWindow(start=NOW, end=NOW)
    with pytest.raises(ValidationError):
        AnalysisTimeWindow(start=datetime(2026, 12, 1), end=NOW)


def test_typed_youtube_and_news_analyzer_inputs_are_source_specific():
    youtube = YouTubeSentimentAnalyzerInput(
        scope=scope(),
        samples=[YouTubeCommentSample(
            comment_id="c1", video_id="v1", text="Samsung camera works well",
            published_at=NOW, subject_index=0, matched_aspects=["camera"],
        )],
    )
    assert youtube.source.value == "youtube"
    news = NewsRssSentimentAnalyzerInput(
        content_basis=ContentBasis.NEWS_RSS_SUMMARY,
        scope=scope(),
        samples=[NewsRssArticleSample(article_id="rss:1", title="Samsung camera", summary="A brief report", subject_index=0)],
    )
    assert news.source.value == "news_rss"
    with pytest.raises(ValidationError, match="subject index"):
        NewsRssSentimentAnalyzerInput(
            content_basis=ContentBasis.NEWS_RSS_SUMMARY,
            scope=scope(),
            samples=[NewsRssArticleSample(article_id="rss:other", summary="Other subject", subject_index=1)],
        )
    with pytest.raises(ValidationError, match="rights reference"):
        NewsRssArticleSample(article_id="rss:2", licensed_full_text="article body", subject_index=0)
    with pytest.raises(ValidationError, match="rights-cleared"):
        NewsRssSentimentAnalyzerInput(
            content_basis=ContentBasis.NEWS_RSS_LICENSED_ARTICLE,
            scope=scope(),
            samples=[NewsRssArticleSample(article_id="rss:3", summary="summary only", subject_index=0)],
        )
    with pytest.raises(ValidationError, match="timezone"):
        YouTubeSentimentAnalyzerInput(
            scope=scope(),
            samples=[YouTubeCommentSample(
                comment_id="naive", video_id="v", text="text",
                published_at=datetime(2026, 12, 1, 12), subject_index=0,
            )],
        )
    with pytest.raises(ValidationError, match="within the requested time window"):
        NewsRssSentimentAnalyzerInput(
            content_basis=ContentBasis.NEWS_RSS_SUMMARY,
            scope=scope(),
            samples=[NewsRssArticleSample(
                article_id="late", summary="Summary", published_at=NOW + timedelta(seconds=1), subject_index=0,
            )],
        )


def test_youtube_comment_scope_and_video_statistics_inputs_are_bounded():
    with pytest.raises(ValidationError, match="subject index"):
        YouTubeSentimentAnalyzerInput(
            scope=scope(),
            samples=[YouTubeCommentSample(comment_id="c", video_id="v", text="text", subject_index=1)],
        )
    engagement = YouTubeEngagementAnalyzerInput(
        scope=scope(),
        videos=[YouTubeVideoStatisticsSample(video_id="v1", view_count=10, like_count=None, comment_count=0, retrieved_at=NOW)],
    )
    assert engagement.videos[0].like_count is None
    missing = YouTubeVideoStatisticsSample(video_id="empty", retrieved_at=NOW)
    assert missing.view_count is None and missing.like_count is None and missing.comment_count is None
    with pytest.raises(ValidationError):
        YouTubeEngagementAnalyzerInput(scope=scope(), videos=[])
    with pytest.raises(ValidationError):
        YouTubeVideoStatisticsSample(video_id="v1", view_count=-1, retrieved_at=NOW)
    with pytest.raises(ValidationError):
        YouTubeEngagementAnalyzerInput(scope=scope(), videos=[YouTubeVideoStatisticsSample(video_id=f"v{i}", retrieved_at=NOW) for i in range(6)])


def test_news_rss_engagement_is_explicitly_unavailable_not_zero():
    request = NewsRssEngagementAnalyzerInput(scope=scope())
    assert request.status == AnalysisRunStatus.UNAVAILABLE
    assert request.limitation == AnalysisLimitation.METRICS_NOT_PROVIDED_BY_SOURCE
    unavailable = NewsRssEngagementUnavailableResult(
        metadata=AnalysisResultMetadata(
            subject_index=0, subject_name="Samsung", status=AnalysisRunStatus.UNAVAILABLE,
            content_basis=ContentBasis.NONE, sample_count=0, records_seen=4,
            coverage=AnalysisCoverage.UNAVAILABLE,
            limitations=[AnalysisLimitation.METRICS_NOT_PROVIDED_BY_SOURCE],
        )
    )
    saved = AnalysisJobResult(analysis_results=[unavailable])
    assert saved.analysis_results[0].unavailable_reason == "rss_feeds_do_not_provide_audience_engagement_metrics"
    with pytest.raises(ValidationError):
        NewsRssEngagementAnalyzerInput(scope=scope(), status="success")


def test_sentiment_distribution_counts_and_shares_are_consistent():
    assert distribution().positive_share == 0.5
    with pytest.raises(ValidationError, match="match their sample counts"):
        SentimentDistribution(
            positive_count=2, neutral_count=1, negative_count=1,
            positive_share=0.4, neutral_share=0.3, negative_share=0.3,
        )
    rounded = SentimentDistribution(
        positive_count=1, neutral_count=1, negative_count=1,
        positive_share=0.33, neutral_share=0.33, negative_share=0.34,
    )
    assert rounded.positive_count + rounded.neutral_count + rounded.negative_count == 3
    with pytest.raises(ValidationError, match="at least one scored sample"):
        SentimentDistribution(
            positive_count=0, neutral_count=0, negative_count=0,
            positive_share=0, neutral_share=0, negative_share=0,
        )


def test_news_sentiment_result_has_dashboard_metadata_and_is_persistable():
    result = NewsRssSentimentResult(metadata=metadata(), distribution=distribution())
    saved = AnalysisJobResult(analysis_results=[result])
    dumped = saved.model_dump(mode="json")
    assert dumped["analysis_results"][0]["source"] == "news_rss"
    assert dumped["analysis_results"][0]["metadata"]["content_basis"] == "news_rss_summary"
    assert dumped["analysis_results"][0]["metadata"]["sample_count"] == 4
    assert dumped["analysis_results"][0]["distribution"]["negative_share"] == 0.25
    with pytest.raises(ValidationError):
        NewsRssSentimentResult(metadata=metadata(sample_count=3), distribution=distribution())


def test_topic_aspect_and_future_trend_result_shapes_validate():
    topic = NewsRssTopicResult(metadata=metadata(), topics=[TopicValue(topic_id="topic_0123456789abcdef", sample_count=2, sample_share=0.5)])
    aspect = NewsRssAspectSentimentResult(metadata=metadata(), aspects=[AspectSentimentValue(aspect_id="aspect_0123456789abcdef", distribution=distribution())])
    trend_meta = metadata(status=AnalysisRunStatus.UNAVAILABLE, sample_count=0, records_seen=0)
    future_trend = NewsRssTrendResult(metadata=trend_meta, metric="sentiment_share", points=[])
    saved = AnalysisJobResult(analysis_results=[topic, aspect, future_trend])
    assert [item.result_type for item in saved.analysis_results] == [
        "news_rss_topic", "news_rss_aspect_sentiment", "news_rss_trend"
    ]
    with pytest.raises(ValidationError):
        TrendPoint(bucket_start=NOW, bucket_end=NOW, sample_count=1, normalized_value=0.5)
    with pytest.raises(ValidationError, match="Topic shares"):
        NewsRssTopicResult(
            metadata=metadata(),
            topics=[TopicValue(topic_id="topic_0123456789abcdef", sample_count=2, sample_share=0.25)],
        )
    with pytest.raises(ValidationError):
        TopicValue(topic_id="This is an article excerpt from the publisher", sample_count=1, sample_share=0.25)
    with pytest.raises(ValidationError):
        AspectSentimentValue(aspect_id="The camera failed after only two days of use", distribution=distribution())


def test_unavailable_analysis_results_cannot_claim_successful_metrics():
    unavailable_meta = metadata(status=AnalysisRunStatus.UNAVAILABLE, sample_count=0, records_seen=0)
    with pytest.raises(ValidationError, match="cannot include a distribution"):
        NewsRssSentimentResult(metadata=unavailable_meta, distribution=distribution())
    with pytest.raises(ValidationError, match="cannot include topics"):
        NewsRssTopicResult(
            metadata=unavailable_meta,
            topics=[TopicValue(topic_id="topic_0000000000000000", sample_count=0, sample_share=0)],
        )


def test_source_analysis_content_basis_and_output_counts_are_bound_together():
    with pytest.raises(ValidationError, match="summary or rights-cleared"):
        NewsRssSentimentResult(
            metadata=metadata(source_basis=ContentBasis.YOUTUBE_COMMENT),
            distribution=distribution(),
        )
    with pytest.raises(ValidationError, match="analysis and content basis"):
        YouTubePolicyBlockedResult(
            analysis=AnalysisKind.SENTIMENT,
            metadata=metadata(
                source_basis=ContentBasis.YOUTUBE_VIDEO_STATISTICS,
                status=AnalysisRunStatus.BLOCKED,
                sample_count=0,
                records_seen=0,
            ),
        )
    observation = YouTubeEngagementObservation(
        video_id="video-1", view_count=10, like_count=None, comment_count=2, retrieved_at=NOW,
    )
    with pytest.raises(ValidationError, match="video-statistics content basis"):
        YouTubeEngagementAnalyzerOutput(
            metadata=metadata(source_basis=ContentBasis.YOUTUBE_COMMENT),
            observations=[observation],
        )
    with pytest.raises(ValidationError, match="match the reported sample count"):
        YouTubeEngagementAnalyzerOutput(
            metadata=metadata(source_basis=ContentBasis.YOUTUBE_VIDEO_STATISTICS),
            observations=[observation],
        )
    with pytest.raises(ValidationError, match="unique video IDs"):
        YouTubeEngagementAnalyzerOutput(
            metadata=metadata(source_basis=ContentBasis.YOUTUBE_VIDEO_STATISTICS),
            observations=[observation] * 4,
        )
    output = YouTubeEngagementAnalyzerOutput(
        metadata=metadata(source_basis=ContentBasis.YOUTUBE_VIDEO_STATISTICS),
        observations=[
            YouTubeEngagementObservation(
                video_id=f"video-{index}", view_count=10, retrieved_at=NOW,
            ) for index in range(4)
        ],
    )
    assert output.analysis == AnalysisKind.ENGAGEMENT


@pytest.mark.parametrize(
    "status,coverage,method,version,sample_count",
    [
        (AnalysisRunStatus.SUCCESS, AnalysisCoverage.PARTIAL, "m", "1", 1),
        (AnalysisRunStatus.PARTIAL, AnalysisCoverage.COMPLETE, "m", "1", 1),
        (AnalysisRunStatus.UNAVAILABLE, AnalysisCoverage.COMPLETE, None, None, 0),
        (AnalysisRunStatus.FAILED, AnalysisCoverage.UNAVAILABLE, "m", "1", 0),
    ],
)
def test_inconsistent_status_coverage_and_execution_metadata_is_rejected(status, coverage, method, version, sample_count):
    with pytest.raises(ValidationError):
        AnalysisResultMetadata(
            subject_index=0, subject_name="Samsung", status=status,
            content_basis=ContentBasis.NEWS_RSS_SUMMARY, method=method, version=version,
            sample_count=sample_count, records_seen=max(sample_count, 1), coverage=coverage,
        )


def test_youtube_policy_gate_rejects_expired_mismatched_and_exceptional_verification():
    class RejectingVerifier:
        def verify(self, _evidence):
            return False

    class RaisingVerifier:
        def verify(self, _evidence):
            raise RuntimeError("private verifier failure")

    class TruthyNonBooleanVerifier:
        def verify(self, _evidence):
            return "approved"  # type: ignore[return-value]

    def evidence(*, uses=frozenset({YouTubePolicyUse.SENTIMENT}), expires_at=None, valid_from=None, client_id="realitylens", project_id="realitylens-project", status=YouTubeApprovalStatus.APPROVED):
        valid_now = datetime.now(timezone.utc)
        return YouTubeExternalApprovalEvidence(
            authority="youtube_api_services", case_reference="external-case",
            client_id=client_id, project_id=project_id, status=status,
            permitted_uses=uses,
            signed_evidence="opaque-evidence-value-at-least-32-characters",
            valid_from=valid_from or valid_now - timedelta(days=1),
            expires_at=expires_at or valid_now + timedelta(days=1),
        )

    gate = YouTubeDerivedMetricsPolicyGate(RejectingVerifier(), client_id="realitylens", project_id="realitylens-project")
    with pytest.raises(PermissionError):
        gate.require_authorized(
            YouTubePolicyUse.SENTIMENT,
            evidence(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)),
        )
    with pytest.raises(PermissionError):
        gate.require_authorized(YouTubePolicyUse.TOPIC, evidence())
    with pytest.raises(PermissionError, match="youtube_derived_metrics_policy_blocked"):
        YouTubeDerivedMetricsPolicyGate(RaisingVerifier(), client_id="realitylens", project_id="realitylens-project").require_authorized(
            YouTubePolicyUse.SENTIMENT, evidence()
        )
    with pytest.raises(PermissionError, match="youtube_derived_metrics_policy_blocked"):
        YouTubeDerivedMetricsPolicyGate(TruthyNonBooleanVerifier(), client_id="realitylens", project_id="realitylens-project").require_authorized(
            YouTubePolicyUse.SENTIMENT, evidence()
        )


def test_legacy_v1_job_result_round_trips_with_new_optional_result_field():
    legacy_payload = {
        "schema_version": 1,
        "simulated": False,
        "selected_sources": ["youtube", "news_rss"],
        "selected_optional_techniques": [],
        "source_outcomes": {
            "youtube": {"status": "partial", "records_seen": 2, "records_used": 1, "error_codes": []},
            "news_rss": {"status": "success", "records_seen": 3, "records_used": 3, "error_codes": []},
        },
        "analysis_summaries": [],
        "coverage_status": "partial",
        "comparison_ready": False,
        "coverage_note": "Source coverage is incomplete; do not treat this as a complete comparison.",
    }
    validated = AnalysisJobResult.model_validate(legacy_payload)
    round_tripped = AnalysisJobResult.model_validate(validated.model_dump(mode="json"))
    assert round_tripped.schema_version == 1
    assert round_tripped.analysis_results == []
    assert round_tripped.source_outcomes["youtube"].records_used == 1


def test_youtube_derived_metrics_gate_requires_external_verification():
    valid_now = datetime.now(timezone.utc)
    evidence = YouTubeExternalApprovalEvidence(
        authority="youtube_api_services", case_reference="external-case-123",
        client_id="realitylens", project_id="realitylens-project",
        status=YouTubeApprovalStatus.APPROVED,
        permitted_uses=frozenset({YouTubePolicyUse.SENTIMENT}),
        signed_evidence="opaque-evidence-signature-value-123456",
        valid_from=valid_now - timedelta(days=1),
        expires_at=valid_now + timedelta(days=30),
    )
    with pytest.raises(PermissionError, match="youtube_derived_metrics_policy_blocked"):
        YouTubeDerivedMetricsPolicyGate().require_authorized(YouTubePolicyUse.SENTIMENT, evidence)
    with pytest.raises(PermissionError, match="youtube_derived_metrics_policy_blocked"):
        YouTubeDerivedMetricsApproval(confirmed=True, approval_reference="internal approval").require_approved()

    class RejectingVerifier:
        def verify(self, _evidence):
            return False

    with pytest.raises(PermissionError, match="youtube_derived_metrics_policy_blocked"):
        YouTubeDerivedMetricsPolicyGate(RejectingVerifier(), client_id="realitylens", project_id="realitylens-project").require_authorized(YouTubePolicyUse.SENTIMENT, evidence)


@pytest.mark.parametrize("status", [
    YouTubeApprovalStatus.UNVERIFIED, YouTubeApprovalStatus.PENDING,
    YouTubeApprovalStatus.REJECTED, YouTubeApprovalStatus.REVOKED,
])
def test_youtube_gate_denies_every_non_approved_status(status):
    class AcceptVerifier:
        def verify(self, _evidence):
            return True

    evidence = YouTubeExternalApprovalEvidence(
        authority="youtube_api_services", case_reference="case",
        client_id="realitylens", project_id="project", status=status,
        permitted_uses=frozenset(), signed_evidence="x" * 40,
        valid_from=NOW - timedelta(days=1), expires_at=NOW + timedelta(days=1),
    )
    with pytest.raises(PermissionError):
        YouTubeDerivedMetricsPolicyGate(AcceptVerifier(), client_id="realitylens", project_id="realitylens-project").require_authorized(
            YouTubePolicyUse.SENTIMENT, evidence
        )


def test_youtube_gate_distinguishes_collection_analysis_and_aggregation_entitlements():
    class AcceptVerifier:
        def verify(self, _evidence):
            return True

    valid_now = datetime.now(timezone.utc)
    evidence = YouTubeExternalApprovalEvidence(
        authority="youtube_api_services", case_reference="case",
        client_id="realitylens", project_id="project", status=YouTubeApprovalStatus.APPROVED,
        permitted_uses=frozenset({YouTubePolicyUse.COMMENT_COLLECTION, YouTubePolicyUse.SENTIMENT}),
        signed_evidence="x" * 40, valid_from=valid_now - timedelta(days=1),
        expires_at=valid_now + timedelta(days=1),
    )
    gate = YouTubeDerivedMetricsPolicyGate(AcceptVerifier(), client_id="realitylens", project_id="project")
    gate.require_comment_collection(evidence)
    gate.require_analysis(YouTubePolicyUse.SENTIMENT, evidence)
    with pytest.raises(PermissionError):
        gate.require_analysis(YouTubePolicyUse.TOPIC, evidence)
    with pytest.raises(PermissionError):
        gate.require_analysis(YouTubePolicyUse.SENTIMENT, evidence, cross_channel=True)


def test_youtube_gate_denies_client_and_project_mismatch_before_verifier():
    class MustNotRunVerifier:
        def verify(self, _evidence):
            raise AssertionError("Mismatched approval must be rejected before verification.")

    evidence = YouTubeExternalApprovalEvidence(
        authority="youtube_api_services", case_reference="case",
        client_id="other-client", project_id="other-project", status=YouTubeApprovalStatus.APPROVED,
        permitted_uses=frozenset({YouTubePolicyUse.SENTIMENT}),
        signed_evidence="x" * 40, valid_from=NOW - timedelta(days=1),
        expires_at=NOW + timedelta(days=1),
    )
    with pytest.raises(PermissionError):
        YouTubeDerivedMetricsPolicyGate(
            MustNotRunVerifier(), client_id="realitylens", project_id="project"
        ).require_authorized(YouTubePolicyUse.SENTIMENT, evidence)


def test_denied_youtube_analysis_does_not_invoke_analyzer():
    invoked = False

    def analyzer():
        nonlocal invoked
        invoked = True
        return {"derived": "should never exist"}

    with pytest.raises(PermissionError):
        YouTubeDerivedMetricsPolicyGate().run_authorized_analysis(
            YouTubePolicyUse.SENTIMENT, None, analyzer
        )
    assert invoked is False


def test_no_youtube_derived_values_can_be_persisted_by_result_schema():
    blocked = YouTubePolicyBlockedResult(
        analysis=AnalysisKind.SENTIMENT,
        metadata=AnalysisResultMetadata(
            subject_index=0, subject_name="Samsung", status=AnalysisRunStatus.BLOCKED,
            content_basis=ContentBasis.YOUTUBE_COMMENT, sample_count=0, records_seen=0,
            coverage=AnalysisCoverage.UNAVAILABLE,
            limitations=[AnalysisLimitation.YOUTUBE_POLICY_NOT_VERIFIED],
        ),
    )
    saved = AnalysisJobResult(analysis_results=[blocked])
    assert saved.analysis_results[0].metadata.status == AnalysisRunStatus.BLOCKED
    unsafe = blocked.model_dump(mode="python") | {"distribution": distribution().model_dump()}
    with pytest.raises(ValidationError):
        AnalysisJobResult.model_validate({"analysis_results": [unsafe]})
    with pytest.raises(ValidationError):
        AnalysisJobResult.model_validate({"analysis_results": [{"result_type": "youtube_sentiment", "source": "youtube", "analysis": "sentiment_analysis", "raw_comments": ["text"]}]})


def test_user_confirmed_configuration_cannot_grant_youtube_policy_permission():
    config = {
        "interpretation": {
            "original_query": "Samsung phone reviews", "intent": "product_reviews",
            "subjects": [{"name": "Samsung", "subject_type": "company_or_brand"}],
            "interpretation_version": "6.1",
        },
        "youtube_derived_metrics_approved": True,
    }
    with pytest.raises(ValidationError):
        ConfirmedAnalysisConfiguration.model_validate(config)
