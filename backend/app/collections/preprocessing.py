"""Temporary, source-preserving text preprocessing helpers.

Nothing in this module writes data. Prepared text records contain raw source
records and cleaned text and must remain in process memory only.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html.parser import HTMLParser
import re
from enum import StrEnum
import unicodedata
from typing import Any, Iterable
from urllib.parse import urlsplit, urlunsplit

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
from app.schemas.query_understanding import QuerySubject

SourceRecord = YouTubeVideoRecord | YouTubeCommentRecord | NewsRssArticleRecord | WikipediaContextRecord


class CollectionCancelled(RuntimeError):
    """Raised when the worker lease is lost during in-memory preprocessing."""


class RelevanceClass(StrEnum):
    DIRECT = "DIRECT"
    CONTEXTUAL = "CONTEXTUAL"
    UNCERTAIN = "UNCERTAIN"
    IRRELEVANT = "IRRELEVANT"


class _VisibleTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden_depth = 0

    def handle_starttag(self, tag: str, _attrs: list[tuple[str, str | None]]) -> None:
        if tag.casefold() in {"script", "style", "noscript"}:
            self._hidden_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() in {"script", "style", "noscript"} and self._hidden_depth:
            self._hidden_depth -= 1

    def handle_data(self, data: str) -> None:
        if not self._hidden_depth:
            self.parts.append(data)


def clean_text(value: str | None) -> str:
    """Strip markup/control characters and normalize visible text to NFC-like NFKC."""
    if not value:
        return ""
    parser = _VisibleTextParser()
    try:
        parser.feed(value)
        parser.close()
        visible = " ".join(parser.parts)
    except Exception:
        # Plain-text fragments with malformed markup are still useful; remove
        # tags conservatively rather than discarding the entire record.
        visible = re.sub(r"<[^>]{0,1000}>", " ", value)
    normalized = unicodedata.normalize("NFKC", visible)
    normalized = "".join(
        char for char in normalized
        if unicodedata.category(char) not in {"Cc", "Cf", "Cs"} or char in "\n\r\t"
    )
    return " ".join(normalized.split())


def normalize_timestamp(value: datetime | str | None) -> datetime | None:
    """Return an aware UTC timestamp, treating naive timestamps as UTC."""
    if value is None:
        return None
    try:
        parsed = value if isinstance(value, datetime) else None
        if parsed is None and isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            except ValueError:
                parsed = parsedate_to_datetime(value)
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def normalized_text_fingerprint(text: str) -> str:
    canonical = " ".join(clean_text(text).casefold().split())
    return sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class SubjectRelevance:
    subject_index: int
    subject_name: str
    subject_matched: bool
    context_matched: bool
    matched_aspects: tuple[str, ...]
    classification: RelevanceClass = RelevanceClass.DIRECT
    reason: str = "confirmed_subject_match"


@dataclass(frozen=True, slots=True)
class PreprocessingDecision:
    record_type: str
    provider_id: str | None
    video_id: str | None
    relevance: tuple[SubjectRelevance, ...]
    disposition: str
    reason: str


@dataclass(frozen=True, slots=True)
class PreparedTextRecord:
    """Temporary normalized view; `source_record` retains source metadata."""

    source: CollectionSource
    record_type: str
    text: str
    timestamp: datetime | None
    provider_id: str | None
    canonical_url: str | None
    fingerprint: str
    relevance: tuple[SubjectRelevance, ...]
    opinion_eligible: bool
    source_record: SourceRecord
    relevance_decisions: tuple[SubjectRelevance, ...] = ()


@dataclass(frozen=True, slots=True)
class PreprocessingResult:
    records: tuple[PreparedTextRecord, ...]
    dropped_empty: int = 0
    dropped_duplicates: int = 0
    dropped_irrelevant: int = 0
    dropped_uncertain: int = 0
    review_records: tuple[PreparedTextRecord, ...] = ()
    decisions: tuple[PreprocessingDecision, ...] = ()


@dataclass(frozen=True, slots=True)
class PreprocessedSourceOutcome:
    """A source outcome paired with its temporary cleaned records."""

    source: CollectionSource
    status: SourceOutcomeStatus
    error_codes: tuple[SafeSourceErrorCode, ...]
    preprocessing: PreprocessingResult


def _tokens(value: str) -> set[str]:
    return {token for token in re.findall(r"[\w]+", clean_text(value).casefold()) if len(token) > 1}


def _phrase_matches(text: str, phrase: str | None) -> bool:
    if not phrase:
        return False
    phrase_tokens = _tokens(phrase)
    return bool(phrase_tokens) and phrase_tokens.issubset(_tokens(text))


def relevance_for_subjects(text: str, subjects: Iterable[QuerySubject]) -> tuple[SubjectRelevance, ...]:
    """Return subject-scoped aspect matches; aspect labels never become global."""
    text_tokens = _tokens(text)
    matches: list[SubjectRelevance] = []
    for index, subject in enumerate(subjects):
        names = (subject.name, *subject.aliases)
        subject_match = any(
            (name_tokens := _tokens(name)) and name_tokens.issubset(text_tokens)
            for name in names
        )
        context_match = _phrase_matches(text, subject.context)
        aspects = tuple(aspect for aspect in subject.aspects if _phrase_matches(text, aspect))
        # Aspect terms refine an anchored subject match; an aspect alone is
        # too generic to attribute an article to a subject.
        if subject_match or context_match:
            reason = "confirmed_name_match" if subject_match else "configured_context_match"
            matches.append(SubjectRelevance(index, subject.name, subject_match, context_match, aspects,
                                            RelevanceClass.DIRECT if subject_match else RelevanceClass.CONTEXTUAL,
                                            reason))
    return tuple(matches)


_CONTEXT_STOPWORDS = {"about", "after", "again", "also", "and", "are", "been", "being", "but", "for",
                      "from", "had", "has", "have", "into", "its", "more", "news", "our", "out", "the",
                      "their", "there", "they", "this", "that", "these", "those", "was", "were", "will",
                      "with", "you", "your", "video", "official"}


def _confirmed_match(text_tokens: set[str], subject: QuerySubject) -> tuple[bool, str | None]:
    candidates = [(subject.name, "confirmed_name_match"),
                  *((alias, "confirmed_alias_match") for alias in subject.aliases)]
    for value, reason in candidates:
        tokens = _tokens(value)
        if tokens and tokens.issubset(text_tokens):
            return True, reason
    return False, None


def youtube_comment_relevance(
    text: str, subjects: Iterable[QuerySubject], parent_context: str | None = None,
) -> tuple[SubjectRelevance, ...]:
    """Classify comments from confirmed subject terms and linked video metadata."""
    comment_tokens = _tokens(text)
    parent_tokens = _tokens(parent_context or "")
    decisions: list[SubjectRelevance] = []
    for index, subject in enumerate(subjects):
        matched, direct_reason = _confirmed_match(comment_tokens, subject)
        context_matched = _phrase_matches(text, subject.context)
        aspects = tuple(aspect for aspect in subject.aspects if _phrase_matches(text, aspect))
        if matched:
            decisions.append(SubjectRelevance(index, subject.name, True, False, aspects,
                                              RelevanceClass.DIRECT, direct_reason or "confirmed_subject_match"))
            continue
        parent_match, _ = _confirmed_match(parent_tokens, subject)
        if context_matched:
            if parent_match:
                decisions.append(SubjectRelevance(index, subject.name, False, True, aspects,
                                                  RelevanceClass.CONTEXTUAL,
                                                  "configured_context_and_parent_subject_match"))
            else:
                decisions.append(SubjectRelevance(index, subject.name, False, False, (),
                                                  RelevanceClass.UNCERTAIN,
                                                  "configured_context_without_subject_confirmation"))
            continue
        if parent_match:
            subject_tokens = _tokens(subject.name)
            for alias in subject.aliases:
                subject_tokens.update(_tokens(alias))
            evidence_tokens = {t for t in parent_tokens - subject_tokens if t not in _CONTEXT_STOPWORDS}
            if comment_tokens & evidence_tokens:
                decisions.append(SubjectRelevance(index, subject.name, False, True, aspects,
                                                  RelevanceClass.CONTEXTUAL,
                                                  "comment_overlaps_linked_video_metadata"))
            else:
                decisions.append(SubjectRelevance(index, subject.name, False, False, (),
                                                  RelevanceClass.UNCERTAIN,
                                                  "relevant_video_but_comment_has_no_topical_overlap"))
            continue
        partial = any(_tokens(value) & comment_tokens for value in (subject.name, *subject.aliases))
        decisions.append(SubjectRelevance(index, subject.name, False, False, (),
                                          RelevanceClass.UNCERTAIN if partial else RelevanceClass.IRRELEVANT,
                                          "partial_confirmed_subject_term" if partial else "no_confirmed_subject_evidence"))
    return tuple(decisions)


def _source_parts(record: SourceRecord) -> tuple[CollectionSource, str, str, datetime | None, str | None, str | None, bool]:
    if isinstance(record, YouTubeVideoRecord):
        text = " ".join(part for part in (record.title, record.description or "") if part)
        return CollectionSource.YOUTUBE, "video", text, record.published_at, record.video_id, record.canonical_url, False
    if isinstance(record, YouTubeCommentRecord):
        return CollectionSource.YOUTUBE, "comment", record.text, record.published_at or record.updated_at, record.comment_id, None, True
    if isinstance(record, NewsRssArticleRecord):
        # Full text is included only when the source record has its required
        # rights reference. The dataclass rejects unreferenced full text.
        full_text = record.full_text if record.full_text_rights_reference else None
        text = " ".join(part for part in (record.title or "", record.description or "", full_text or "") if part)
        return CollectionSource.NEWS_RSS, "article", text, record.published_at, record.guid, record.article_url, True
    text = " ".join(part for part in (record.page_title, record.text) if part)
    return CollectionSource.WIKIPEDIA, "background_context", text, record.revision_at, str(record.revision_id) if record.revision_id is not None else None, record.page_url, False


def _normalized_url(url: str | None) -> str | None:
    if not url:
        return None
    try:
        parts = urlsplit(url.strip())
        if not parts.scheme or not parts.netloc:
            return url.strip().casefold()
        host = (parts.hostname or "").casefold()
        port = parts.port
        netloc = host if port is None or (parts.scheme.casefold(), port) in {("https", 443), ("http", 80)} else f"{host}:{port}"
        return urlunsplit((parts.scheme.casefold(), netloc, parts.path.rstrip("/"), parts.query, ""))
    except ValueError:
        return url.strip().casefold()


def _record_timestamp(record: SourceRecord, primary: datetime | None) -> datetime | None:
    candidates: list[datetime | str | None] = [primary]
    if isinstance(record, YouTubeCommentRecord):
        candidates.append(record.updated_at)
    candidates.append(getattr(record, "retrieved_at", None))
    for candidate in candidates:
        normalized = normalize_timestamp(candidate)
        if normalized is not None:
            return normalized
    return None


def preprocess_records(
    source_records: Iterable[SourceRecord], subjects: Iterable[QuerySubject] = (),
    cancel_event: Any | None = None,
    *, parent_records: Iterable[YouTubeVideoRecord] = (),
) -> PreprocessingResult:
    """Clean, timestamp-normalize, deduplicate and subject-filter in memory."""
    subject_list = tuple(subjects)
    parent_by_id = {video.video_id: " ".join(part for part in (video.title, video.description or "") if part)
                    for video in parent_records}
    prepared: list[PreparedTextRecord] = []
    review: list[PreparedTextRecord] = []
    decisions: list[PreprocessingDecision] = []
    seen_provider: set[tuple[CollectionSource, str]] = set()
    seen_comment_ids: set[str] = set()
    seen_urls: set[tuple[CollectionSource, str]] = set()
    seen_fingerprints: set[tuple[CollectionSource, str]] = set()
    empty = duplicates = irrelevant = uncertain = 0

    for record in source_records:
        if cancel_event is not None and cancel_event.is_set():
            raise CollectionCancelled("Collection lease was lost during preprocessing.")
        source, record_type, raw_text, timestamp, provider_id, canonical_url, opinion_eligible = _source_parts(record)
        cleaned = clean_text(raw_text)
        if not cleaned:
            empty += 1
            decisions.append(PreprocessingDecision(
                record_type, provider_id, record.video_id if isinstance(record, YouTubeCommentRecord) else None,
                (), "dropped", "empty_after_cleaning",
            ))
            continue
        fingerprint = normalized_text_fingerprint(cleaned)
        normalized_url = _normalized_url(canonical_url)
        provider_key = (source, provider_id) if provider_id else None
        url_key = (source, normalized_url) if normalized_url else None
        fingerprint_key = (source, fingerprint)
        is_youtube_comment = isinstance(record, YouTubeCommentRecord)
        duplicate = ((provider_id in seen_comment_ids) if is_youtube_comment else
                     ((provider_key and provider_key in seen_provider)
                      or (url_key and url_key in seen_urls) or fingerprint_key in seen_fingerprints))
        if duplicate:
            duplicates += 1
            decisions.append(PreprocessingDecision(record_type, provider_id,
                                                   record.video_id if is_youtube_comment else None, (), "dropped",
                                                   "duplicate_platform_comment_id" if is_youtube_comment
                                                   else "duplicate_source_record"))
            continue
        if is_youtube_comment and provider_id:
            seen_comment_ids.add(provider_id)
        elif provider_key:
            seen_provider.add(provider_key)
        if url_key and not is_youtube_comment:
            seen_urls.add(url_key)
        if not is_youtube_comment:
            seen_fingerprints.add(fingerprint_key)

        if is_youtube_comment and subject_list:
            comment = record
            relevance_decisions = youtube_comment_relevance(
                cleaned, subject_list, parent_by_id.get(comment.video_id),
            )
            relevance = tuple(item for item in relevance_decisions
                              if item.classification in {RelevanceClass.DIRECT, RelevanceClass.CONTEXTUAL})
        else:
            relevance_decisions = relevance_for_subjects(cleaned, subject_list) if subject_list else ()
            relevance = relevance_decisions
        accepted = not subject_list or bool(relevance)
        unresolved = bool(subject_list) and not accepted and any(
            item.classification == RelevanceClass.UNCERTAIN for item in relevance_decisions
        )
        decisions.append(PreprocessingDecision(
            record_type, provider_id, record.video_id if is_youtube_comment else None, relevance_decisions,
            "accepted" if accepted else "review" if unresolved else "dropped",
            "subject_relevance_confirmed" if accepted else "subject_relevance_uncertain" if unresolved
            else "no_subject_relevance",
        ))
        if not accepted and not unresolved:
            irrelevant += 1
            continue
        item = PreparedTextRecord(
            source=source,
            record_type=record_type,
            text=cleaned,
            timestamp=_record_timestamp(record, timestamp),
            provider_id=provider_id,
            canonical_url=canonical_url,
            fingerprint=fingerprint,
            relevance=relevance,
            opinion_eligible=opinion_eligible,
            source_record=record,
            relevance_decisions=relevance_decisions,
        )
        if unresolved:
            uncertain += 1
            review.append(item)
            continue
        prepared.append(item)
    return PreprocessingResult(tuple(prepared), empty, duplicates, irrelevant, uncertain,
                               tuple(review), tuple(decisions))


def preprocess_outcome(
    outcome: SourceOutcome[SourceRecord], subjects: Iterable[QuerySubject] = (),
    cancel_event: Any | None = None,
) -> PreprocessedSourceOutcome:
    """Preprocess one source without changing its outcome, errors, or source identity."""
    if any(_source_parts(record)[0] != outcome.source for record in outcome.records):
        raise ValueError("A source outcome cannot contain records from another source.")
    return PreprocessedSourceOutcome(
        source=outcome.source,
        status=outcome.status,
        error_codes=outcome.error_codes,
        preprocessing=preprocess_records(outcome.records, subjects, cancel_event),
    )
