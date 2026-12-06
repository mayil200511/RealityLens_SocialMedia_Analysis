"""Offline News RSS summary sentiment analysis.

This analyzer accepts one subject at a time, scores each eligible article once,
and returns aggregate data only. Article text remains in process memory.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version as package_version
import math
import re
from threading import Event
from typing import Iterable, Protocol, Sequence

from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisExclusionCount,
    AnalysisExclusionReason,
    AnalysisKind,
    AnalysisLimitation,
    AnalysisResultMetadata,
    AnalysisRunStatus,
    AnalysisScope,
    AnalysisTimeWindow,
    ContentBasis,
    NewsRssArticleSample,
    NewsRssSentimentAnalyzerInput,
    NewsRssSentimentResult,
    SentimentDistribution,
)
from app.collections.contracts import CollectionSource, NewsRssArticleRecord
from app.collections.preprocessing import (
    PreparedTextRecord,
    clean_text,
    normalize_timestamp,
    normalized_text_fingerprint,
    relevance_for_subjects,
)
from app.schemas.query_understanding import QuerySubject


MIN_SUMMARY_CHARACTERS = 40
MIN_SUMMARY_WORDS = 6
MAX_SUMMARY_CHARACTERS = 20_000
MAX_TITLE_CHARACTERS = 1_000
MAX_ANALYZER_SAMPLES = 500
MIN_ENGLISH_CONFIDENCE = 0.70
MIN_ENGLISH_MARGIN = 0.15
MIN_COMPLETE_ARTICLES = 5
POSITIVE_COMPOUND_THRESHOLD = 0.05
NEGATIVE_COMPOUND_THRESHOLD = -0.05
METHOD_NAME = "vader_compound_three_class"
_INCOMPLETE_EXCLUSION_REASONS = {
    AnalysisExclusionReason.EMPTY_TEXT,
    AnalysisExclusionReason.TEXT_TOO_LONG,
    AnalysisExclusionReason.TOO_SHORT,
    AnalysisExclusionReason.MISSING_TIMESTAMP,
    AnalysisExclusionReason.LANGUAGE_UNCERTAIN,
    AnalysisExclusionReason.UNSUPPORTED_LANGUAGE,
    AnalysisExclusionReason.SCORING_ERROR,
    AnalysisExclusionReason.SAMPLE_LIMIT,
}
_WORD_PATTERN = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*", re.UNICODE)


@dataclass(frozen=True, slots=True)
class LanguageDecision:
    language: str | None
    confidence: float
    margin: float


class LanguageDetector(Protocol):
    def detect(self, text: str) -> LanguageDecision: ...


class SentimentScorer(Protocol):
    def polarity_scores(self, text: str) -> dict[str, float]: ...


@dataclass(frozen=True, slots=True)
class TimedSentimentObservation:
    """Temporary class/count association for constructing time buckets."""

    article_id: str
    published_at: datetime
    label: str


class OfflineLinguaLanguageDetector:
    """Lingua adapter; uses installed language models and makes no requests."""

    def __init__(self) -> None:
        from lingua import Language, LanguageDetectorBuilder

        self._english = Language.ENGLISH
        self._detector = LanguageDetectorBuilder.from_all_languages().build()

    def detect(self, text: str) -> LanguageDecision:
        values = self._detector.compute_language_confidence_values(text)
        if not values:
            return LanguageDecision(None, 0.0, 0.0)
        best = values[0]
        second = values[1].value if len(values) > 1 else 0.0
        return LanguageDecision(
            "en" if best.language == self._english else best.language.iso_code_639_1.name.lower(),
            float(best.value),
            float(best.value - second),
        )


def _installed_version(distribution: str) -> str:
    try:
        return package_version(distribution)
    except PackageNotFoundError:
        return "unknown"


def _article_text(sample: NewsRssArticleSample) -> str:
    """Project only headline and feed summary; never read licensed full text."""
    return clean_text(" ".join(part for part in (sample.title or "", sample.summary or "") if part))


class AnalysisCancelled(RuntimeError):
    """Raised when the worker lease is lost during local analysis."""


def build_news_rss_sentiment_inputs(
    prepared_records: Iterable[PreparedTextRecord],
    subjects: Sequence[QuerySubject],
    time_window: AnalysisTimeWindow | None = None,
    *,
    source_records: Iterable[NewsRssArticleRecord] = (),
) -> dict[int, NewsRssSentimentAnalyzerInput]:
    """Build one strict summary-only request per subject from temporary RSS records."""
    news_records = [
        item for item in prepared_records
        if item.source == CollectionSource.NEWS_RSS
        and item.record_type == "article"
        and item.opinion_eligible
        and isinstance(item.source_record, NewsRssArticleRecord)
    ]
    retained_counts = Counter(id(item.source_record) for item in news_records)
    dropped_records: list[NewsRssArticleRecord] = []
    for record in source_records:
        retained = retained_counts.get(id(record), 0)
        if retained:
            retained_counts[id(record)] = retained - 1
        else:
            dropped_records.append(record)
    requests: dict[int, NewsRssSentimentAnalyzerInput] = {}
    for subject_index, subject in enumerate(subjects):
        samples: list[NewsRssArticleSample] = []
        preexcluded: Counter[AnalysisExclusionReason] = Counter()
        # Count only preprocessing-dropped records whose summary independently
        # matches this subject. Retained records are handled below, avoiding
        # duplicate exclusion counts for records still present in the input.
        for record in dropped_records:
            summary_text = clean_text(" ".join(
                part for part in (record.title or "", record.description or "") if part
            ))
            if not summary_text:
                continue
            title_text = clean_text(record.title)
            description_text = clean_text(record.description)
            if len(title_text) > MAX_TITLE_CHARACTERS or len(description_text) > MAX_SUMMARY_CHARACTERS:
                preexcluded[AnalysisExclusionReason.TEXT_TOO_LONG] += 1
            elif relevance_for_subjects(summary_text, (subject,)):
                preexcluded[AnalysisExclusionReason.DUPLICATE] += 1
        seen_ids: set[str] = set()
        seen_fingerprints: set[str] = set()
        for prepared in news_records:
            record = prepared.source_record
            assert isinstance(record, NewsRssArticleRecord)
            summary_text = clean_text(" ".join(
                part for part in (record.title or "", record.description or "") if part
            ))
            if not summary_text:
                preexcluded[AnalysisExclusionReason.EMPTY_TEXT] += 1
                continue
            title_text = clean_text(record.title)
            description_text = clean_text(record.description)
            if len(title_text) > MAX_TITLE_CHARACTERS or len(description_text) > MAX_SUMMARY_CHARACTERS:
                preexcluded[AnalysisExclusionReason.TEXT_TOO_LONG] += 1
                continue
            relevance = relevance_for_subjects(summary_text, (subject,))
            if not relevance:
                preexcluded[AnalysisExclusionReason.IRRELEVANT] += 1
                continue
            publication_time = normalize_timestamp(record.published_at)
            if time_window is not None:
                if publication_time is None:
                    preexcluded[AnalysisExclusionReason.MISSING_TIMESTAMP] += 1
                    continue
                if publication_time < time_window.start or publication_time > time_window.end:
                    preexcluded[AnalysisExclusionReason.OUTSIDE_TIME_WINDOW] += 1
                    continue
            summary_fingerprint = normalized_text_fingerprint(summary_text)
            stable_provider_id = record.guid or record.article_url
            article_id = (
                "rss:" + sha256(f"{record.feed_url}\0{stable_provider_id}".encode("utf-8")).hexdigest()
                if stable_provider_id
                else "summary:" + summary_fingerprint
            )
            if article_id.casefold() in seen_ids or summary_fingerprint in seen_fingerprints:
                preexcluded[AnalysisExclusionReason.DUPLICATE] += 1
                continue
            seen_ids.add(article_id.casefold())
            seen_fingerprints.add(summary_fingerprint)
            if len(samples) >= MAX_ANALYZER_SAMPLES:
                preexcluded[AnalysisExclusionReason.SAMPLE_LIMIT] += 1
                continue
            matched_aspects = relevance[0].matched_aspects
            samples.append(NewsRssArticleSample(
                article_id=article_id,
                title=title_text or None,
                summary=description_text or None,
                # The rights-gated full_text is deliberately never projected.
                licensed_full_text=None,
                rights_reference=None,
                published_at=publication_time,
                subject_index=subject_index,
                matched_aspects=list(matched_aspects),
            ))
        requests[subject_index] = NewsRssSentimentAnalyzerInput(
            content_basis=ContentBasis.NEWS_RSS_SUMMARY,
            scope=AnalysisScope(
                subject_index=subject_index,
                subject_name=subject.name,
                time_window=time_window,
                matched_aspects=list(subject.aspects),
            ),
            samples=samples,
            preexcluded=[
                AnalysisExclusionCount(reason=reason, count=count)
                for reason, count in sorted(preexcluded.items(), key=lambda item: item[0].value)
            ],
        )
    return requests


class NewsRssVaderSentimentAnalyzer:
    """English-only, local VADER analyzer implementing the RSS contract."""

    def __init__(
        self,
        scorer: SentimentScorer | None = None,
        language_detector: LanguageDetector | None = None,
        *,
        minimum_characters: int = MIN_SUMMARY_CHARACTERS,
        minimum_words: int = MIN_SUMMARY_WORDS,
        minimum_language_confidence: float = MIN_ENGLISH_CONFIDENCE,
        minimum_language_margin: float = MIN_ENGLISH_MARGIN,
    ) -> None:
        if minimum_characters < 1 or minimum_words < 1:
            raise ValueError("Minimum summary length must be positive.")
        if not 0.0 <= minimum_language_confidence <= 1.0 or not 0.0 <= minimum_language_margin <= 1.0:
            raise ValueError("Language confidence thresholds must be between zero and one.")
        if scorer is None:
            from vader_sentiment.vader_sentiment import SentimentIntensityAnalyzer

            scorer = SentimentIntensityAnalyzer()
        self._scorer = scorer
        self._language_detector = language_detector or OfflineLinguaLanguageDetector()
        self._minimum_characters = minimum_characters
        self._minimum_words = minimum_words
        self._minimum_language_confidence = minimum_language_confidence
        self._minimum_language_margin = minimum_language_margin
        self._version = (
            f"vader-sentiment-{_installed_version('vader-sentiment')}"
            f"+lingua-language-detector-{_installed_version('lingua-language-detector')}"
        )

    def analyze(
        self,
        request: NewsRssSentimentAnalyzerInput,
        *,
        cancel_event: Event | None = None,
    ) -> NewsRssSentimentResult:
        if request.source != CollectionSource.NEWS_RSS or request.content_basis != ContentBasis.NEWS_RSS_SUMMARY:
            raise ValueError("The RSS VADER analyzer accepts summary-only News RSS input.")

        exclusions: Counter[AnalysisExclusionReason] = Counter(
            {item.reason: item.count for item in request.preexcluded}
        )
        records_seen = len(request.samples) + sum(item.count for item in request.preexcluded)
        counts = Counter()
        seen_ids: set[str] = set()
        seen_fingerprints: set[str] = set()
        scored_count = 0

        for sample in request.samples:
            if cancel_event is not None and cancel_event.is_set():
                raise AnalysisCancelled("Worker lease lost during RSS sentiment analysis.")
            text = _article_text(sample)
            if not text:
                exclusions[AnalysisExclusionReason.EMPTY_TEXT] += 1
                continue
            words = _WORD_PATTERN.findall(text)
            if len(text) < self._minimum_characters or len(words) < self._minimum_words:
                exclusions[AnalysisExclusionReason.TOO_SHORT] += 1
                continue

            fingerprint = normalized_text_fingerprint(text)
            identity = sample.article_id.casefold()
            if identity in seen_ids or fingerprint in seen_fingerprints:
                exclusions[AnalysisExclusionReason.DUPLICATE] += 1
                continue
            seen_ids.add(identity)
            seen_fingerprints.add(fingerprint)

            decision = self._language_detector.detect(text)
            if (
                decision.language is None
                or decision.confidence < self._minimum_language_confidence
                or decision.margin < self._minimum_language_margin
            ):
                exclusions[AnalysisExclusionReason.LANGUAGE_UNCERTAIN] += 1
                continue
            if decision.language.casefold() not in {"en", "eng", "english"}:
                exclusions[AnalysisExclusionReason.UNSUPPORTED_LANGUAGE] += 1
                continue

            try:
                compound = float(self._scorer.polarity_scores(text)["compound"])
                if not math.isfinite(compound) or not -1.0 <= compound <= 1.0:
                    raise ValueError("Invalid VADER compound score.")
            except Exception:
                exclusions[AnalysisExclusionReason.SCORING_ERROR] += 1
                continue

            if compound >= POSITIVE_COMPOUND_THRESHOLD:
                counts["positive"] += 1
            elif compound <= NEGATIVE_COMPOUND_THRESHOLD:
                counts["negative"] += 1
            else:
                counts["neutral"] += 1
            scored_count += 1

        if scored_count == 0:
            status = AnalysisRunStatus.UNAVAILABLE
            coverage = AnalysisCoverage.UNAVAILABLE
            method = version = None
        elif scored_count < MIN_COMPLETE_ARTICLES or any(
            exclusions[reason] for reason in _INCOMPLETE_EXCLUSION_REASONS
        ):
            status = AnalysisRunStatus.PARTIAL
            coverage = AnalysisCoverage.PARTIAL
            method, version = METHOD_NAME, self._version
        else:
            status = AnalysisRunStatus.SUCCESS
            coverage = AnalysisCoverage.COMPLETE
            method, version = METHOD_NAME, self._version

        limitations = {AnalysisLimitation.SUMMARY_ONLY, AnalysisLimitation.SAMPLED_DATA_NOT_POPULATION}
        if 0 < scored_count < MIN_COMPLETE_ARTICLES:
            limitations.add(AnalysisLimitation.SMALL_SAMPLE)
        if scored_count > 0 and any(
            exclusions[reason] for reason in _INCOMPLETE_EXCLUSION_REASONS
        ):
            limitations.add(AnalysisLimitation.SOURCE_COVERAGE_INCOMPLETE)
        if any(exclusions[reason] for reason in (
            AnalysisExclusionReason.LANGUAGE_UNCERTAIN,
            AnalysisExclusionReason.UNSUPPORTED_LANGUAGE,
            AnalysisExclusionReason.SCORING_ERROR,
        )):
            limitations.add(AnalysisLimitation.LANGUAGE_OR_MODEL_LIMITATIONS)

        distribution = None
        if scored_count:
            distribution = SentimentDistribution(
                positive_count=counts["positive"],
                neutral_count=counts["neutral"],
                negative_count=counts["negative"],
                positive_share=counts["positive"] / scored_count,
                neutral_share=counts["neutral"] / scored_count,
                negative_share=counts["negative"] / scored_count,
            )

        return NewsRssSentimentResult(
            metadata=AnalysisResultMetadata(
                subject_index=request.scope.subject_index,
                subject_name=request.scope.subject_name,
                time_window=request.scope.time_window,
                status=status,
                content_basis=ContentBasis.NEWS_RSS_SUMMARY,
                method=method,
                version=version,
                sample_count=scored_count,
                records_seen=records_seen,
                coverage=coverage,
                limitations=sorted(limitations, key=lambda item: item.value),
            ),
            distribution=distribution,
            exclusions=[
                AnalysisExclusionCount(reason=reason, count=count)
                for reason, count in sorted(exclusions.items(), key=lambda item: item[0].value)
                if count
            ],
        )

    def analyze_many(
        self, requests: Iterable[NewsRssSentimentAnalyzerInput]
    ) -> list[NewsRssSentimentResult]:
        """Analyze each subject independently; never pool article counts."""
        return [self.analyze(request) for request in requests]

    def classify_timed_samples(
        self,
        request: NewsRssSentimentAnalyzerInput,
        *,
        cancel_event: Event | None = None,
    ) -> tuple[TimedSentimentObservation, ...]:
        """Return transient, dated class labels for RSS trend aggregation.

        This applies the same title/summary projection, length, language and
        VADER thresholds as ``analyze``. Samples without an explicit aware
        publication time are omitted; no retrieval-time substitution occurs.
        """
        if request.source != CollectionSource.NEWS_RSS or request.content_basis != ContentBasis.NEWS_RSS_SUMMARY:
            raise ValueError("Timed RSS sentiment accepts summary-only News RSS input.")
        observations: list[TimedSentimentObservation] = []
        seen_ids: set[str] = set()
        seen_fingerprints: set[str] = set()
        for sample in request.samples:
            if cancel_event is not None and cancel_event.is_set():
                raise AnalysisCancelled("Worker lease lost during RSS trend sentiment scoring.")
            timestamp = sample.published_at
            if timestamp is None or timestamp.tzinfo is None or timestamp.utcoffset() is None:
                continue
            text = _article_text(sample)
            words = _WORD_PATTERN.findall(text)
            if len(text) < self._minimum_characters or len(words) < self._minimum_words:
                continue
            fingerprint = normalized_text_fingerprint(text)
            identity = sample.article_id.casefold()
            if identity in seen_ids or fingerprint in seen_fingerprints:
                continue
            seen_ids.add(identity)
            seen_fingerprints.add(fingerprint)
            decision = self._language_detector.detect(text)
            if (decision.language is None or decision.confidence < self._minimum_language_confidence
                    or decision.margin < self._minimum_language_margin
                    or decision.language.casefold() not in {"en", "eng", "english"}):
                continue
            try:
                compound = float(self._scorer.polarity_scores(text)["compound"])
            except Exception:
                continue
            if not math.isfinite(compound) or not -1 <= compound <= 1:
                continue
            label = "positive" if compound >= POSITIVE_COMPOUND_THRESHOLD else (
                "negative" if compound <= NEGATIVE_COMPOUND_THRESHOLD else "neutral"
            )
            observations.append(TimedSentimentObservation(sample.article_id, timestamp, label))
        return tuple(observations)
