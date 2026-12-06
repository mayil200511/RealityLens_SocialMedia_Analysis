"""Temporary YouTube public video metadata collection via the Data API v3."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import re
from threading import Event
from time import sleep
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from pydantic import SecretStr, ValidationError

from app.collections.contracts import (
    CollectionSource,
    SafeSourceErrorCode,
    SourceOutcome,
    SourceOutcomeStatus,
    YouTubeSamplingLimits,
    YouTubeCommentRecord,
    YouTubeVideoRecord,
)
from app.analysis.contracts import (
    YouTubeDerivedMetricsPolicyGate,
    YouTubeExternalApprovalEvidence,
    YouTubePolicyUse,
)
from app.core.config import Settings
from app.collections.preprocessing import CollectionCancelled
from app.collections.youtube_quota import (
    FailClosedYouTubeQuotaBudget,
    YouTubeCommentPageBudget,
    YouTubeQuotaBudget,
    YouTubeQuotaBudgetUnavailable,
)
from app.collections.youtube_public_policy import YouTubePublicDataPolicy
from app.schemas.analyses import ConfirmedAnalysisConfiguration, ConfirmedOptionalAnalysis

API_BASE = "https://www.googleapis.com/youtube/v3"
logger = logging.getLogger(__name__)
_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class YouTubeRequestError(Exception):
    """Transport failure carrying only an allowlisted public error code."""

    def __init__(self, code: SafeSourceErrorCode) -> None:
        self.code = code
        super().__init__(code.value)


class YouTubeTransport(Protocol):
    def get_json(self, path: str, params: dict[str, str], api_key: SecretStr,
                 timeout: float, max_bytes: int) -> dict[str, Any]: ...


def _map_http_error(status: int, body: bytes) -> SafeSourceErrorCode:
    reason = ""
    try:
        payload = json.loads(body)
        reason = str(payload.get("error", {}).get("errors", [{}])[0].get("reason", ""))
    except (ValueError, AttributeError, IndexError, TypeError):
        pass
    if reason in {"keyInvalid", "ipRefererBlocked", "accessNotConfigured"}:
        return SafeSourceErrorCode.INVALID_API_KEY
    if reason in {"quotaExceeded", "dailyLimitExceeded", "dailyLimitExceededUnreg"}:
        return SafeSourceErrorCode.QUOTA_EXHAUSTED
    if reason == "commentsDisabled":
        return SafeSourceErrorCode.COMMENTS_DISABLED
    if reason == "videoNotFound":
        return SafeSourceErrorCode.CONTENT_UNAVAILABLE
    if status == 429:
        return SafeSourceErrorCode.RATE_LIMITED
    if status >= 500:
        return SafeSourceErrorCode.NETWORK_ERROR
    return SafeSourceErrorCode.INVALID_RESPONSE


def _read_bounded(stream: Any, limit: int) -> bytes:
    """Read the entire body up to cap+1 bytes, including chunked responses."""
    chunks: list[bytes] = []
    remaining = limit + 1
    while remaining:
        chunk = stream.read(min(64 * 1024, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class UrllibYouTubeTransport:
    """Small bounded HTTPS transport; endpoint hosts are fixed by this module."""

    def get_json(self, path: str, params: dict[str, str], api_key: SecretStr,
                 timeout: float, max_bytes: int) -> dict[str, Any]:
        query = urlencode({**params, "key": api_key.get_secret_value()})
        request_url = f"{API_BASE}/{path}?{query}"
        if len(request_url) > 16_384:
            raise YouTubeRequestError(SafeSourceErrorCode.POLICY_BLOCKED)
        request = Request(request_url, headers={"Accept": "application/json"})
        try:
            with urlopen(request, timeout=timeout) as response:
                body = _read_bounded(response, max_bytes)
        except HTTPError as exc:
            try:
                body = _read_bounded(exc, max_bytes)
            except Exception:
                body = b""
            if len(body) > max_bytes:
                raise YouTubeRequestError(SafeSourceErrorCode.RESPONSE_TOO_LARGE) from None
            raise YouTubeRequestError(_map_http_error(exc.code, body)) from None
        except TimeoutError:
            raise YouTubeRequestError(SafeSourceErrorCode.TIMEOUT) from None
        except URLError as exc:
            if isinstance(exc.reason, (TimeoutError,)):
                raise YouTubeRequestError(SafeSourceErrorCode.TIMEOUT) from None
            raise YouTubeRequestError(SafeSourceErrorCode.NETWORK_ERROR) from None
        except OSError:
            raise YouTubeRequestError(SafeSourceErrorCode.NETWORK_ERROR) from None
        if len(body) > max_bytes:
            raise YouTubeRequestError(SafeSourceErrorCode.RESPONSE_TOO_LARGE)
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            raise YouTubeRequestError(SafeSourceErrorCode.INVALID_RESPONSE) from None
        if not isinstance(payload, dict):
            raise YouTubeRequestError(SafeSourceErrorCode.INVALID_RESPONSE)
        return payload


def _utc_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def _count(value: Any) -> int | None:
    if value is None:
        return None
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result >= 0 else None


class YouTubeVideoMetadataCollector:
    """Collect at most five public video metadata records; records remain in memory."""

    def __init__(
        self,
        settings: Settings,
        transport: YouTubeTransport | None = None,
        *,
        policy_gate: YouTubeDerivedMetricsPolicyGate | None = None,
        approval_evidence: YouTubeExternalApprovalEvidence | None = None,
        quota_budget: YouTubeQuotaBudget | None = None,
        sleeper=sleep,
    ) -> None:
        self._settings = settings
        self._transport = transport or UrllibYouTubeTransport()
        self._policy_gate = policy_gate or YouTubeDerivedMetricsPolicyGate(
            client_id=settings.youtube_api_client_id,
            project_id=settings.youtube_api_project_id,
        )
        self._approval_evidence = approval_evidence
        self._quota_budget = quota_budget or FailClosedYouTubeQuotaBudget()
        self._public_data_policy = YouTubePublicDataPolicy()
        self._sleeper = sleeper

    def fetch_comment_page(
        self, video_id: str, page_token: str | None = None, *, max_results: int = 100,
        cancel_event: Event | None = None,
        page_budget: YouTubeCommentPageBudget | None = None,
    ) -> dict[str, Any]:
        """Fetch one temporary comment page after the selected policy authorizes it."""
        if cancel_event is not None and cancel_event.is_set():
            raise CollectionCancelled("Worker lease lost before YouTube comment request.")
        if not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id):
            raise YouTubeRequestError(SafeSourceErrorCode.INVALID_RESPONSE)
        if not 1 <= max_results <= 100:
            raise YouTubeRequestError(SafeSourceErrorCode.POLICY_BLOCKED)
        params = {
            "part": "snippet", "videoId": video_id, "maxResults": str(max_results),
            "textFormat": "plainText", "moderationStatus": "published",
        }
        if page_token:
            params["pageToken"] = page_token
        return self._request_json(
            "commentThreads", params, cancel_event=cancel_event,
            page_budget=page_budget, page_video_id=video_id,
        )

    def collect(self, configuration_snapshot: dict[str, Any]) -> SourceOutcome[YouTubeVideoRecord | YouTubeCommentRecord]:
        return self.collect_cancellable(configuration_snapshot)

    def collect_cancellable(
        self, configuration_snapshot: dict[str, Any], *, cancel_event: Event | None = None,
        page_budget: YouTubeCommentPageBudget | None = None,
    ) -> SourceOutcome[YouTubeVideoRecord | YouTubeCommentRecord]:
        try:
            config = ConfirmedAnalysisConfiguration.model_validate(configuration_snapshot)
            sampling = config.youtube_sampling
            YouTubeSamplingLimits().validate(
                videos=sampling.max_relevant_videos,
                comments_per_video=sampling.comments_per_video,
                total_comments=sampling.max_target_comments,
                subjects=len(config.interpretation.subjects),
            )
        except (ValidationError, ValueError, TypeError):
            return self._outcome(SourceOutcomeStatus.FAILED, SafeSourceErrorCode.POLICY_BLOCKED)
        if page_budget is None:
            page_budget = YouTubeCommentPageBudget(
                self._settings.youtube_comment_max_pages_per_video,
                self._settings.youtube_comment_max_pages_per_job,
            )

        candidates_by_subject: list[list[tuple[str, dict[str, Any]]]] = []
        search_errors: list[SafeSourceErrorCode] = []
        malformed = False
        quota_exhausted = False
        for subject_index, subject in enumerate(config.interpretation.subjects):
            if cancel_event is not None and cancel_event.is_set():
                raise CollectionCancelled("Worker lease lost before subject YouTube search.")
            if quota_exhausted:
                candidates_by_subject.append([])
                continue
            query_context = config.interpretation.original_query
            for other_index, other in enumerate(config.interpretation.subjects):
                if other_index == subject_index:
                    continue
                for excluded in (other.name, other.context):
                    if excluded:
                        query_context = re.sub(re.escape(excluded), " ", query_context, flags=re.IGNORECASE)
            query = " ".join(part for part in (
                query_context, subject.name, subject.context or ""
            ) if part).strip()
            try:
                search = self._request_json(
                    "search", {
                        "part": "snippet", "type": "video",
                        "maxResults": "50",
                        "order": "relevance", "q": query,
                    },
                    cancel_event=cancel_event,
                )
            except YouTubeRequestError as exc:
                search_errors.append(exc.code)
                quota_exhausted = exc.code == SafeSourceErrorCode.QUOTA_EXHAUSTED
                candidates_by_subject.append([])
                continue
            except CollectionCancelled:
                raise
            except Exception:
                search_errors.append(SafeSourceErrorCode.UNKNOWN_SOURCE_ERROR)
                candidates_by_subject.append([])
                continue
            items = search.get("items")
            if not isinstance(items, list):
                logger.warning("youtube_response_validation_failed operation=video_search reason=items_missing_or_not_list received=0 accepted=0 rejected=0")
                search_errors.append(SafeSourceErrorCode.INVALID_RESPONSE)
                candidates_by_subject.append([])
                continue
            subject_candidates: list[tuple[str, dict[str, Any]]] = []
            seen_subject: set[str] = set()
            for item in items:
                video_id = item.get("id", {}).get("videoId") if isinstance(item, dict) and isinstance(item.get("id"), dict) else None
                snippet = item.get("snippet") if isinstance(item, dict) else None
                if not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id) or not isinstance(snippet, dict):
                    malformed = True
                    continue
                if video_id not in seen_subject:
                    subject_candidates.append((video_id, {
                        key: snippet.get(key)
                        for key in ("title", "description", "publishedAt")
                        if isinstance(snippet.get(key), str)
                    }))
                    seen_subject.add(video_id)
                if len(subject_candidates) >= 50:
                    break
            candidates_by_subject.append(subject_candidates)
            logger.info(
                "youtube_records operation=video_search received=%d accepted=%d rejected=%d",
                len(items), len(subject_candidates), max(0, len(items) - len(subject_candidates)),
            )

        # Round-robin by subject so a high-result query cannot consume the job
        # cap before later subjects have received their configured share.
        candidates: list[tuple[str, dict[str, Any]]] = []
        subject_by_video: dict[str, int] = {}
        seen: set[str] = set()
        selected_by_subject = [0] * len(candidates_by_subject)
        positions = [0] * len(candidates_by_subject)
        advanced = True
        while advanced:
            advanced = False
            for subject_index, values in enumerate(candidates_by_subject):
                if selected_by_subject[subject_index] >= sampling.max_relevant_videos:
                    continue
                while positions[subject_index] < len(values):
                    video_id, snippet = values[positions[subject_index]]
                    positions[subject_index] += 1
                    if video_id in seen:
                        continue
                    candidates.append((video_id, snippet))
                    subject_by_video[video_id] = subject_index
                    seen.add(video_id)
                    selected_by_subject[subject_index] += 1
                    advanced = True
                    break
        if not candidates:
            if search_errors:
                codes = tuple(dict.fromkeys(search_errors))
                return self._outcome(SourceOutcomeStatus.FAILED, codes[0])
            return self._outcome(
                SourceOutcomeStatus.PARTIAL if malformed else SourceOutcomeStatus.SUCCESS,
                SafeSourceErrorCode.INVALID_RESPONSE if malformed else None,
            )
        search_partial_code = (
            search_errors[0] if search_errors
            else SafeSourceErrorCode.INVALID_RESPONSE if malformed else None
        )

        try:
            if cancel_event is not None and cancel_event.is_set():
                raise CollectionCancelled("Worker lease lost before YouTube details request.")
            details = self._request_json(
                "videos", {"part": "snippet,statistics", "id": ",".join(video_id for video_id, _ in candidates)},
                cancel_event=cancel_event,
            )
        except YouTubeRequestError as exc:
            return self._add_comments(self._build_records(candidates, {}, partial_code=exc.code), config, cancel_event, subject_by_video, page_budget)
        except CollectionCancelled:
            raise
        except Exception:
            return self._add_comments(self._build_records(candidates, {}, partial_code=SafeSourceErrorCode.UNKNOWN_SOURCE_ERROR), config, cancel_event, subject_by_video, page_budget)
        detail_items = details.get("items")
        if not isinstance(detail_items, list):
            logger.warning("youtube_response_validation_failed operation=video_details reason=items_missing_or_not_list received=0 accepted=0 rejected=0")
            return self._add_comments(self._build_records(candidates, {}, partial_code=SafeSourceErrorCode.INVALID_RESPONSE), config, cancel_event, subject_by_video, page_budget)
        detail_by_id = {item.get("id"): item for item in detail_items if isinstance(item, dict) and isinstance(item.get("id"), str)}
        metadata_outcome = self._build_records(candidates, detail_by_id, partial_code=search_partial_code)
        return self._add_comments(metadata_outcome, config, cancel_event, subject_by_video, page_budget)

    def _add_comments(self, metadata_outcome, config, cancel_event, subject_by_video, page_budget):
        comment_analysis_selected = (
            config.analyses.sentiment_enabled
            or ConfirmedOptionalAnalysis.TOPIC_ANALYSIS in config.analyses.optional_analyses
            or ConfirmedOptionalAnalysis.ASPECT_BASED_SENTIMENT in config.analyses.optional_analyses
            or ConfirmedOptionalAnalysis.MULTILINGUAL_SENTIMENT_ANALYSIS in config.analyses.optional_analyses
        )
        if not comment_analysis_selected:
            return metadata_outcome
        if not metadata_outcome.records:
            return metadata_outcome
        if not self._settings.youtube_public_data_enabled and not self._policy_gate.is_authorized(
            YouTubePolicyUse.COMMENT_COLLECTION, self._approval_evidence
        ):
            return SourceOutcome(
                CollectionSource.YOUTUBE, SourceOutcomeStatus.PARTIAL,
                metadata_outcome.records,
                tuple(dict.fromkeys((*metadata_outcome.error_codes, SafeSourceErrorCode.POLICY_BLOCKED))),
            )
        comments, comment_errors = self._collect_comments(
            metadata_outcome.records,
            config.youtube_sampling.comments_per_video,
            config.youtube_sampling.max_target_comments,
            cancel_event,
            subject_by_video,
            page_budget,
        )
        errors = tuple(dict.fromkeys((*metadata_outcome.error_codes, *comment_errors)))
        status = SourceOutcomeStatus.PARTIAL if errors else metadata_outcome.status
        return SourceOutcome(
            CollectionSource.YOUTUBE, status,
            (*metadata_outcome.records, *comments), errors,
        )

    def _collect_comments(self, videos, per_video_limit, total_limit, cancel_event, subject_by_video, page_budget):
        comments: list[YouTubeCommentRecord] = []
        errors: list[SafeSourceErrorCode] = []
        retrieved_at = datetime.now(timezone.utc)
        quota_exhausted = False
        page_budget_exhausted = False
        videos_by_subject: dict[int, list[YouTubeVideoRecord]] = {}
        for video in videos:
            subject_index = subject_by_video.get(video.video_id, 0)
            videos_by_subject.setdefault(subject_index, []).append(video)
        active_subjects = sorted(videos_by_subject)
        subject_base, subject_remainder = divmod(total_limit, max(1, len(active_subjects)))
        subject_budgets: dict[int, int] = {}
        for subject_position, subject_index in enumerate(active_subjects):
            subject_budgets[subject_index] = subject_base + (1 if subject_position < subject_remainder else 0)

        # Subject budgets are equal (within one record); the existing
        # per-video cap still applies inside each subject's share.
        ordered_videos = [video for subject_index in active_subjects for video in videos_by_subject[subject_index]]
        page_budget.register_videos([video.video_id for video in ordered_videos])
        for video in ordered_videos:
            if cancel_event is not None and cancel_event.is_set():
                raise CollectionCancelled("Worker lease lost before next YouTube video.")
            if quota_exhausted or page_budget_exhausted or len(comments) >= total_limit:
                break
            video_count = 0
            subject_index = subject_by_video.get(video.video_id, 0)
            video_limit = min(per_video_limit, subject_budgets.get(subject_index, 0))
            page_token = None
            while video_count < video_limit and len(comments) < total_limit:
                if cancel_event is not None and cancel_event.is_set():
                    raise CollectionCancelled("Worker lease lost before next YouTube comment page.")
                page_size = min(100, video_limit - video_count, total_limit - len(comments))
                try:
                    page = self._fetch_comment_page_with_retry(
                        video.video_id, page_token, page_size, cancel_event, page_budget
                    )
                except CollectionCancelled:
                    raise
                except YouTubeRequestError as exc:
                    if exc.code == SafeSourceErrorCode.QUOTA_EXHAUSTED:
                        quota_exhausted = True
                    errors.append(exc.code)
                    if exc.code == SafeSourceErrorCode.PAGINATION_LIMIT_REACHED:
                        page_budget_exhausted = page_budget.job_exhausted()
                    break
                except PermissionError:
                    errors.append(SafeSourceErrorCode.POLICY_BLOCKED)
                    break
                except Exception:
                    errors.append(SafeSourceErrorCode.UNKNOWN_SOURCE_ERROR)
                    break
                items = page.get("items")
                if not isinstance(items, list):
                    logger.warning("youtube_response_validation_failed operation=comments reason=items_missing_or_not_list received=0 accepted=0 rejected=0")
                    errors.append(SafeSourceErrorCode.INVALID_RESPONSE)
                    break
                malformed = False
                accepted = 0
                rejection_counts: dict[str, int] = {}
                for item in items:
                    record = self._comment_record(item, video.video_id, retrieved_at)
                    if record is None:
                        malformed = True
                        reason = self._comment_rejection_reason(item)
                        rejection_counts[reason] = rejection_counts.get(reason, 0) + 1
                        continue
                    comments.append(record)
                    accepted += 1
                    video_count += 1
                    subject_budgets[subject_index] -= 1
                    if video_count >= video_limit or len(comments) >= total_limit:
                        break
                if malformed:
                    logger.warning("youtube_response_validation_failed operation=comments reason=invalid_comment_record received=%d accepted=%d rejected=%d rejection_reasons=%s",
                                   len(items), accepted, len(items) - accepted,
                                   ",".join(f"{key}:{rejection_counts[key]}" for key in sorted(rejection_counts)))
                    errors.append(SafeSourceErrorCode.INVALID_RESPONSE)
                else:
                    logger.info("youtube_records operation=comments received=%d accepted=%d rejected=0", len(items), accepted)
                next_token = page.get("nextPageToken")
                if not isinstance(next_token, str) or not next_token or next_token == page_token:
                    break
                if page_budget.job_exhausted() or page_budget.video_exhausted(video.video_id):
                    errors.append(SafeSourceErrorCode.PAGINATION_LIMIT_REACHED)
                    page_budget_exhausted = page_budget.job_exhausted()
                    break
                page_token = next_token
        return comments, errors

    def _fetch_comment_page_with_retry(self, video_id, page_token, max_results, cancel_event, page_budget):
        retries = self._settings.collection_max_source_retries
        for attempt in range(retries + 1):
            try:
                return self.fetch_comment_page(
                    video_id, page_token, max_results=max_results, cancel_event=cancel_event,
                    page_budget=page_budget,
                )
            except CollectionCancelled:
                raise
            except YouTubeRequestError as exc:
                retryable = exc.code in {
                    SafeSourceErrorCode.TIMEOUT, SafeSourceErrorCode.NETWORK_ERROR,
                    SafeSourceErrorCode.RATE_LIMITED, SafeSourceErrorCode.UNKNOWN_SOURCE_ERROR,
                }
                if not retryable or attempt >= retries:
                    raise
                delay = self._settings.collection_retry_backoff_seconds * (2 ** attempt)
                if cancel_event is not None:
                    if cancel_event.wait(delay):
                        raise CollectionCancelled("Worker lease lost during YouTube retry backoff.") from None
                elif delay:
                    self._sleeper(delay)

    def _request_json(self, path: str, params: dict[str, str], *, cancel_event=None,
                      page_budget: YouTubeCommentPageBudget | None = None,
                      page_video_id: str | None = None) -> dict[str, Any]:
        if cancel_event is not None and cancel_event.is_set():
            raise CollectionCancelled("Worker lease lost before YouTube request.")
        if page_budget is not None and page_video_id is not None and not page_budget.can_consume(page_video_id):
            raise YouTubeRequestError(SafeSourceErrorCode.PAGINATION_LIMIT_REACHED)
        try:
            if self._settings.youtube_public_data_enabled:
                # Public mode is an explicit, strict allowlist and does not rely
                # on OAuth client identity or external approval evidence.
                known_public_video_ids = (
                    page_budget.video_ordinals if page_budget is not None else ()
                )
                self._public_data_policy.require_request(
                    path, params, known_public_video_ids=known_public_video_ids
                )
            else:
                # With public mode disabled, preserve the existing verified
                # approval path for these endpoints.
                self._policy_gate.require_api_request(path, self._approval_evidence)
        except PermissionError:
            raise YouTubeRequestError(SafeSourceErrorCode.POLICY_BLOCKED) from None
        project_id = self._settings.youtube_api_project_id
        if not project_id:
            raise YouTubeRequestError(SafeSourceErrorCode.QUOTA_BUDGET_UNAVAILABLE)
        api_key = self._settings.youtube_api_key
        if api_key is None:
            raise YouTubeRequestError(SafeSourceErrorCode.AUTH_REQUIRED)
        bucket = "search" if path == "search" else "other"
        limit = (
            self._settings.youtube_search_daily_request_limit
            if bucket == "search" else self._settings.youtube_other_daily_quota_units_limit
        )
        try:
            if path == "commentThreads" and page_budget is not None and page_video_id is not None and page_budget.job_id:
                reservation = self._quota_budget.reserve_comment_page(
                    project_id, limit, job_id=page_budget.job_id,
                    video_ordinal=page_budget.ordinal(page_video_id),
                    per_job_limit=page_budget.per_job_limit,
                    per_video_limit=page_budget.per_video_limit,
                )
                if reservation in {"job_page_limit", "video_page_limit"}:
                    page_budget.mark_exhausted(page_video_id, reservation)
                    raise YouTubeRequestError(SafeSourceErrorCode.PAGINATION_LIMIT_REACHED)
                reserved = reservation == "reserved"
            else:
                reserved = self._quota_budget.reserve(project_id, bucket, 1, limit)
        except YouTubeQuotaBudgetUnavailable:
            raise YouTubeRequestError(SafeSourceErrorCode.QUOTA_BUDGET_UNAVAILABLE) from None
        if not reserved:
            raise YouTubeRequestError(SafeSourceErrorCode.QUOTA_EXHAUSTED)
        if cancel_event is not None and cancel_event.is_set():
            raise CollectionCancelled("Worker lease lost before YouTube request.")
        if page_budget is not None and page_video_id is not None:
            page_budget.consume(page_video_id)
        try:
            result = self._transport.get_json(
                path, params, api_key, self._settings.youtube_http_timeout_seconds,
                self._settings.youtube_max_response_bytes,
            )
        except YouTubeRequestError as exc:
            if exc.code == SafeSourceErrorCode.QUOTA_EXHAUSTED:
                try:
                    self._quota_budget.mark_exhausted(project_id, bucket, limit)
                except YouTubeQuotaBudgetUnavailable:
                    raise YouTubeRequestError(SafeSourceErrorCode.QUOTA_BUDGET_UNAVAILABLE) from None
            raise
        if cancel_event is not None and cancel_event.is_set():
            raise CollectionCancelled("Worker lease lost during YouTube request.")
        return result

    @staticmethod
    def _comment_rejection_reason(item: Any) -> str:
        """Return an allowlisted shape reason; never include API values or text."""
        if not isinstance(item, dict):
            return "thread_not_object"
        snippet = item.get("snippet")
        if not isinstance(snippet, dict):
            return "thread_snippet_missing_or_invalid"
        top = snippet.get("topLevelComment")
        if not isinstance(top, dict):
            return "top_level_comment_missing_or_invalid"
        comment_snippet = top.get("snippet")
        if not isinstance(comment_snippet, dict):
            return "comment_snippet_missing_or_invalid"
        text = comment_snippet.get("textDisplay")
        if not isinstance(text, str) or not text.strip():
            text = comment_snippet.get("textOriginal")
        if not isinstance(text, str) or not text.strip():
            return "comment_text_missing"
        if not isinstance(top.get("id"), str) or not top.get("id"):
            thread_id = item.get("id")
            if not isinstance(thread_id, str) or not thread_id:
                return "comment_identity_missing"
        return "comment_record_validation_failed"

    @staticmethod
    def _comment_record(item, video_id, retrieved_at):
        if not isinstance(item, dict):
            return None
        thread_id = item.get("id")
        snippet = item.get("snippet")
        top = snippet.get("topLevelComment") if isinstance(snippet, dict) else None
        comment_snippet = top.get("snippet") if isinstance(top, dict) else None
        comment_id = top.get("id") if isinstance(top, dict) else None
        text = None
        if isinstance(comment_snippet, dict):
            # textDisplay is the public display form. Some valid API payloads
            # provide only textOriginal; accept it without retaining author data.
            text = comment_snippet.get("textDisplay")
            if not isinstance(text, str) or not text.strip():
                text = comment_snippet.get("textOriginal")
        if not isinstance(text, str) or not text.strip():
            return None
        if not isinstance(comment_id, str) or not comment_id:
            comment_id = thread_id
        if not isinstance(comment_id, str) or not comment_id:
            return None
        return YouTubeCommentRecord(
            comment_id=comment_id, video_id=video_id, text=text,
            published_at=_utc_datetime(comment_snippet.get("publishedAt")),
            updated_at=_utc_datetime(comment_snippet.get("updatedAt")),
            like_count=_count(comment_snippet.get("likeCount")), retrieved_at=retrieved_at,
        )

    def _build_records(self, candidates: list[tuple[str, dict[str, Any]]], details: dict[str, Any],
                       partial_code: SafeSourceErrorCode | None) -> SourceOutcome[YouTubeVideoRecord]:
        retrieved_at = datetime.now(timezone.utc)
        records: list[YouTubeVideoRecord] = []
        missing = False
        for video_id, search_snippet in candidates:
            detail = details.get(video_id)
            if not isinstance(detail, dict):
                missing = True
                detail = {}
            snippet = detail.get("snippet") if isinstance(detail.get("snippet"), dict) else search_snippet
            statistics = detail.get("statistics") if isinstance(detail.get("statistics"), dict) else {}
            title = snippet.get("title")
            if not isinstance(title, str):
                missing = True
                continue
            description = snippet.get("description")
            if not isinstance(description, str):
                description = None
            published = _utc_datetime(snippet.get("publishedAt"))
            if snippet.get("publishedAt") is not None and published is None:
                missing = True
            records.append(YouTubeVideoRecord(
                video_id=video_id, title=title, description=description, published_at=published,
                view_count=_count(statistics.get("viewCount")), like_count=_count(statistics.get("likeCount")),
                comment_count=_count(statistics.get("commentCount")),
                canonical_url=f"https://www.youtube.com/watch?v={video_id}", retrieved_at=retrieved_at,
            ))
        missing_code = SafeSourceErrorCode.CONTENT_UNAVAILABLE if missing and partial_code is None else None
        codes = tuple(dict.fromkeys(code for code in (partial_code, missing_code) if code is not None))
        status = SourceOutcomeStatus.PARTIAL if codes else SourceOutcomeStatus.SUCCESS
        return SourceOutcome(CollectionSource.YOUTUBE, status, tuple(records), codes)

    @staticmethod
    def _outcome(status: SourceOutcomeStatus, code: SafeSourceErrorCode | None) -> SourceOutcome[YouTubeVideoRecord]:
        return SourceOutcome(CollectionSource.YOUTUBE, status, (), (code,) if code else ())
