"""Claim and process jobs with short database transactions."""

import logging
import re
import traceback
from dataclasses import replace
from threading import Event, Thread
from time import perf_counter
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.exc import OperationalError

from app.core.config import Settings
from app.collections.youtube_quota import DatabaseYouTubeQuotaBudget
from app.analysis.contracts import (
    YouTubeDerivedMetricsPolicyGate,
    YouTubeExternalApprovalEvidence,
    YouTubePolicyUse,
    YouTubeSentimentResult,
    YouTubeTopicResult,
    YouTubeAspectSentimentResult,
    YouTubeEngagementResult,
    YouTubeTrendResult,
)
from app.repositories.analysis_jobs import AnalysisJobRepository
from app.worker.processor import AnalysisProcessor, CollectionAnalysisProcessor
from app.schemas.analysis_results import AnalysisJobResult

logger = logging.getLogger(__name__)


def _safe_exception_traceback(exception: Exception) -> str:
    """Format complete stack frames while excluding source text and private messages."""
    parts: list[str] = []
    seen: set[int] = set()

    def append_trace(current: BaseException) -> None:
        if id(current) in seen:
            return
        seen.add(id(current))
        chained = current.__cause__ or (current.__context__ if not current.__suppress_context__ else None)
        if chained is not None:
            append_trace(chained)
            parts.append("The above exception was the direct cause of the following exception:\n\n")
        parts.append("Traceback (most recent call last):\n")
        if current.__traceback__ is not None:
            for frame in traceback.extract_tb(current.__traceback__):
                parts.append(f'  File "{frame.filename}", line {frame.lineno}, in {frame.name}\n')
        if isinstance(current, OperationalError) and current.statement is None:
            message = str(current.orig)
        else:
            message = "[message redacted]"
        parts.append(f"{type(current).__name__}: {message}\n")

    append_trace(exception)
    formatted = "".join(parts)
    formatted = re.sub(r"(?i)(://[^:/@\s]+:)[^@/\s]+@", r"\1[REDACTED]@", formatted)
    formatted = re.sub(
        r"(?i)(\b(?:password|passwd|api[_-]?key|access[_-]?token|secret)\s*[=:]\s*)[^\s&,;]+",
        r"\1[REDACTED]", formatted,
    )
    if not isinstance(exception, OperationalError):
        formatted = re.sub(
            r"(?m)^((?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*(?:Error|Exception|Failure))(?::.*)?$",
            r"\1: [message redacted]", formatted,
        )
    return formatted


class AnalysisWorker:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        settings: Settings,
        processor: AnalysisProcessor | None = None,
        *,
        youtube_policy_gate: YouTubeDerivedMetricsPolicyGate | None = None,
        youtube_approval_evidence: YouTubeExternalApprovalEvidence | None = None,
    ) -> None:
        self.sessions = sessions
        self.settings = settings
        self.youtube_policy_gate = youtube_policy_gate or YouTubeDerivedMetricsPolicyGate(
            client_id=settings.youtube_api_client_id,
            project_id=settings.youtube_api_project_id,
        )
        self.youtube_approval_evidence = youtube_approval_evidence
        self.processor = processor or CollectionAnalysisProcessor(
            settings,
            youtube_policy_gate=self.youtube_policy_gate,
            youtube_approval_evidence=youtube_approval_evidence,
            youtube_quota_budget=DatabaseYouTubeQuotaBudget(sessions),
        )

    def process_one(self) -> bool:
        """Process at most one job; return whether a job was claimed."""
        claim_started = perf_counter()
        with self.sessions() as session:
            repository = AnalysisJobRepository(session)
            repository.recover_stale(
                self.settings.analysis_job_max_attempts,
                self.settings.analysis_job_stale_after_seconds,
            )
            job = repository.claim_next()
        logger.info(
            "analysis_stage_timing stage=worker.claim duration_ms=%.2f claimed=%s",
            (perf_counter() - claim_started) * 1000, job is not None,
        )
        if job is None:
            return False
        if job.queue_wait_ms is not None:
            logger.info("analysis_stage_timing stage=worker.queue_wait duration_ms=%.2f", job.queue_wait_ms)

        heartbeat_stop = Event()
        lease_lost = Event()
        heartbeat_thread = Thread(
            target=self._heartbeat_while_processing,
            args=(job.id, job.lease_token, heartbeat_stop, lease_lost),
            name=f"analysis-heartbeat-{job.id}",
            daemon=True,
        )
        heartbeat_thread.start()
        processing_failed = False
        result_data = None
        try:
            result_data = self.processor.process(replace(job, lease_lost=lease_lost))
            validated_result = AnalysisJobResult.model_validate(result_data)
            self._verify_youtube_result_persistence(validated_result)
            result_data = validated_result.model_dump(mode="json")
        except Exception as exc:
            logger.error(
                "Analysis job processing failed; applying retry policy. exception_type=%s traceback=%s",
                type(exc).__name__, _safe_exception_traceback(exc),
            )
            processing_failed = True
        finally:
            self._stop_heartbeat(heartbeat_stop, heartbeat_thread, lease_lost)

        if lease_lost.is_set():
            logger.warning("Analysis job lease is no longer valid; result was discarded.")
            return True

        if processing_failed:
            with self.sessions() as session:
                AnalysisJobRepository(session).record_failure(
                    job.id,
                    job.lease_token,
                    self.settings.analysis_job_max_attempts,
                    self.settings.analysis_job_stale_after_seconds,
                )
            return True

        persistence_started = perf_counter()
        with self.sessions() as session:
            AnalysisJobRepository(session).complete(
                job.id,
                job.lease_token,
                self.settings.analysis_job_stale_after_seconds,
                result_data,
            )
        logger.info(
            "analysis_stage_timing stage=worker.persist duration_ms=%.2f",
            (perf_counter() - persistence_started) * 1000,
        )
        return True

    def _verify_youtube_result_persistence(self, result: AnalysisJobResult) -> None:
        uses = set()
        for item in result.analysis_results:
            if isinstance(item, YouTubeSentimentResult):
                uses.add(YouTubePolicyUse.SENTIMENT)
            elif isinstance(item, YouTubeTopicResult):
                uses.add(YouTubePolicyUse.TOPIC)
            elif isinstance(item, YouTubeAspectSentimentResult):
                uses.add(YouTubePolicyUse.ASPECT_SENTIMENT)
            elif isinstance(item, YouTubeEngagementResult):
                uses.add(YouTubePolicyUse.ENGAGEMENT_DERIVATION)
            elif isinstance(item, YouTubeTrendResult):
                uses.add(YouTubePolicyUse.TREND)
                metrics = {series.metric for series in item.series}
                if any(metric.startswith("sentiment_") for metric in metrics):
                    uses.add(YouTubePolicyUse.SENTIMENT)
                if "topic_comment_count" in metrics:
                    uses.add(YouTubePolicyUse.TOPIC)
                if any(metric in {
                    "mean_views", "mean_likes_per_100_views", "mean_comments_per_100_views",
                    "mean_interactions_per_100_views",
                } for metric in metrics):
                    uses.add(YouTubePolicyUse.ENGAGEMENT_DERIVATION)
        if any(summary.source.value == "youtube" for summary in result.analysis_summaries):
            uses.add(YouTubePolicyUse.SENTIMENT)
        if result.source_comparisons:
            uses.add(YouTubePolicyUse.CROSS_CHANNEL_AGGREGATION)
        for comparison in result.source_comparisons:
            for metric in comparison.source_metrics:
                if metric.source.value != "youtube" or (metric.value is None and not metric.points):
                    continue
                if metric.analysis.value == "sentiment_analysis":
                    uses.add(YouTubePolicyUse.SENTIMENT)
                elif metric.analysis.value == "topic_analysis":
                    uses.add(YouTubePolicyUse.TOPIC)
                elif metric.analysis.value == "aspect_based_sentiment":
                    uses.add(YouTubePolicyUse.ASPECT_SENTIMENT)
                elif metric.analysis.value == "engagement_analysis":
                    uses.add(YouTubePolicyUse.ENGAGEMENT_DERIVATION)
                elif metric.analysis.value == "trend_analysis":
                    uses.add(YouTubePolicyUse.TREND)
                    if metric.comparison_key and metric.comparison_key.value.startswith("sentiment_"):
                        uses.add(YouTubePolicyUse.SENTIMENT)
                    if metric.comparison_key and metric.comparison_key.value == "topic_category_share":
                        uses.add(YouTubePolicyUse.TOPIC)
        if not uses:
            return
        comment_uses = {
            YouTubePolicyUse.SENTIMENT,
            YouTubePolicyUse.TOPIC,
            YouTubePolicyUse.ASPECT_SENTIMENT,
        }
        if uses & comment_uses:
            self.youtube_policy_gate.require_comment_collection(self.youtube_approval_evidence)
        for use in uses:
            self.youtube_policy_gate.require_analysis(
                use, self.youtube_approval_evidence, cross_channel=True
            )

    def _stop_heartbeat(
        self, stop_event: Event, thread: Thread, lease_lost: Event
    ) -> None:
        stop_event.set()
        thread.join(timeout=self.settings.analysis_job_heartbeat_shutdown_timeout_seconds)
        if thread.is_alive():
            lease_lost.set()
            logger.warning("Analysis job heartbeat thread did not stop within the shutdown limit.")

    def _heartbeat_while_processing(
        self, job_id: UUID, lease_token: str, stop_event: Event, lease_lost: Event
    ) -> None:
        while not stop_event.wait(self.settings.analysis_job_heartbeat_interval_seconds):
            try:
                # Every heartbeat owns and closes its own session in this thread.
                with self.sessions() as session:
                    renewed = AnalysisJobRepository(session).heartbeat(
                        job_id,
                        lease_token,
                        self.settings.analysis_job_stale_after_seconds,
                    )
            except Exception as exc:
                logger.error(
                    "Analysis job heartbeat failed; lease validity is unknown. exception_type=%s traceback=%s",
                    type(exc).__name__, _safe_exception_traceback(exc),
                )
                lease_lost.set()
                return
            if not renewed:
                logger.warning("Analysis job lease expired or was reclaimed.")
                lease_lost.set()
                return

    def run_forever(self, stop_event: Event) -> None:
        """Poll until asked to stop; wait between idle/error cycles."""
        while not stop_event.is_set():
            try:
                did_work = self.process_one()
            except Exception as exc:
                logger.error(
                    "Worker cycle failed; retrying after the poll interval. exception_type=%s traceback=%s",
                    type(exc).__name__, _safe_exception_traceback(exc),
                )
                did_work = False
            if not did_work:
                stop_event.wait(self.settings.worker_poll_interval_seconds)
