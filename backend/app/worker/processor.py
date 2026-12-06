"""Analysis processors, including bounded source collection orchestration."""

import logging
from collections.abc import Callable
from datetime import date, datetime, time, timezone
from threading import Event
from time import perf_counter, sleep
from typing import Any, Protocol

from app.collections.contracts import (
    CollectionSource,
    SafeSourceErrorCode,
    SourceOutcome,
    SourceOutcomeStatus,
    YouTubeSamplingLimits,
    YouTubeVideoRecord,
)
from app.collections.news_rss import NewsRssCollector
from app.collections.preprocessing import CollectionCancelled, preprocess_outcome
from app.collections.wikipedia import WikipediaContextProvider
from app.collections.youtube import YouTubeVideoMetadataCollector
from app.collections.youtube_quota import YouTubeCommentPageBudget, YouTubeQuotaBudget
from app.analysis.contracts import (
    AnalysisCoverage,
    EngagementMetricAvailability,
    EngagementMetricUnavailableReason,
    YouTubeEngagementMetricValue,
    YouTubeEngagementMetrics,
    AnalysisKind,
    AnalysisExclusionCount,
    AnalysisExclusionReason,
    AnalysisLimitation,
    AnalysisResultMetadata,
    AnalysisRunStatus,
    AnalysisScope,
    ContentBasis,
    NewsRssAspectSentimentResult,
    NewsRssCoverageResult,
    NewsRssEngagementUnavailableResult,
    NewsRssSentimentResult,
    NewsRssTopicResult,
    NewsRssTrendResult,
    YouTubeDerivedMetricsPolicyGate,
    YouTubeExternalApprovalEvidence,
    YouTubePolicyUse,
    YouTubePolicyBlockedResult,
    YouTubeSentimentResult,
    YouTubeIndicSentimentResult,
    YouTubeTopicResult,
    YouTubeAspectSentimentResult,
    YouTubeEngagementResult,
    YouTubeEngagementAnalyzerInput,
    YouTubeEngagementMetricValue,
    YouTubeEngagementMetrics,
    YouTubeVideoStatisticsSample,
    YouTubeTrendResult,
)
from app.analysis.news_rss_sentiment import (
    AnalysisCancelled,
    NewsRssVaderSentimentAnalyzer,
    build_news_rss_sentiment_inputs,
)
from app.analysis.news_rss_topics import NewsRssTopicAnalyzer
from app.analysis.news_rss_aspects import NewsRssAspectSentimentAnalyzer
from app.analysis.news_rss_coverage import CoverageAnalysisCancelled, NewsRssCoverageAnalyzer
from app.analysis.news_rss_trends import NewsRssTrendAnalyzer, TrendAnalysisCancelled
from app.analysis.youtube_sentiment import (
    build_youtube_sentiment_inputs, make_youtube_sentiment_analyzer,
)
from app.analysis.youtube_topics import YouTubeCommentTopicAnalyzer
from app.analysis.youtube_aspects import YouTubeCommentAspectSentimentAnalyzer
from app.analysis.youtube_engagement import YouTubeVideoEngagementAnalyzer
from app.analysis.youtube_trends import YouTubeTrendAnalyzer
from app.analysis.cross_source_comparison import CrossSourceComparisonEngine
from app.summaries.contracts import SummaryEvidence
from app.summaries.adapter import build_summary_evidence
from app.summaries.service import AnalysisSummaryService, rule_based_summary
from app.core.config import Settings
from app.repositories.analysis_jobs import ClaimedJob
from app.schemas.analysis_results import AnalysisJobResult, PersistedSourceOutcome
from app.schemas.analyses import (
    AnalysisSource,
    ConfirmedAnalysisConfiguration,
    ConfirmedOptionalAnalysis,
    OptionalTechnique,
)

logger = logging.getLogger(__name__)


def _log_stage_duration(stage: str, started_at: float) -> None:
    logger.info(
        "analysis_stage_timing stage=%s duration_ms=%.2f",
        stage,
        (perf_counter() - started_at) * 1000,
    )


class AnalysisProcessor(Protocol):
    def process(self, job: ClaimedJob) -> AnalysisJobResult | dict:
        """Return a JSON-compatible result; long processors may poll job.lease_lost."""


class SimulatedAnalysisProcessor:
    def process(self, job: ClaimedJob) -> AnalysisJobResult:
        return AnalysisJobResult(
            simulated=True,
            message=(
                "Simulated test result. No external sources were queried and no "
                "analysis algorithms were run."
            ),
            selected_sources=job.source_config.get("selected_sources", []),
            selected_optional_techniques=job.technique_config.get(
                "selected_optional_techniques", []
            ),
            coverage_status="unavailable",
            comparison_ready=False,
            coverage_note="No usable required-source records were collected; no comparison is available.",
        )


class LeaseLostDuringCollection(RuntimeError):
    """Cooperative cancellation after worker lease loss."""


_TRANSIENT_SOURCE_ERRORS = {
    SafeSourceErrorCode.TIMEOUT,
    SafeSourceErrorCode.NETWORK_ERROR,
    SafeSourceErrorCode.RATE_LIMITED,
    SafeSourceErrorCode.UNKNOWN_SOURCE_ERROR,
}

_TECHNIQUE_MAP = {
    ConfirmedOptionalAnalysis.TOPIC_ANALYSIS: OptionalTechnique.TOPIC_IDENTIFICATION,
    ConfirmedOptionalAnalysis.ASPECT_BASED_SENTIMENT: OptionalTechnique.ASPECT_BASED_SENTIMENT,
    ConfirmedOptionalAnalysis.TREND_ANALYSIS: OptionalTechnique.TREND_ANALYSIS,
    ConfirmedOptionalAnalysis.MULTILINGUAL_SENTIMENT_ANALYSIS: OptionalTechnique.MULTILINGUAL_SENTIMENT_ANALYSIS,
}


class CollectionAnalysisProcessor:
    """Collect and preprocess each source independently, persisting summaries only."""

    def __init__(
        self,
        settings: Settings,
        youtube_collector: Any | None = None,
        news_rss_collector: Any | None = None,
        wikipedia_provider: Any | None = None,
        sleeper: Callable[[float], None] = sleep,
        news_sentiment_analyzer: Any | None = None,
        news_topic_analyzer: Any | None = None,
        news_aspect_analyzer: Any | None = None,
        news_coverage_analyzer: Any | None = None,
        news_trend_analyzer: Any | None = None,
        youtube_policy_gate: YouTubeDerivedMetricsPolicyGate | None = None,
        youtube_approval_evidence: YouTubeExternalApprovalEvidence | None = None,
        youtube_sentiment_analyzer: Any | None = None,
        youtube_indic_sentiment_analyzer: Any | None = None,
        youtube_topic_analyzer: Any | None = None,
        youtube_aspect_analyzer: Any | None = None,
        youtube_engagement_analyzer: Any | None = None,
        youtube_trend_analyzer: Any | None = None,
        youtube_quota_budget: YouTubeQuotaBudget | None = None,
        summary_service: Any | None = None,
    ) -> None:
        self._settings = settings
        self._youtube_policy_gate = youtube_policy_gate or YouTubeDerivedMetricsPolicyGate(
            client_id=settings.youtube_api_client_id,
            project_id=settings.youtube_api_project_id,
        )
        self._youtube_approval_evidence = youtube_approval_evidence
        self._youtube = youtube_collector or YouTubeVideoMetadataCollector(
            settings,
            policy_gate=self._youtube_policy_gate,
            approval_evidence=youtube_approval_evidence,
            quota_budget=youtube_quota_budget,
        )
        self._news = news_rss_collector or NewsRssCollector(settings)
        self._wikipedia = wikipedia_provider or WikipediaContextProvider(settings)
        self._sleeper = sleeper
        self._news_sentiment_analyzer = news_sentiment_analyzer
        self._news_topic_analyzer = news_topic_analyzer
        self._news_aspect_analyzer = news_aspect_analyzer
        self._news_coverage_analyzer = news_coverage_analyzer
        self._news_trend_analyzer = news_trend_analyzer
        self._youtube_sentiment_analyzer = youtube_sentiment_analyzer
        self._youtube_indic_sentiment_analyzer = youtube_indic_sentiment_analyzer
        self._youtube_topic_analyzer = youtube_topic_analyzer
        self._youtube_aspect_analyzer = youtube_aspect_analyzer
        self._youtube_engagement_analyzer = youtube_engagement_analyzer
        self._youtube_trend_analyzer = youtube_trend_analyzer
        self._summary_service = summary_service or AnalysisSummaryService(settings)

    def process(self, job: ClaimedJob) -> AnalysisJobResult:
        started_at = perf_counter()
        try:
            return self._process(job)
        finally:
            _log_stage_duration("processor.total", started_at)

    def _process(self, job: ClaimedJob) -> AnalysisJobResult:
        lease_lost = job.lease_lost
        self._check_lease(lease_lost)
        snapshot = job.configuration_snapshot
        if snapshot is None:
            return self._configuration_failure()
        try:
            config = ConfirmedAnalysisConfiguration.model_validate(snapshot)
            config.validate_application_limits(self._settings)
            config.validate_complete_execution_snapshot()
            YouTubeSamplingLimits().validate(
                videos=config.youtube_sampling.max_relevant_videos,
                comments_per_video=config.youtube_sampling.comments_per_video,
                total_comments=config.youtube_sampling.max_target_comments,
                subjects=len(config.interpretation.subjects),
            )
        except Exception:
            return self._configuration_failure()

        outcomes: dict[CollectionSource, SourceOutcome] = {}
        preprocessed = {}
        subjects = config.interpretation.subjects
        youtube_page_budget = YouTubeCommentPageBudget(
            self._settings.youtube_comment_max_pages_per_video,
            self._settings.youtube_comment_max_pages_per_job,
            job_id=str(getattr(job, "id", "")) or None,
        )
        youtube_outcome: SourceOutcome | None = None
        for source, collector in (
            (CollectionSource.YOUTUBE, self._youtube),
            (CollectionSource.NEWS_RSS, self._news),
        ):
            self._check_lease(lease_lost)
            stage_started = perf_counter()
            outcome = self._collect_with_retry(
                source, collector, snapshot, lease_lost,
                youtube_page_budget if source == CollectionSource.YOUTUBE else None,
            )
            _log_stage_duration(f"collection.{source.value}", stage_started)
            self._check_lease(lease_lost)
            outcomes[source] = outcome
            stage_started = perf_counter()
            if source == CollectionSource.YOUTUBE:
                youtube_outcome = outcome
                # Comment text is left untouched until the analysis entitlement
                # is checked below; video metadata follows the existing path.
                metadata_only = SourceOutcome(
                    CollectionSource.YOUTUBE, outcome.status,
                    tuple(record for record in outcome.records if not hasattr(record, "comment_id")),
                    outcome.error_codes,
                )
                preprocessed[source] = self._preprocess(metadata_only, subjects, lease_lost)
            else:
                preprocessed[source] = self._preprocess(outcome, subjects, lease_lost)
            _log_stage_duration(f"preprocessing.{source.value}", stage_started)
            self._check_lease(lease_lost)

        if config.sources.wikipedia_background_context:
            self._check_lease(lease_lost)
            wiki = self._collect_with_retry(CollectionSource.WIKIPEDIA, self._wikipedia, snapshot, lease_lost)
            self._check_lease(lease_lost)
            outcomes[CollectionSource.WIKIPEDIA] = wiki
            preprocessed[CollectionSource.WIKIPEDIA] = self._preprocess(wiki, subjects, lease_lost)
            self._check_lease(lease_lost)

        persisted_outcomes = {
            source: PersistedSourceOutcome(
                status=outcome.status,
                records_seen=len(outcome.records),
                records_used=len(preprocessed[source].preprocessing.records),
                error_codes=list(outcome.error_codes),
            )
            for source, outcome in outcomes.items()
        }
        analysis_results: list[NewsRssSentimentResult | NewsRssTopicResult | NewsRssAspectSentimentResult | NewsRssCoverageResult | NewsRssTrendResult | YouTubeSentimentResult | YouTubeIndicSentimentResult | YouTubeTopicResult | YouTubeAspectSentimentResult | YouTubeEngagementResult | YouTubeTrendResult | YouTubePolicyBlockedResult] = []
        youtube_summaries = []
        youtube_comments = tuple(
            record for record in (youtube_outcome.records if youtube_outcome is not None else ())
            if hasattr(record, "comment_id")
        )
        youtube_videos = tuple(
            record for record in (youtube_outcome.records if youtube_outcome is not None else ())
            if hasattr(record, "video_id") and not hasattr(record, "comment_id")
        )
        topic_selected = ConfirmedOptionalAnalysis.TOPIC_ANALYSIS in config.analyses.optional_analyses
        aspect_selected = ConfirmedOptionalAnalysis.ASPECT_BASED_SENTIMENT in config.analyses.optional_analyses
        trend_selected = ConfirmedOptionalAnalysis.TREND_ANALYSIS in config.analyses.optional_analyses
        multilingual_sentiment_selected = (
            ConfirmedOptionalAnalysis.MULTILINGUAL_SENTIMENT_ANALYSIS in config.analyses.optional_analyses
        )

        # Engagement uses public video statistics and its own approval scope;
        # it does not depend on the separate comment-collection entitlement.
        prepared_videos = tuple(
            item for item in preprocessed[CollectionSource.YOUTUBE].preprocessing.records
            if item.record_type == "video" and isinstance(item.source_record, YouTubeVideoRecord)
        )
        youtube_videos_by_subject = {
            subject_index: [
                item.source_record for item in prepared_videos
                if any(match.subject_index == subject_index and (match.subject_matched or match.context_matched)
                       for match in item.relevance)
            ]
            for subject_index in range(len(subjects))
        }
        youtube_analysis_started = perf_counter()
        youtube_engagement_started = perf_counter()
        for subject_index, subject in enumerate(subjects):
            self._check_lease(lease_lost)
            if not config.analyses.engagement_enabled:
                continue
            subject_videos = youtube_videos_by_subject[subject_index]
            try:
                self._youtube_policy_gate.require_analysis(
                    YouTubePolicyUse.ENGAGEMENT_DERIVATION,
                    self._youtube_approval_evidence,
                    cross_channel=True,
                )
            except PermissionError:
                analysis_results.append(self._youtube_policy_blocked(
                    subject_index, subject, AnalysisKind.ENGAGEMENT
                ))
                continue
            try:
                if not subject_videos:
                    result = self._youtube_engagement_unavailable(
                        subject_index, subject, len(subject_videos),
                        youtube_outcome.status if youtube_outcome is not None else SourceOutcomeStatus.UNAVAILABLE,
                    )
                else:
                    request = YouTubeEngagementAnalyzerInput(
                        scope=AnalysisScope(subject_index=subject_index, subject_name=subject.name),
                        videos=[YouTubeVideoStatisticsSample(
                            video_id=video.video_id,
                            view_count=video.view_count,
                            like_count=video.like_count,
                            comment_count=video.comment_count,
                            collected_comment_count=len({
                                comment.comment_id for comment in youtube_comments
                                if comment.video_id == video.video_id
                            }),
                            retrieved_at=video.retrieved_at,
                        ) for video in subject_videos],
                        records_seen=len(subject_videos),
                        source_status=youtube_outcome.status if youtube_outcome is not None else SourceOutcomeStatus.UNAVAILABLE,
                    )
                    analyzer = self._youtube_engagement_analyzer
                    if analyzer is None:
                        analyzer = YouTubeVideoEngagementAnalyzer()
                        self._youtube_engagement_analyzer = analyzer
                    result = self._youtube_policy_gate.run_authorized_analysis(
                        YouTubePolicyUse.ENGAGEMENT_DERIVATION,
                        self._youtube_approval_evidence,
                        lambda: analyzer.analyze(request),
                        cross_channel=True,
                    )
                self._check_lease(lease_lost)
                if not isinstance(result, YouTubeEngagementResult):
                    raise ValueError("YouTube engagement analyzer returned an invalid result type.")
                if youtube_outcome is not None and youtube_outcome.status == SourceOutcomeStatus.PARTIAL:
                    result = self._mark_youtube_source_partial(result)
                analysis_results.append(result)
            except PermissionError:
                analysis_results.append(self._youtube_policy_blocked(
                    subject_index, subject, AnalysisKind.ENGAGEMENT
                ))
            except Exception:
                analysis_results.append(self._youtube_engagement_failure(
                    subject_index, subject, len(subject_videos)
                ))

        _log_stage_duration("analysis.youtube.engagement", youtube_engagement_started)
        youtube_comment_analysis_started = perf_counter()
        for subject_index, subject in enumerate(subjects):
            self._check_lease(lease_lost)
            # Current source records do not identify channel ownership, so any
            # subject-level result requires the explicit aggregation entitlement.
            cross_channel = True
            requested = []
            if config.analyses.sentiment_enabled:
                requested.append((AnalysisKind.SENTIMENT, YouTubePolicyUse.SENTIMENT))
            if multilingual_sentiment_selected:
                requested.append((AnalysisKind.MULTILINGUAL_SENTIMENT, YouTubePolicyUse.SENTIMENT))
            if topic_selected:
                requested.append((AnalysisKind.TOPIC, YouTubePolicyUse.TOPIC))
            if aspect_selected:
                requested.append((AnalysisKind.ASPECT_SENTIMENT, YouTubePolicyUse.ASPECT_SENTIMENT))
            if not requested:
                continue
            try:
                self._youtube_policy_gate.require_comment_collection(self._youtube_approval_evidence)
            except PermissionError:
                analysis_results.extend(
                    self._youtube_policy_blocked(subject_index, subject, kind)
                    for kind, _ in requested
                )
                continue
            try:
                request = build_youtube_sentiment_inputs(
                    youtube_comments, (subject,), cancel_event=lease_lost, videos=youtube_videos
                )[0]
                request = request.model_copy(update={
                    "scope": request.scope.model_copy(update={"subject_index": subject_index}),
                    "samples": [sample.model_copy(update={"subject_index": subject_index}) for sample in request.samples],
                })
            except AnalysisCancelled as exc:
                raise LeaseLostDuringCollection("Worker lease lost while preparing YouTube analyses.") from exc
            except Exception:
                for kind, _ in requested:
                    analysis_results.append(self._youtube_analysis_failure(subject_index, subject, kind))
                continue

            for kind, use in requested:
                self._check_lease(lease_lost)
                try:
                    self._youtube_policy_gate.require_analysis(
                        use, self._youtube_approval_evidence, cross_channel=cross_channel
                    )
                except PermissionError:
                    analysis_results.append(self._youtube_policy_blocked(subject_index, subject, kind))
                    continue
                try:
                    if not request.samples:
                        result = self._youtube_unavailable_result(request, kind)
                    elif kind == AnalysisKind.SENTIMENT:
                        analyzer = self._youtube_sentiment_analyzer
                        if analyzer is None:
                            analyzer = make_youtube_sentiment_analyzer("vader")
                            self._youtube_sentiment_analyzer = analyzer
                        result = self._youtube_policy_gate.run_authorized_analysis(
                            use, self._youtube_approval_evidence,
                            lambda: analyzer.analyze(request, cancel_event=lease_lost),
                            cross_channel=cross_channel,
                        )
                    elif kind == AnalysisKind.MULTILINGUAL_SENTIMENT:
                        analyzer = self._youtube_indic_sentiment_analyzer
                        if analyzer is None:
                            analyzer = make_youtube_sentiment_analyzer("indic_36m")
                            self._youtube_indic_sentiment_analyzer = analyzer
                        result = self._youtube_policy_gate.run_authorized_analysis(
                            use, self._youtube_approval_evidence,
                            lambda: analyzer.analyze(request, cancel_event=lease_lost),
                            cross_channel=cross_channel,
                        )
                    elif kind == AnalysisKind.TOPIC:
                        analyzer = self._youtube_topic_analyzer
                        if analyzer is None:
                            analyzer = YouTubeCommentTopicAnalyzer()
                            self._youtube_topic_analyzer = analyzer
                        result = self._youtube_policy_gate.run_authorized_analysis(
                            use, self._youtube_approval_evidence,
                            lambda: analyzer.analyze(request, cancel_event=lease_lost),
                            cross_channel=cross_channel,
                        )
                    else:
                        analyzer = self._youtube_aspect_analyzer
                        if analyzer is None:
                            analyzer = YouTubeCommentAspectSentimentAnalyzer()
                            self._youtube_aspect_analyzer = analyzer
                        result = self._youtube_policy_gate.run_authorized_analysis(
                            use, self._youtube_approval_evidence,
                            lambda: analyzer.analyze(request, cancel_event=lease_lost),
                            cross_channel=cross_channel,
                        )
                    self._check_lease(lease_lost)
                    expected_result = {
                        AnalysisKind.SENTIMENT: YouTubeSentimentResult,
                        AnalysisKind.MULTILINGUAL_SENTIMENT: YouTubeIndicSentimentResult,
                        AnalysisKind.TOPIC: YouTubeTopicResult,
                        AnalysisKind.ASPECT_SENTIMENT: YouTubeAspectSentimentResult,
                    }[kind]
                    if not isinstance(result, expected_result):
                        raise ValueError("YouTube analyzer returned an invalid result type.")
                    if kind == AnalysisKind.SENTIMENT and isinstance(result, YouTubeSentimentResult):
                        if result.distribution is not None:
                            youtube_summaries.append({
                                "source": CollectionSource.YOUTUBE,
                                "analysis": "youtube_sentiment",
                                "subject_index": subject_index,
                                "sample_count": result.metadata.sample_count,
                                "positive_count": result.distribution.positive_count,
                                "neutral_count": result.distribution.neutral_count,
                                "negative_count": result.distribution.negative_count,
                            })
                    if youtube_outcome is not None and youtube_outcome.status == SourceOutcomeStatus.PARTIAL:
                        result = self._mark_youtube_source_partial(result)
                    analysis_results.append(result)
                except AnalysisCancelled as exc:
                    raise LeaseLostDuringCollection("Worker lease lost during YouTube derived analysis.") from exc
                except PermissionError:
                    analysis_results.append(self._youtube_policy_blocked(subject_index, subject, kind))
                except Exception:
                    analysis_results.append(self._youtube_analysis_failure(subject_index, subject, kind))

        _log_stage_duration("analysis.youtube.comments", youtube_comment_analysis_started)
        youtube_trend_started = perf_counter()
        if trend_selected:
            for subject_index, subject in enumerate(subjects):
                self._check_lease(lease_lost)
                try:
                    self._youtube_policy_gate.require_analysis(
                        YouTubePolicyUse.TREND,
                        self._youtube_approval_evidence,
                        cross_channel=True,
                    )
                except PermissionError:
                    analysis_results.append(self._youtube_policy_blocked(
                        subject_index, subject, AnalysisKind.TREND
                    ))
                    continue
                try:
                    subject_videos = youtube_videos_by_subject[subject_index]
                    trend_analyzer = self._youtube_trend_analyzer
                    if trend_analyzer is None:
                        trend_analyzer = YouTubeTrendAnalyzer()
                        self._youtube_trend_analyzer = trend_analyzer
                    engagement_authorized = config.analyses.engagement_enabled and self._youtube_policy_gate.is_authorized(
                        YouTubePolicyUse.ENGAGEMENT_DERIVATION,
                        self._youtube_approval_evidence,
                    ) and self._youtube_policy_gate.is_authorized(
                        YouTubePolicyUse.CROSS_CHANNEL_AGGREGATION,
                        self._youtube_approval_evidence,
                    )
                    sentiment_selected = config.analyses.sentiment_enabled
                    sentiment_authorized = sentiment_selected and self._youtube_policy_gate.is_authorized(
                        YouTubePolicyUse.COMMENT_COLLECTION, self._youtube_approval_evidence
                    ) and self._youtube_policy_gate.is_authorized(
                        YouTubePolicyUse.SENTIMENT, self._youtube_approval_evidence
                    ) and self._youtube_policy_gate.is_authorized(
                        YouTubePolicyUse.CROSS_CHANNEL_AGGREGATION, self._youtube_approval_evidence
                    )
                    topic_authorized = topic_selected and self._youtube_policy_gate.is_authorized(
                        YouTubePolicyUse.COMMENT_COLLECTION, self._youtube_approval_evidence
                    ) and self._youtube_policy_gate.is_authorized(
                        YouTubePolicyUse.TOPIC, self._youtube_approval_evidence
                    ) and self._youtube_policy_gate.is_authorized(
                        YouTubePolicyUse.CROSS_CHANNEL_AGGREGATION, self._youtube_approval_evidence
                    )
                    policy_restricted = (
                        (sentiment_selected and not sentiment_authorized)
                        or (topic_selected and not topic_authorized)
                        or (config.analyses.engagement_enabled and not engagement_authorized)
                    )
                    sentiment_by_bucket = {}
                    topics_by_bucket = {}
                    topic_ids = []
                    additional_dates = []
                    missing_comment_dates = 0
                    component_incomplete = False
                    comment_request = None
                    if sentiment_authorized or topic_authorized:
                        self._youtube_policy_gate.require_comment_collection(self._youtube_approval_evidence)
                        comment_request = build_youtube_sentiment_inputs(
                            youtube_comments, (subject,), cancel_event=lease_lost, videos=youtube_videos
                        )[0]
                        comment_request = comment_request.model_copy(update={
                            "scope": comment_request.scope.model_copy(update={"subject_index": subject_index}),
                            "samples": [sample.model_copy(update={"subject_index": subject_index})
                                        for sample in comment_request.samples],
                        })
                        additional_dates = [sample.published_at for sample in comment_request.samples
                                            if sample.published_at is not None]
                        missing_comment_dates = sum(sample.published_at is None for sample in comment_request.samples)
                    plan_dates = [video.published_at for video in subject_videos if video.published_at is not None]
                    plan_dates.extend(additional_dates)
                    plan = trend_analyzer.plan(plan_dates)
                    if plan is not None and comment_request is not None:
                        granularity, periods = plan
                        comments_by_period = {}
                        for sample in comment_request.samples:
                            if sample.published_at is not None:
                                period = trend_analyzer.bucket_period(sample.published_at, granularity)
                                comments_by_period.setdefault(period, []).append(sample)
                        topic_result = next((item for item in analysis_results
                                             if isinstance(item, YouTubeTopicResult)
                                             and item.metadata.subject_index == subject_index), None)
                        topic_ids = [item.topic_id for item in topic_result.topics] if topic_authorized and topic_result else []
                        for period, samples in comments_by_period.items():
                            self._check_lease(lease_lost)
                            bucket_request = comment_request.model_copy(update={"samples": samples})
                            if sentiment_authorized:
                                sentiment_analyzer = self._youtube_sentiment_analyzer
                                if sentiment_analyzer is None:
                                    sentiment_analyzer = make_youtube_sentiment_analyzer("vader")
                                    self._youtube_sentiment_analyzer = sentiment_analyzer
                                sentiment_by_bucket[period] = self._youtube_policy_gate.run_authorized_analysis(
                                    YouTubePolicyUse.SENTIMENT,
                                    self._youtube_approval_evidence,
                                    lambda request=bucket_request, analyzer=sentiment_analyzer: analyzer.analyze(
                                        request, cancel_event=lease_lost
                                    ),
                                    cross_channel=True,
                                )
                            if topic_authorized and topic_ids:
                                topic_analyzer = self._youtube_topic_analyzer
                                if topic_analyzer is None:
                                    topic_analyzer = YouTubeCommentTopicAnalyzer()
                                    self._youtube_topic_analyzer = topic_analyzer
                                topics_by_bucket[period] = self._youtube_policy_gate.run_authorized_analysis(
                                    YouTubePolicyUse.TOPIC,
                                    self._youtube_approval_evidence,
                                    lambda request=bucket_request, analyzer=topic_analyzer: analyzer.analyze(
                                        request, cancel_event=lease_lost
                                    ),
                                    cross_channel=True,
                                )
                        if sentiment_authorized and not any(
                            item.distribution is not None for item in sentiment_by_bucket.values()
                        ):
                            component_incomplete = True
                        if topic_authorized and (
                            not topic_ids or not any(item.topics for item in topics_by_bucket.values())
                        ):
                            component_incomplete = True
                    if engagement_authorized:
                        self._youtube_policy_gate.require_analysis(
                            YouTubePolicyUse.ENGAGEMENT_DERIVATION,
                            self._youtube_approval_evidence,
                            cross_channel=True,
                        )
                    trend_result = self._youtube_policy_gate.run_authorized_analysis(
                        YouTubePolicyUse.TREND,
                        self._youtube_approval_evidence,
                        lambda: trend_analyzer.analyze(
                            AnalysisScope(subject_index=subject_index, subject_name=subject.name),
                            subject_videos,
                            records_seen=(
                                len(subject_videos)
                                + len(comment_request.samples)
                                + sum(item.count for item in comment_request.preexcluded)
                                if comment_request else len(subject_videos)
                            ),
                            additional_dates=additional_dates,
                            sentiment_by_bucket=sentiment_by_bucket,
                            topics_by_bucket=topics_by_bucket,
                            topic_ids=topic_ids,
                            engagement_authorized=engagement_authorized,
                            source_status=youtube_outcome.status if youtube_outcome else SourceOutcomeStatus.UNAVAILABLE,
                            policy_restricted_component=policy_restricted,
                            component_incomplete=component_incomplete,
                            missing_additional_dates=missing_comment_dates,
                            cancel_event=lease_lost,
                        ),
                        cross_channel=True,
                    )
                    self._check_lease(lease_lost)
                    if not isinstance(trend_result, YouTubeTrendResult):
                        raise ValueError("YouTube trend analyzer returned an invalid result type.")
                    if youtube_outcome is not None and youtube_outcome.status == SourceOutcomeStatus.PARTIAL:
                        trend_result = self._mark_youtube_source_partial(trend_result)
                    analysis_results.append(trend_result)
                except AnalysisCancelled as exc:
                    raise LeaseLostDuringCollection("Worker lease lost during YouTube trend analysis.") from exc
                except PermissionError:
                    analysis_results.append(self._youtube_policy_blocked(
                        subject_index, subject, AnalysisKind.TREND
                    ))
                except Exception:
                    analysis_results.append(self._youtube_trend_failure(
                        subject_index, subject, len(youtube_videos_by_subject[subject_index])
                    ))
        _log_stage_duration("analysis.youtube.trend", youtube_trend_started)
        _log_stage_duration("analysis.youtube", youtube_analysis_started)
        rss_inputs = {}
        topic_results_by_subject: dict[int, NewsRssTopicResult] = {}
        if config.analyses.engagement_enabled:
            analysis_results.extend(
                self._news_rss_engagement_unavailable(subject_index, subject)
                for subject_index, subject in enumerate(subjects)
            )
        rss_analysis_started = perf_counter()
        rss_inputs_started = perf_counter()
        if config.analyses.sentiment_enabled or topic_selected or aspect_selected or trend_selected:
            rss_outcome = outcomes[CollectionSource.NEWS_RSS]
            try:
                rss_inputs = build_news_rss_sentiment_inputs(
                    preprocessed[CollectionSource.NEWS_RSS].preprocessing.records,
                    subjects,
                    # The confirmed snapshot contains free-form time_period text,
                    # not a validated date range. Never infer dates from it.
                    time_window=None,
                    source_records=rss_outcome.records,
                )
            except Exception:
                # Input validation failures are analysis failures. They must not
                # escape to the worker's whole-job retry path.
                if config.analyses.sentiment_enabled:
                    analysis_results.extend(
                        self._sentiment_failure_for_subject(index, subject)
                        for index, subject in enumerate(subjects)
                    )
                if topic_selected:
                    analysis_results.extend(
                        self._topic_failure_for_subject(index, subject)
                        for index, subject in enumerate(subjects)
                    )
                if aspect_selected:
                    analysis_results.extend(
                        self._aspect_failure_for_subject(index, subject)
                        for index, subject in enumerate(subjects)
                    )
                rss_inputs = {}
            self._check_lease(lease_lost)
        _log_stage_duration("analysis.news_rss.input_building", rss_inputs_started)
        rss_comment_analysis_started = perf_counter()
        if config.analyses.sentiment_enabled or topic_selected or aspect_selected:
            analyzer = self._news_sentiment_analyzer
            for subject_index, request in rss_inputs.items():
                self._check_lease(lease_lost)
                if config.analyses.sentiment_enabled:
                    if not request.samples:
                        result = self._sentiment_unavailable(request)
                    else:
                        try:
                            if analyzer is None:
                                analyzer = NewsRssVaderSentimentAnalyzer()
                                self._news_sentiment_analyzer = analyzer
                            result = analyzer.analyze(request, cancel_event=lease_lost)
                        except AnalysisCancelled as exc:
                            raise LeaseLostDuringCollection("Worker lease lost during RSS sentiment analysis.") from exc
                        except Exception:
                            # Analyzer errors are analysis failures, not source errors;
                            # do not repeat external collection for them.
                            result = self._sentiment_failure(request)
                    self._check_lease(lease_lost)
                    if not isinstance(result, NewsRssSentimentResult):
                        result = self._sentiment_failure(request)
                    if rss_outcome.status == SourceOutcomeStatus.PARTIAL:
                        result = self._mark_sentiment_source_partial(result)
                    analysis_results.append(NewsRssSentimentResult.model_validate(result))

                if topic_selected:
                    topic_analyzer = self._news_topic_analyzer
                    try:
                        if topic_analyzer is None:
                            topic_analyzer = NewsRssTopicAnalyzer()
                            self._news_topic_analyzer = topic_analyzer
                        topic_result = topic_analyzer.analyze(request, cancel_event=lease_lost)
                    except AnalysisCancelled as exc:
                        raise LeaseLostDuringCollection("Worker lease lost during RSS topic analysis.") from exc
                    except Exception:
                        topic_result = self._topic_failure(request)
                    self._check_lease(lease_lost)
                    if not isinstance(topic_result, NewsRssTopicResult):
                        topic_result = self._topic_failure(request)
                    if rss_outcome.status == SourceOutcomeStatus.PARTIAL:
                        topic_result = self._mark_topic_source_partial(topic_result)
                    topic_results_by_subject[subject_index] = NewsRssTopicResult.model_validate(topic_result)
                    analysis_results.append(NewsRssTopicResult.model_validate(topic_result))

                if aspect_selected:
                    has_aspect_candidate = any(
                        set(sample.matched_aspects) & set(request.scope.matched_aspects)
                        for sample in request.samples
                    )
                    if not has_aspect_candidate:
                        aspect_result = self._aspect_unavailable(request)
                    else:
                        aspect_analyzer = self._news_aspect_analyzer
                        try:
                            if aspect_analyzer is None:
                                aspect_analyzer = NewsRssAspectSentimentAnalyzer()
                                self._news_aspect_analyzer = aspect_analyzer
                            aspect_result = aspect_analyzer.analyze(request, cancel_event=lease_lost)
                        except AnalysisCancelled as exc:
                            raise LeaseLostDuringCollection("Worker lease lost during RSS aspect analysis.") from exc
                        except Exception:
                            aspect_result = self._aspect_failure(request)
                    self._check_lease(lease_lost)
                    if not isinstance(aspect_result, NewsRssAspectSentimentResult):
                        aspect_result = self._aspect_failure(request)
                    if rss_outcome.status == SourceOutcomeStatus.PARTIAL:
                        aspect_result = self._mark_aspect_source_partial(aspect_result)
                    analysis_results.append(NewsRssAspectSentimentResult.model_validate(aspect_result))
        _log_stage_duration("analysis.news_rss.sentiment_topic_aspect", rss_comment_analysis_started)

        # Coverage is a mandatory RSS metadata aggregate, independent of the
        # optional analyzers and never based on full article text.
        rss_coverage_started = perf_counter()
        rss_outcome = outcomes[CollectionSource.NEWS_RSS]
        coverage_analyzer = self._news_coverage_analyzer
        for subject_index, subject in enumerate(subjects):
            self._check_lease(lease_lost)
            try:
                if coverage_analyzer is None:
                    coverage_analyzer = NewsRssCoverageAnalyzer()
                    self._news_coverage_analyzer = coverage_analyzer
                coverage_result = coverage_analyzer.analyze(
                    rss_outcome.records,
                    subject,
                    subject_index=subject_index,
                    source_status=rss_outcome.status,
                    cancel_event=lease_lost,
                )
            except CoverageAnalysisCancelled as exc:
                raise LeaseLostDuringCollection("Worker lease lost during RSS coverage analysis.") from exc
            except Exception:
                coverage_result = self._coverage_failure(subject_index, subject, len(rss_outcome.records))
            self._check_lease(lease_lost)
            if not isinstance(coverage_result, NewsRssCoverageResult):
                coverage_result = self._coverage_failure(subject_index, subject, len(rss_outcome.records))
            analysis_results.append(NewsRssCoverageResult.model_validate(coverage_result))

        _log_stage_duration("analysis.news_rss.coverage", rss_coverage_started)
        rss_trend_started = perf_counter()
        if trend_selected:
            trend_analyzer = self._news_trend_analyzer
            for subject_index, subject in enumerate(subjects):
                self._check_lease(lease_lost)
                request = rss_inputs.get(subject_index)
                if request is None:
                    trend_result = self._trend_failure_for_subject(
                        subject_index, subject, len(rss_outcome.records)
                    )
                else:
                    try:
                        if trend_analyzer is None:
                            trend_analyzer = NewsRssTrendAnalyzer(topic_analyzer=self._news_topic_analyzer)
                            self._news_trend_analyzer = trend_analyzer
                        trend_result = trend_analyzer.analyze(
                            request,
                            rss_outcome.records,
                            source_status=rss_outcome.status,
                            topic_result=topic_results_by_subject.get(subject_index),
                            cancel_event=lease_lost,
                        )
                    except TrendAnalysisCancelled as exc:
                        raise LeaseLostDuringCollection("Worker lease lost during RSS trend analysis.") from exc
                    except Exception:
                        trend_result = self._trend_failure_for_subject(
                            subject_index, subject, len(rss_outcome.records)
                        )
                self._check_lease(lease_lost)
                if not isinstance(trend_result, NewsRssTrendResult):
                    trend_result = self._trend_failure_for_subject(
                        subject_index, subject, len(rss_outcome.records)
                    )
                analysis_results.append(NewsRssTrendResult.model_validate(trend_result))
        _log_stage_duration("analysis.news_rss.trend", rss_trend_started)
        _log_stage_duration("analysis.news_rss", rss_analysis_started)

        aggregation_started = perf_counter()
        required = (CollectionSource.YOUTUBE, CollectionSource.NEWS_RSS)
        required_used = sum(persisted_outcomes[source].records_used for source in required)
        all_selected_complete = all(
            persisted_outcomes[source].status == SourceOutcomeStatus.SUCCESS
            and persisted_outcomes[source].records_used > 0
            for source in outcomes
        )
        required_complete = all(
            persisted_outcomes[source].status == SourceOutcomeStatus.SUCCESS
            and persisted_outcomes[source].records_used > 0
            for source in required
        )
        if required_complete and all_selected_complete:
            coverage = "complete"
            note = "Required sources are complete and RSS summary sentiment ran; source metrics remain separate unless compatibility checks pass."
        elif required_used:
            coverage = "partial"
            note = "Source coverage is incomplete; do not treat this as a complete comparison."
        else:
            coverage = "unavailable"
            note = "No usable required-source records were collected; no comparison is available."

        source_comparisons = []
        selected_comparison_analyses = set()
        if config.analyses.sentiment_enabled:
            selected_comparison_analyses.add(AnalysisKind.SENTIMENT)
        if config.analyses.engagement_enabled:
            selected_comparison_analyses.add(AnalysisKind.ENGAGEMENT)
        if topic_selected:
            selected_comparison_analyses.add(AnalysisKind.TOPIC)
        if aspect_selected:
            selected_comparison_analyses.add(AnalysisKind.ASPECT_SENTIMENT)
        if trend_selected:
            selected_comparison_analyses.add(AnalysisKind.TREND)
        comparison_uses = set()
        for result in analysis_results:
            if getattr(result, "source", None) != CollectionSource.YOUTUBE:
                continue
            if isinstance(result, YouTubeIndicSentimentResult):
                continue
            if isinstance(result, YouTubePolicyBlockedResult) and result.analysis == AnalysisKind.MULTILINGUAL_SENTIMENT:
                continue
            if isinstance(result, YouTubeSentimentResult):
                comparison_uses.add(YouTubePolicyUse.SENTIMENT)
            elif isinstance(result, YouTubeTopicResult):
                comparison_uses.add(YouTubePolicyUse.TOPIC)
            elif isinstance(result, YouTubeAspectSentimentResult):
                comparison_uses.add(YouTubePolicyUse.ASPECT_SENTIMENT)
            elif isinstance(result, YouTubeEngagementResult):
                comparison_uses.add(YouTubePolicyUse.ENGAGEMENT_DERIVATION)
            elif isinstance(result, YouTubeTrendResult):
                comparison_uses.add(YouTubePolicyUse.TREND)
                metrics = {series.metric for series in result.series}
                if any(metric.startswith("sentiment_") for metric in metrics):
                    comparison_uses.add(YouTubePolicyUse.SENTIMENT)
                if "topic_comment_count" in metrics:
                    comparison_uses.add(YouTubePolicyUse.TOPIC)
                if any(metric in {
                    "mean_views", "mean_likes_per_100_views", "mean_comments_per_100_views",
                    "mean_interactions_per_100_views",
                } for metric in metrics):
                    comparison_uses.add(YouTubePolicyUse.ENGAGEMENT_DERIVATION)
        comparison_authorized = True
        if comparison_uses:
            comparison_uses.add(YouTubePolicyUse.CROSS_CHANNEL_AGGREGATION)
            try:
                for use in comparison_uses:
                    self._youtube_policy_gate.require_analysis(
                        use, self._youtube_approval_evidence, cross_channel=True
                    )
            except PermissionError:
                comparison_authorized = False
        if comparison_authorized and comparison_uses and any(
            item.source == CollectionSource.NEWS_RSS for item in analysis_results
        ):
            source_comparisons = CrossSourceComparisonEngine().compare(
                [item for item in analysis_results if not (
                    isinstance(item, YouTubeIndicSentimentResult)
                    or isinstance(item, YouTubePolicyBlockedResult)
                    and item.analysis == AnalysisKind.MULTILINGUAL_SENTIMENT
                )],
                [subject.name for subject in subjects],
                selected_analyses=selected_comparison_analyses,
            )

        comparison_ready = (
            bool(source_comparisons)
            and len(source_comparisons) == len(subjects)
            and all(item.comparison_ready for item in source_comparisons)
        )
        _log_stage_duration("aggregation", aggregation_started)

        result = AnalysisJobResult(
            simulated=False,
            selected_sources=[
                AnalysisSource.YOUTUBE,
                AnalysisSource.NEWS_RSS,
                *([AnalysisSource.WIKIPEDIA] if config.sources.wikipedia_background_context else []),
            ],
            selected_optional_techniques=[
                _TECHNIQUE_MAP[technique] for technique in config.analyses.optional_analyses
            ],
            source_outcomes=persisted_outcomes,
            analysis_summaries=youtube_summaries,
            analysis_results=analysis_results,
            source_comparisons=source_comparisons,
            coverage_status=coverage,
            comparison_ready=comparison_ready,
            coverage_note=note,
        )
        self._check_lease(lease_lost)
        summary_evidence = SummaryEvidence()
        summary_started = perf_counter()
        try:
            summary_input = self._summary_input_with_current_youtube_authorization(result)
            summary_evidence = build_summary_evidence(summary_input)
            summary = self._summary_service.summarize(summary_evidence)
        except Exception:
            # Summary enrichment is optional; failures never fail collection or analysis.
            summary = rule_based_summary(summary_evidence, "provider_failure")
        _log_stage_duration("summary", summary_started)
        return result.model_copy(update={"comparative_summary": summary})

    def _summary_input_with_current_youtube_authorization(
        self, result: AnalysisJobResult
    ) -> AnalysisJobResult:
        """Recheck approval before any YouTube-derived aggregates reach a hosted model."""
        youtube_rows = [
            row for row in result.analysis_results
            if row.source == CollectionSource.YOUTUBE
            and not isinstance(row, YouTubePolicyBlockedResult)
        ]
        try:
            for row in youtube_rows:
                uses = set()
                if isinstance(row, YouTubeSentimentResult):
                    uses.add(YouTubePolicyUse.SENTIMENT)
                    uses.add(YouTubePolicyUse.COMMENT_COLLECTION)
                elif isinstance(row, YouTubeTopicResult):
                    uses.add(YouTubePolicyUse.TOPIC)
                    uses.add(YouTubePolicyUse.COMMENT_COLLECTION)
                elif isinstance(row, YouTubeAspectSentimentResult):
                    uses.add(YouTubePolicyUse.ASPECT_SENTIMENT)
                    uses.add(YouTubePolicyUse.COMMENT_COLLECTION)
                elif isinstance(row, YouTubeEngagementResult):
                    uses.add(YouTubePolicyUse.ENGAGEMENT_DERIVATION)
                elif isinstance(row, YouTubeTrendResult):
                    uses.add(YouTubePolicyUse.TREND)
                    metrics = {series.metric for series in row.series}
                    if any(metric.startswith("sentiment_") for metric in metrics):
                        uses.add(YouTubePolicyUse.SENTIMENT)
                        uses.add(YouTubePolicyUse.COMMENT_COLLECTION)
                    if "topic_comment_count" in metrics:
                        uses.add(YouTubePolicyUse.TOPIC)
                        uses.add(YouTubePolicyUse.COMMENT_COLLECTION)
                    if any(metric in {
                        "mean_views", "mean_likes_per_100_views", "mean_comments_per_100_views",
                        "mean_interactions_per_100_views",
                    } for metric in metrics):
                        uses.add(YouTubePolicyUse.ENGAGEMENT_DERIVATION)
                for use in uses:
                    self._youtube_policy_gate.require_analysis(
                        use, self._youtube_approval_evidence, cross_channel=True
                    )
        except PermissionError:
            # Do not forward result values or comparisons if authorization is no longer valid.
            return result.model_copy(update={
                "analysis_results": [row for row in result.analysis_results
                                     if row.source != CollectionSource.YOUTUBE],
                "analysis_summaries": [],
                "source_comparisons": [],
                "comparison_ready": False,
            })
        return result

    def _collect_with_retry(
        self, source: CollectionSource, collector: Any, snapshot: dict, lease_lost: Event | None,
        youtube_page_budget: YouTubeCommentPageBudget | None = None,
    ) -> SourceOutcome:
        accumulated_records = []
        accumulated_errors: list[SafeSourceErrorCode] = []
        last_status = SourceOutcomeStatus.FAILED
        max_retries = self._settings.collection_max_source_retries
        for attempt in range(max_retries + 1):
            self._check_lease(lease_lost)
            try:
                cancellable_collect = getattr(collector, "collect_cancellable", None)
                if source == CollectionSource.YOUTUBE and callable(cancellable_collect):
                    outcome = cancellable_collect(
                        snapshot, cancel_event=lease_lost, page_budget=youtube_page_budget
                    )
                else:
                    outcome = collector.collect(snapshot)
                if not isinstance(outcome, SourceOutcome) or outcome.source != source:
                    raise ValueError("Collector returned an invalid source outcome.")
            except CollectionCancelled as exc:
                raise LeaseLostDuringCollection("Worker lease lost during source collection.") from exc
            except Exception:
                outcome = SourceOutcome(
                    source=source,
                    status=SourceOutcomeStatus.FAILED,
                    error_codes=(SafeSourceErrorCode.UNKNOWN_SOURCE_ERROR,),
                )
            self._check_lease(lease_lost)
            last_status = outcome.status
            if outcome.status == SourceOutcomeStatus.SUCCESS:
                return outcome
            accumulated_records.extend(outcome.records)
            accumulated_errors.extend(outcome.error_codes)
            retryable = bool(set(outcome.error_codes) & _TRANSIENT_SOURCE_ERRORS)
            if not retryable or attempt >= max_retries:
                break
            delay = self._settings.collection_retry_backoff_seconds * (2**attempt)
            if lease_lost is not None:
                if lease_lost.wait(delay):
                    raise LeaseLostDuringCollection("Worker lease lost during source retry backoff.")
            elif delay:
                self._sleeper(delay)
            self._check_lease(lease_lost)

        errors = tuple(dict.fromkeys(accumulated_errors))
        if accumulated_records:
            return SourceOutcome(source, SourceOutcomeStatus.PARTIAL, tuple(accumulated_records), errors)
        if last_status == SourceOutcomeStatus.UNAVAILABLE:
            return SourceOutcome(source, last_status, (), errors)
        return SourceOutcome(source, SourceOutcomeStatus.FAILED, (), errors or (SafeSourceErrorCode.UNKNOWN_SOURCE_ERROR,))

    @staticmethod
    def _preprocess(outcome: SourceOutcome, subjects, lease_lost: Event | None):
        try:
            return preprocess_outcome(outcome, subjects, lease_lost)
        except CollectionCancelled:
            raise LeaseLostDuringCollection("Worker lease lost during preprocessing.") from None

    @staticmethod
    def _check_lease(lease_lost: Event | None) -> None:
        if lease_lost is not None and lease_lost.is_set():
            raise LeaseLostDuringCollection("Worker lease lost during collection.")

    @staticmethod
    def _configuration_failure() -> AnalysisJobResult:
        failed = PersistedSourceOutcome(
            status=SourceOutcomeStatus.FAILED,
            records_seen=0,
            records_used=0,
            error_codes=[SafeSourceErrorCode.POLICY_BLOCKED],
        )
        return AnalysisJobResult(
            selected_sources=[AnalysisSource.YOUTUBE, AnalysisSource.NEWS_RSS],
            source_outcomes={CollectionSource.YOUTUBE: failed, CollectionSource.NEWS_RSS: failed},
            coverage_status="unavailable",
            comparison_ready=False,
            coverage_note="No usable required-source records were collected; no comparison is available.",
            comparative_summary=rule_based_summary(SummaryEvidence(), "insufficient_evidence"),
        )

    @staticmethod
    def _coverage_failure(subject_index: int, subject, records_seen: int) -> NewsRssCoverageResult:
        return NewsRssCoverageResult(
            metadata=AnalysisResultMetadata(
                subject_index=subject_index,
                subject_name=subject.name,
                time_window=None,
                status=AnalysisRunStatus.FAILED,
                content_basis=ContentBasis.NEWS_RSS_METADATA,
                method=None,
                version=None,
                sample_count=0,
                records_seen=records_seen,
                coverage=AnalysisCoverage.UNAVAILABLE,
            ),
            publishers=[],
            dated_article_count=0,
            missing_publisher_count=0,
            missing_timestamp_count=0,
            duplicate_count=0,
            empty_count=0,
            irrelevant_count=0,
            date_granularity=None,
            date_buckets=[],
        )

    @staticmethod
    def _trend_failure_for_subject(subject_index: int, subject, records_seen: int) -> NewsRssTrendResult:
        return NewsRssTrendResult(
            metadata=AnalysisResultMetadata(
                subject_index=subject_index,
                subject_name=subject.name,
                time_window=None,
                status=AnalysisRunStatus.FAILED,
                content_basis=ContentBasis.NEWS_RSS_SUMMARY_METADATA,
                method=None,
                version=None,
                sample_count=0,
                records_seen=records_seen,
                coverage=AnalysisCoverage.UNAVAILABLE,
            ),
        )

    @staticmethod
    def _sentiment_failure(request) -> NewsRssSentimentResult:
        records_seen = len(request.samples) + sum(item.count for item in request.preexcluded)
        return NewsRssSentimentResult(
            metadata=AnalysisResultMetadata(
                subject_index=request.scope.subject_index,
                subject_name=request.scope.subject_name,
                time_window=None,
                status=AnalysisRunStatus.FAILED,
                content_basis=ContentBasis.NEWS_RSS_SUMMARY,
                method=None,
                version=None,
                sample_count=0,
                records_seen=records_seen,
                coverage=AnalysisCoverage.UNAVAILABLE,
                limitations=[AnalysisLimitation.SUMMARY_ONLY],
            ),
            distribution=None,
        )

    @staticmethod
    def _sentiment_failure_for_subject(subject_index: int, subject) -> NewsRssSentimentResult:
        return NewsRssSentimentResult(
            metadata=AnalysisResultMetadata(
                subject_index=subject_index,
                subject_name=subject.name,
                time_window=None,
                status=AnalysisRunStatus.FAILED,
                content_basis=ContentBasis.NEWS_RSS_SUMMARY,
                method=None,
                version=None,
                sample_count=0,
                records_seen=0,
                coverage=AnalysisCoverage.UNAVAILABLE,
                limitations=[AnalysisLimitation.SUMMARY_ONLY],
            ),
            distribution=None,
        )

    @staticmethod
    def _sentiment_unavailable(request) -> NewsRssSentimentResult:
        return NewsRssSentimentResult(
            metadata=AnalysisResultMetadata(
                subject_index=request.scope.subject_index,
                subject_name=request.scope.subject_name,
                time_window=None,
                status=AnalysisRunStatus.UNAVAILABLE,
                content_basis=ContentBasis.NEWS_RSS_SUMMARY,
                method=None,
                version=None,
                sample_count=0,
                records_seen=sum(item.count for item in request.preexcluded),
                coverage=AnalysisCoverage.UNAVAILABLE,
                limitations=[AnalysisLimitation.SUMMARY_ONLY],
            ),
            distribution=None,
            exclusions=request.preexcluded,
        )

    @staticmethod
    def _news_rss_engagement_unavailable(
        subject_index: int, subject
    ) -> NewsRssEngagementUnavailableResult:
        return NewsRssEngagementUnavailableResult(
            metadata=AnalysisResultMetadata(
                subject_index=subject_index,
                subject_name=subject.name,
                status=AnalysisRunStatus.UNAVAILABLE,
                content_basis=ContentBasis.NONE,
                sample_count=0,
                records_seen=0,
                coverage=AnalysisCoverage.UNAVAILABLE,
                limitations=[AnalysisLimitation.METRICS_NOT_PROVIDED_BY_SOURCE],
            )
        )

    @staticmethod
    def _mark_sentiment_source_partial(
        result: NewsRssSentimentResult,
    ) -> NewsRssSentimentResult:
        limitations = set(result.metadata.limitations)
        limitations.add(AnalysisLimitation.SOURCE_COVERAGE_INCOMPLETE)
        update = {"limitations": sorted(limitations, key=lambda item: item.value)}
        if result.metadata.status in (AnalysisRunStatus.SUCCESS, AnalysisRunStatus.PARTIAL):
            update.update({"status": AnalysisRunStatus.PARTIAL, "coverage": AnalysisCoverage.PARTIAL})
        metadata = AnalysisResultMetadata.model_validate({**result.metadata.model_dump(), **update})
        return NewsRssSentimentResult.model_validate({
            **result.model_dump(),
            "metadata": metadata,
        })

    @staticmethod
    def _topic_failure(request) -> NewsRssTopicResult:
        return NewsRssTopicResult(
            metadata=AnalysisResultMetadata(
                subject_index=request.scope.subject_index,
                subject_name=request.scope.subject_name,
                time_window=None,
                status=AnalysisRunStatus.FAILED,
                content_basis=ContentBasis.NEWS_RSS_SUMMARY,
                method=None,
                version=None,
                sample_count=0,
                records_seen=len(request.samples) + sum(item.count for item in request.preexcluded),
                coverage=AnalysisCoverage.UNAVAILABLE,
                limitations=[AnalysisLimitation.SUMMARY_ONLY],
            ),
            topics=[],
        )

    @staticmethod
    def _topic_failure_for_subject(subject_index: int, subject) -> NewsRssTopicResult:
        return NewsRssTopicResult(
            metadata=AnalysisResultMetadata(
                subject_index=subject_index,
                subject_name=subject.name,
                time_window=None,
                status=AnalysisRunStatus.FAILED,
                content_basis=ContentBasis.NEWS_RSS_SUMMARY,
                method=None,
                version=None,
                sample_count=0,
                records_seen=0,
                coverage=AnalysisCoverage.UNAVAILABLE,
                limitations=[AnalysisLimitation.SUMMARY_ONLY],
            ),
            topics=[],
        )

    @staticmethod
    def _mark_topic_source_partial(result: NewsRssTopicResult) -> NewsRssTopicResult:
        limitations = set(result.metadata.limitations)
        limitations.add(AnalysisLimitation.SOURCE_COVERAGE_INCOMPLETE)
        update = {"limitations": sorted(limitations, key=lambda item: item.value)}
        if result.metadata.status in (AnalysisRunStatus.SUCCESS, AnalysisRunStatus.PARTIAL):
            update.update({"status": AnalysisRunStatus.PARTIAL, "coverage": AnalysisCoverage.PARTIAL})
        metadata = AnalysisResultMetadata.model_validate({**result.metadata.model_dump(), **update})
        return NewsRssTopicResult.model_validate({**result.model_dump(), "metadata": metadata})

    @staticmethod
    def _aspect_failure(request) -> NewsRssAspectSentimentResult:
        return NewsRssAspectSentimentResult(
            metadata=AnalysisResultMetadata(
                subject_index=request.scope.subject_index,
                subject_name=request.scope.subject_name,
                time_window=None,
                status=AnalysisRunStatus.FAILED,
                content_basis=ContentBasis.NEWS_RSS_SUMMARY,
                method=None,
                version=None,
                sample_count=0,
                records_seen=len(request.samples) + sum(item.count for item in request.preexcluded),
                coverage=AnalysisCoverage.UNAVAILABLE,
                limitations=[AnalysisLimitation.SUMMARY_ONLY],
            ),
            aspects=[],
        )

    @staticmethod
    def _aspect_failure_for_subject(subject_index: int, subject) -> NewsRssAspectSentimentResult:
        return NewsRssAspectSentimentResult(
            metadata=AnalysisResultMetadata(
                subject_index=subject_index,
                subject_name=subject.name,
                time_window=None,
                status=AnalysisRunStatus.FAILED,
                content_basis=ContentBasis.NEWS_RSS_SUMMARY,
                method=None,
                version=None,
                sample_count=0,
                records_seen=0,
                coverage=AnalysisCoverage.UNAVAILABLE,
                limitations=[AnalysisLimitation.SUMMARY_ONLY],
            ),
            aspects=[],
        )

    @staticmethod
    def _aspect_unavailable(request) -> NewsRssAspectSentimentResult:
        return NewsRssAspectSentimentResult(
            metadata=AnalysisResultMetadata(
                subject_index=request.scope.subject_index,
                subject_name=request.scope.subject_name,
                time_window=None,
                status=AnalysisRunStatus.UNAVAILABLE,
                content_basis=ContentBasis.NEWS_RSS_SUMMARY,
                method=None,
                version=None,
                sample_count=0,
                records_seen=len(request.samples) + sum(item.count for item in request.preexcluded),
                coverage=AnalysisCoverage.UNAVAILABLE,
                limitations=[AnalysisLimitation.SUMMARY_ONLY],
            ),
            aspects=[],
        )

    @staticmethod
    def _mark_aspect_source_partial(
        result: NewsRssAspectSentimentResult,
    ) -> NewsRssAspectSentimentResult:
        limitations = set(result.metadata.limitations)
        limitations.add(AnalysisLimitation.SOURCE_COVERAGE_INCOMPLETE)
        update = {"limitations": sorted(limitations, key=lambda item: item.value)}
        if result.metadata.status in (AnalysisRunStatus.SUCCESS, AnalysisRunStatus.PARTIAL):
            update.update({"status": AnalysisRunStatus.PARTIAL, "coverage": AnalysisCoverage.PARTIAL})
        metadata = AnalysisResultMetadata.model_validate({**result.metadata.model_dump(), **update})
        return NewsRssAspectSentimentResult.model_validate({**result.model_dump(), "metadata": metadata})

    @staticmethod
    def _youtube_policy_blocked(subject_index: int, subject, analysis: AnalysisKind) -> YouTubePolicyBlockedResult:
        basis = (
            ContentBasis.YOUTUBE_VIDEO_STATISTICS
            if analysis == AnalysisKind.ENGAGEMENT
            else ContentBasis.YOUTUBE_COMMENT_AND_VIDEO_STATISTICS
            if analysis == AnalysisKind.TREND
            else ContentBasis.YOUTUBE_COMMENT
        )
        return YouTubePolicyBlockedResult(
            analysis=analysis,
            metadata=AnalysisResultMetadata(
                subject_index=subject_index,
                subject_name=subject.name,
                status=AnalysisRunStatus.BLOCKED,
                content_basis=basis,
                sample_count=0,
                records_seen=0,
                coverage=AnalysisCoverage.UNAVAILABLE,
                limitations=[AnalysisLimitation.YOUTUBE_POLICY_NOT_VERIFIED],
            ),
        )

    @staticmethod
    def _youtube_engagement_unavailable(
        subject_index: int, subject, records_seen: int,
        source_status: SourceOutcomeStatus = SourceOutcomeStatus.UNAVAILABLE,
    ) -> YouTubeEngagementResult:
        unavailable_metric = lambda unit: YouTubeEngagementMetricValue(
            value=None, unit=unit, availability=EngagementMetricAvailability.UNAVAILABLE,
            reason=EngagementMetricUnavailableReason.NO_VIDEO_RECORDS,
        )
        return YouTubeEngagementResult(
            metadata=AnalysisResultMetadata(
                subject_index=subject_index,
                subject_name=subject.name,
                status=AnalysisRunStatus.UNAVAILABLE,
                content_basis=ContentBasis.YOUTUBE_VIDEO_STATISTICS,
                sample_count=0,
                records_seen=records_seen,
                coverage=AnalysisCoverage.UNAVAILABLE,
                limitations=[
                    AnalysisLimitation.METRICS_NOT_PROVIDED_BY_SOURCE,
                    AnalysisLimitation.MISSING_SOURCE_METADATA,
                ],
            ),
            source_status=source_status,
            videos=[],
            overall_metrics=YouTubeEngagementMetrics(
                views=unavailable_metric("count"),
                likes=unavailable_metric("count"),
                total_video_comments=unavailable_metric("count"),
                total_interactions=unavailable_metric("count"),
                engagement_rate_percent=unavailable_metric("percent"),
                collected_comments=unavailable_metric("count"),
            ),
            videos_with_views=0,
            videos_with_likes=0,
            videos_with_comments=0,
            mean_views=None,
            mean_likes=None,
            mean_comments=None,
            mean_likes_per_100_views=None,
            mean_comments_per_100_views=None,
            mean_interactions_per_100_views=None,
            videos_with_like_rate=0,
            videos_with_comment_rate=0,
            videos_with_interaction_rate=0,
        )

    @staticmethod
    def _youtube_engagement_failure(subject_index: int, subject, records_seen: int) -> YouTubeEngagementResult:
        return YouTubeEngagementResult(
            metadata=AnalysisResultMetadata(
                subject_index=subject_index,
                subject_name=subject.name,
                status=AnalysisRunStatus.FAILED,
                content_basis=ContentBasis.YOUTUBE_VIDEO_STATISTICS,
                sample_count=0,
                records_seen=records_seen,
                coverage=AnalysisCoverage.UNAVAILABLE,
                limitations=[AnalysisLimitation.MISSING_SOURCE_METADATA],
            ),
            videos=[],
            videos_with_views=0,
            videos_with_likes=0,
            videos_with_comments=0,
            mean_views=None,
            mean_likes=None,
            mean_comments=None,
            mean_likes_per_100_views=None,
            mean_comments_per_100_views=None,
            mean_interactions_per_100_views=None,
            videos_with_like_rate=0,
            videos_with_comment_rate=0,
            videos_with_interaction_rate=0,
        )

    @staticmethod
    def _youtube_trend_failure(subject_index: int, subject, records_seen: int) -> YouTubeTrendResult:
        return YouTubeTrendResult(
            metadata=AnalysisResultMetadata(
                subject_index=subject_index,
                subject_name=subject.name,
                status=AnalysisRunStatus.FAILED,
                content_basis=ContentBasis.YOUTUBE_COMMENT_AND_VIDEO_STATISTICS,
                sample_count=0,
                records_seen=records_seen,
                coverage=AnalysisCoverage.UNAVAILABLE,
                limitations=[AnalysisLimitation.HISTORICAL_WINDOW_UNAVAILABLE],
            ),
            granularity=None,
            series=[],
        )

    @staticmethod
    @staticmethod
    def _youtube_unavailable_result(request, analysis: AnalysisKind):
        metadata = AnalysisResultMetadata(
            subject_index=request.scope.subject_index,
            subject_name=request.scope.subject_name,
            status=AnalysisRunStatus.UNAVAILABLE,
            content_basis=ContentBasis.YOUTUBE_COMMENT,
            sample_count=0,
            records_seen=len(request.samples) + sum(item.count for item in request.preexcluded),
            coverage=AnalysisCoverage.UNAVAILABLE,
            limitations=[AnalysisLimitation.SAMPLED_DATA_NOT_POPULATION],
        )
        if analysis == AnalysisKind.SENTIMENT:
            return YouTubeSentimentResult(metadata=metadata, distribution=None, exclusions=request.preexcluded)
        if analysis == AnalysisKind.MULTILINGUAL_SENTIMENT:
            return YouTubeIndicSentimentResult(metadata=metadata, distribution=None, exclusions=request.preexcluded)
        if analysis == AnalysisKind.TOPIC:
            return YouTubeTopicResult(metadata=metadata, topics=[])
        return YouTubeAspectSentimentResult(metadata=metadata, aspects=[])

    @staticmethod
    def _youtube_analysis_failure(subject_index: int, subject, analysis: AnalysisKind):
        metadata = AnalysisResultMetadata(
            subject_index=subject_index,
            subject_name=subject.name,
            status=AnalysisRunStatus.FAILED,
            content_basis=ContentBasis.YOUTUBE_COMMENT,
            sample_count=0,
            records_seen=0,
            coverage=AnalysisCoverage.UNAVAILABLE,
            limitations=[AnalysisLimitation.LANGUAGE_OR_MODEL_LIMITATIONS],
        )
        if analysis == AnalysisKind.SENTIMENT:
            return YouTubeSentimentResult(metadata=metadata, distribution=None)
        if analysis == AnalysisKind.MULTILINGUAL_SENTIMENT:
            return YouTubeIndicSentimentResult(metadata=metadata, distribution=None, diagnostic_code="analysis_failed")
        if analysis == AnalysisKind.TOPIC:
            return YouTubeTopicResult(metadata=metadata, topics=[])
        return YouTubeAspectSentimentResult(metadata=metadata, aspects=[])

    @staticmethod
    def _mark_youtube_source_partial(result):
        if result.metadata.status not in (AnalysisRunStatus.SUCCESS, AnalysisRunStatus.PARTIAL):
            return result
        limitations = set(result.metadata.limitations)
        limitations.add(AnalysisLimitation.SOURCE_COVERAGE_INCOMPLETE)
        metadata = AnalysisResultMetadata.model_validate({
            **result.metadata.model_dump(),
            "status": AnalysisRunStatus.PARTIAL,
            "coverage": AnalysisCoverage.PARTIAL,
            "limitations": sorted(limitations, key=lambda item: item.value),
        })
        return type(result).model_validate({**result.model_dump(), "metadata": metadata})
