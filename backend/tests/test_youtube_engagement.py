from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.analysis.contracts import (
    AnalysisRunStatus,
    AnalysisScope,
    YouTubeApprovalStatus,
    YouTubeDerivedMetricsPolicyGate,
    YouTubeEngagementAnalyzerInput,
    YouTubeExternalApprovalEvidence,
    YouTubePolicyUse,
    YouTubeVideoStatisticsSample,
)
from app.analysis.youtube_engagement import YouTubeVideoEngagementAnalyzer
from app.collections.contracts import (
    CollectionSource,
    SourceOutcome,
    SourceOutcomeStatus,
    YouTubeVideoRecord,
)
from app.core.config import Settings, generate_auth_secret
from app.schemas.analysis_results import AnalysisJobResult
from app.worker.processor import CollectionAnalysisProcessor
from app.worker.service import AnalysisWorker

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def scope(index=0, name="Samsung"):
    return AnalysisScope(subject_index=index, subject_name=name)


def test_video_and_subject_engagement_formulas_are_transparent():
    request = YouTubeEngagementAnalyzerInput(
        scope=scope(),
        videos=[
            YouTubeVideoStatisticsSample(
                video_id="private-video-1", view_count=1000, like_count=100,
                comment_count=20, retrieved_at=NOW,
            ),
            YouTubeVideoStatisticsSample(
                video_id="private-video-2", view_count=500, like_count=30,
                comment_count=None, retrieved_at=NOW,
            ),
        ],
    )
    result = YouTubeVideoEngagementAnalyzer().analyze(request)
    assert result.metadata.status == AnalysisRunStatus.PARTIAL
    assert result.videos[0].likes_per_100_views == 10
    assert result.videos[0].comments_per_100_views == 2
    assert result.videos[0].interactions_per_100_views == 12
    assert result.videos[1].likes_per_100_views == 6
    assert result.videos[1].comments_per_100_views is None
    assert result.videos[1].interactions_per_100_views is None
    assert result.mean_views == 750
    assert result.mean_likes == 65
    assert result.mean_likes_per_100_views == 8
    assert result.mean_comments_per_100_views == 2
    assert result.mean_interactions_per_100_views is None
    assert result.videos_with_like_rate == 2
    assert result.videos_with_comment_rate == 1
    assert result.videos_with_interaction_rate == 1
    serialized = result.model_dump_json()
    assert result.videos[0].video_id == "private-video-1"
    assert result.videos[1].video_id == "private-video-2"
    assert result.overall_metrics.engagement_rate_percent.value is None
    assert result.videos[0].retrieved_at == NOW
    assert result.source_status.value == "success"
    assert result.videos[0].metrics.total_video_comments.value == 20
    assert result.videos[0].metrics.engagement_rate_percent.value == 12
    assert result.videos[1].metrics.total_video_comments.availability.value == "unavailable"
    assert result.videos[1].metrics.engagement_rate_percent.value is None


def test_overall_engagement_rate_uses_summed_metrics_not_video_rate_average():
    result = YouTubeVideoEngagementAnalyzer().analyze(YouTubeEngagementAnalyzerInput(
        scope=scope(),
        videos=[
            YouTubeVideoStatisticsSample(
                video_id="small", view_count=100, like_count=10, comment_count=5, retrieved_at=NOW,
                collected_comment_count=2,
            ),
            YouTubeVideoStatisticsSample(
                video_id="large", view_count=900, like_count=90, comment_count=15, retrieved_at=NOW,
                collected_comment_count=7,
            ),
        ],
    ))
    assert [video.interactions_per_100_views for video in result.videos] == [15, pytest.approx(105 / 9)]
    assert result.overall_metrics.views.value == 1000
    assert result.overall_metrics.likes.value == 100
    assert result.overall_metrics.total_video_comments.value == 20
    assert result.overall_metrics.total_interactions.value == 120
    assert result.overall_metrics.engagement_rate_percent.value == 12
    assert result.mean_interactions_per_100_views == 12
    assert result.overall_metrics.total_video_comments.value == 20
    assert result.overall_metrics.collected_comments.value == 9
    assert result.videos[0].metrics.collected_comments.value == 2


def test_missing_and_zero_view_statistics_are_not_invented():
    result = YouTubeVideoEngagementAnalyzer().analyze(YouTubeEngagementAnalyzerInput(
        scope=scope(),
        videos=[YouTubeVideoStatisticsSample(
            video_id="private-video", view_count=0, like_count=0,
            comment_count=None, retrieved_at=NOW,
        )],
    ))
    assert result.metadata.status == AnalysisRunStatus.PARTIAL
    assert result.videos[0].likes_per_100_views is None
    assert result.mean_comments is None
    assert result.mean_comments_per_100_views is None
    assert result.videos_with_comments == 0
    assert result.videos[0].metrics.engagement_rate_percent.reason.value == "zero_views"
    assert result.overall_metrics.engagement_rate_percent.reason.value == "zero_views"


def test_entirely_missing_video_statistics_are_unavailable_not_zero():
    result = YouTubeVideoEngagementAnalyzer().analyze(YouTubeEngagementAnalyzerInput(
        scope=scope(),
        videos=[YouTubeVideoStatisticsSample(video_id="missing", retrieved_at=NOW)],
    ))
    assert result.metadata.status == AnalysisRunStatus.UNAVAILABLE
    assert result.metadata.sample_count == 0
    assert len(result.videos) == 1
    assert result.videos[0].metrics.views.value is None
    assert result.videos[0].metrics.likes.value is None
    assert result.overall_metrics.engagement_rate_percent.value is None
    assert result.overall_metrics.engagement_rate_percent.reason.value == "missing_source_metric"


def test_chart_ready_engagement_json_is_validated_and_uses_distinct_comment_metric():
    from app.schemas.analysis_results import AnalysisJobResult

    result = YouTubeVideoEngagementAnalyzer().analyze(YouTubeEngagementAnalyzerInput(
        scope=scope(),
        videos=[YouTubeVideoStatisticsSample(
            video_id="video-chart", view_count=200, like_count=20, comment_count=10, retrieved_at=NOW,
        )],
    ))
    restored = AnalysisJobResult.model_validate(AnalysisJobResult(analysis_results=[result]).model_dump(mode="json"))
    engagement = restored.analysis_results[0]
    assert engagement.overall_metrics.total_video_comments.value == 10
    assert engagement.overall_metrics.total_interactions.value == 30
    assert engagement.overall_metrics.engagement_rate_percent.value == 15
    assert engagement.videos[0].video_id == "video-chart"
    assert engagement.videos[0].metrics.engagement_rate_percent.unit == "percent"
    invalid_json = engagement.model_dump(mode="json")
    invalid_json["overall_metrics"]["engagement_rate_percent"]["value"] = 30.0
    invalid_json["mean_interactions_per_100_views"] = 30.0
    with pytest.raises(ValidationError, match="Overall engagement rate must use summed metrics"):
        type(engagement).model_validate(invalid_json)


class FakeCollector:
    def __init__(self, outcome):
        self.outcome = outcome

    def collect(self, _snapshot):
        return self.outcome


def configuration():
    return {
        "configuration_version": 1,
        "interpretation": {
            "original_query": "Compare Samsung and Apple iPhone cameras",
            "intent": "comparison",
            "subjects": [
                {"name": "Samsung", "subject_type": "company_or_brand", "context": "Samsung camera", "aspects": []},
                {"name": "Apple iPhone", "subject_type": "product", "context": "Apple iPhone camera", "aspects": []},
            ],
            "comparison_relationships": [
                {"first_subject": "Samsung", "second_subject": "Apple iPhone", "relationship": "compared_with"}
            ],
            "interpretation_version": "6.1",
        },
        "sources": {"youtube_required": True, "news_rss_required": True, "wikipedia_background_context": False},
        "youtube_sampling": {"max_relevant_videos": 5, "comments_per_video": 100, "max_target_comments": 500},
        "analyses": {"sentiment_enabled": True, "engagement_enabled": True, "optional_analyses": []},
    }


def video(video_id, title, views, likes, comments):
    return YouTubeVideoRecord(
        video_id, title, None, NOW, views, likes, comments,
        f"https://youtube.test/watch?v={video_id}", NOW,
    )


def build_processor(*, gate=None, evidence=None, analyzer=None):
    settings = Settings(_env_file=None, auth_secret_key=generate_auth_secret(), collection_max_source_retries=0)
    youtube = FakeCollector(SourceOutcome(CollectionSource.YOUTUBE, SourceOutcomeStatus.SUCCESS, (
        video("vid-samsung", "Samsung camera review", 1000, 100, 20),
        video("vid-apple", "Apple iPhone camera review", 500, 30, 10),
    )))
    rss = FakeCollector(SourceOutcome(CollectionSource.NEWS_RSS, SourceOutcomeStatus.UNAVAILABLE))
    return CollectionAnalysisProcessor(
        settings, youtube, rss,
        youtube_policy_gate=gate,
        youtube_approval_evidence=evidence,
        youtube_engagement_analyzer=analyzer,
    )


def job():
    return type("Job", (), {"configuration_snapshot": configuration(), "lease_lost": None})()


def test_engagement_remains_denied_without_approval_and_skips_analyzer():
    class NeverCalled:
        calls = 0

        def analyze(self, *_args, **_kwargs):
            self.calls += 1
            raise AssertionError("Denied engagement must not invoke analysis.")

    analyzer = NeverCalled()
    result = build_processor(analyzer=analyzer).process(job())
    blocked = [
        item for item in result.analysis_results
        if item.source.value == "youtube" and item.analysis.value == "engagement_analysis"
    ]
    assert len(blocked) == 2
    assert all(item.result_type == "youtube_policy_blocked" for item in blocked)
    assert analyzer.calls == 0


def test_engagement_uses_its_own_approval_and_keeps_subjects_separate():
    class Verifier:
        def verify(self, _evidence):
            return True

    gate_now = datetime.now(timezone.utc)
    evidence = YouTubeExternalApprovalEvidence(
        authority="youtube_api_services", case_reference="synthetic-test-evidence",
        client_id="client", project_id="project", status=YouTubeApprovalStatus.APPROVED,
        permitted_uses=frozenset({
            YouTubePolicyUse.ENGAGEMENT_DERIVATION,
            YouTubePolicyUse.CROSS_CHANNEL_AGGREGATION,
        }),
        signed_evidence="synthetic-only-approval-evidence-value-123456",
        valid_from=gate_now - timedelta(days=1), expires_at=gate_now + timedelta(days=1),
    )
    gate = YouTubeDerivedMetricsPolicyGate(Verifier(), client_id="client", project_id="project")
    result = build_processor(gate=gate, evidence=evidence).process(job())
    metrics = [item for item in result.analysis_results if item.result_type == "youtube_engagement"]
    assert metrics, [item.model_dump() for item in result.analysis_results if item.analysis.value == "engagement_analysis"]
    assert [(item.metadata.subject_index, item.metadata.subject_name) for item in metrics] == [
        (0, "Samsung"), (1, "Apple iPhone")
    ]
    assert [item.mean_likes_per_100_views for item in metrics] == [10, 6]
    assert all(item.metadata.sample_count == 1 for item in metrics)
    serialized = result.model_dump_json()
    assert "vid-samsung" in serialized and "vid-apple" in serialized
    assert "youtube_engagement" in serialized
    persisted = AnalysisJobResult(analysis_results=metrics)
    settings = Settings(_env_file=None, auth_secret_key=generate_auth_secret())
    with pytest.raises(PermissionError, match="youtube_derived_metrics_policy_blocked"):
        AnalysisWorker(None, settings)._verify_youtube_result_persistence(persisted)
    AnalysisWorker(
        None, settings, youtube_policy_gate=gate, youtube_approval_evidence=evidence
    )._verify_youtube_result_persistence(persisted)
