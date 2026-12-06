"""Offline aspect-based sentiment for subject-scoped RSS summaries."""

from __future__ import annotations

from collections import Counter
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version as package_version
import math
import re
from threading import Event

from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisExclusionReason,
    AnalysisLimitation,
    AnalysisResultMetadata,
    AnalysisRunStatus,
    AspectSentimentValue,
    ContentBasis,
    NewsRssAspectSentimentResult,
    NewsRssSentimentAnalyzerInput,
    SentimentDistribution,
)
from app.analysis.news_rss_sentiment import (
    AnalysisCancelled,
    LanguageDetector,
    OfflineLinguaLanguageDetector,
    SentimentScorer,
    MIN_ENGLISH_CONFIDENCE,
    MIN_ENGLISH_MARGIN,
    MIN_SUMMARY_CHARACTERS,
    MIN_SUMMARY_WORDS,
    NEGATIVE_COMPOUND_THRESHOLD,
    POSITIVE_COMPOUND_THRESHOLD,
)
from app.collections.contracts import CollectionSource
from app.collections.preprocessing import clean_text, normalized_text_fingerprint


METHOD = "vader_compound_per_confirmed_aspect"

_WORD = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*", re.UNICODE)
_INCOMPLETE_REASONS = {
    AnalysisExclusionReason.EMPTY_TEXT,
    AnalysisExclusionReason.TEXT_TOO_LONG,
    AnalysisExclusionReason.TOO_SHORT,
    AnalysisExclusionReason.MISSING_TIMESTAMP,
    AnalysisExclusionReason.LANGUAGE_UNCERTAIN,
    AnalysisExclusionReason.UNSUPPORTED_LANGUAGE,
    AnalysisExclusionReason.SCORING_ERROR,
    AnalysisExclusionReason.SAMPLE_LIMIT,
    AnalysisExclusionReason.RELEVANCE_UNCERTAIN,
}


def _version() -> str:
    versions = []
    for distribution in ("vader-sentiment", "lingua-language-detector"):
        try:
            installed = package_version(distribution)
        except PackageNotFoundError:
            installed = "unknown"
        versions.append(f"{distribution}-{installed}")
    return "+".join(versions)


def _normalized_aspect(value: str) -> str:
    return " ".join(clean_text(value).casefold().split())


def _aspect_id(subject_index: int, aspect: str) -> str:
    digest = sha256(
        f"realitylens-aspect-v1\0{subject_index}\0{_normalized_aspect(aspect)}".encode("utf-8")
    ).hexdigest()[:16]
    return f"aspect_{digest}"


def _summary_text(title: str | None, summary: str | None) -> str:
    return clean_text(" ".join(part for part in (title or "", summary or "") if part))


def _aspect_matches(text: str, aspect: str) -> bool:
    phrase_tokens = set(_WORD.findall(_normalized_aspect(aspect)))
    text_tokens = set(_WORD.findall(clean_text(text).casefold()))
    return bool(phrase_tokens) and phrase_tokens.issubset(text_tokens)


def _aspect_evidence(title: str | None, summary: str | None, aspect: str) -> str:
    segments: list[str] = []
    if title:
        segments.append(clean_text(title))
    if summary:
        segments.extend(
            part.strip()
            for part in re.split(
                r"(?<=[.!?;])\s+|\b(?:but|however|whereas|although|while)\b",
                clean_text(summary),
                flags=re.IGNORECASE,
            )
            if part.strip()
        )
    matching = [segment for segment in segments if _aspect_matches(segment, aspect)]
    return clean_text(" ".join(matching))


class NewsRssAspectSentimentAnalyzer:
    """Analyze only confirmed aspect matches in title/summary text.

    One article receives one sentiment classification; that classification is
    added independently to each confirmed aspect found in the article.
    """

    def __init__(
        self,
        scorer: SentimentScorer | None = None,
        language_detector: LanguageDetector | None = None,
    ) -> None:
        if scorer is None:
            from vader_sentiment.vader_sentiment import SentimentIntensityAnalyzer

            scorer = SentimentIntensityAnalyzer()
        self._scorer = scorer
        self._language_detector = language_detector or OfflineLinguaLanguageDetector()
        self._version = _version()

    def analyze(
        self,
        request: NewsRssSentimentAnalyzerInput,
        *,
        cancel_event: Event | None = None,
    ) -> NewsRssAspectSentimentResult:
        if request.source != CollectionSource.NEWS_RSS or request.content_basis != ContentBasis.NEWS_RSS_SUMMARY:
            raise ValueError("The RSS aspect analyzer accepts summary-only News RSS input.")

        configured_aspects = {
            _normalized_aspect(aspect): clean_text(aspect)
            for aspect in request.scope.matched_aspects
            if _normalized_aspect(aspect)
        }
        counts: dict[str, Counter[str]] = {key: Counter() for key in configured_aspects}
        seen_ids: set[str] = set()
        seen_text: set[str] = set()
        scored_articles: set[str] = set()
        exclusions = Counter({item.reason: item.count for item in request.preexcluded})
        records_seen = len(request.samples) + sum(item.count for item in request.preexcluded)

        for sample in request.samples:
            if cancel_event is not None and cancel_event.is_set():
                raise AnalysisCancelled("Worker lease lost during RSS aspect sentiment analysis.")

            # Summary-mode input forbids licensed_full_text; explicitly project
            # the only two fields that may influence aspect and sentiment.
            text = _summary_text(sample.title, sample.summary)
            if not text:
                exclusions[AnalysisExclusionReason.EMPTY_TEXT] += 1
                continue
            words = _WORD.findall(text)
            if len(text) < MIN_SUMMARY_CHARACTERS or len(words) < MIN_SUMMARY_WORDS:
                exclusions[AnalysisExclusionReason.TOO_SHORT] += 1
                continue

            fingerprint = normalized_text_fingerprint(text)
            identity = sample.article_id.casefold()
            if identity in seen_ids or fingerprint in seen_text:
                exclusions[AnalysisExclusionReason.DUPLICATE] += 1
                continue
            seen_ids.add(identity)
            seen_text.add(fingerprint)

            matched = {
                _normalized_aspect(aspect)
                for aspect in sample.matched_aspects
                if _normalized_aspect(aspect) in configured_aspects
                and _aspect_matches(text, aspect)
            }
            if not matched:
                # Subject-relevant articles with no confirmed aspect mention do
                # not qualify as aspect observations.
                continue

            decision = self._language_detector.detect(text)
            if (
                decision.language is None
                or decision.confidence < MIN_ENGLISH_CONFIDENCE
                or decision.margin < MIN_ENGLISH_MARGIN
            ):
                exclusions[AnalysisExclusionReason.LANGUAGE_UNCERTAIN] += 1
                continue
            if decision.language.casefold() not in {"en", "eng", "english"}:
                exclusions[AnalysisExclusionReason.UNSUPPORTED_LANGUAGE] += 1
                continue
            for aspect in matched:
                evidence = _aspect_evidence(sample.title, sample.summary, configured_aspects[aspect])
                if not evidence:
                    continue
                try:
                    compound = float(self._scorer.polarity_scores(evidence)["compound"])
                    if not math.isfinite(compound) or not -1.0 <= compound <= 1.0:
                        raise ValueError("Invalid VADER compound score.")
                except Exception:
                    exclusions[AnalysisExclusionReason.SCORING_ERROR] += 1
                    continue

                if compound >= POSITIVE_COMPOUND_THRESHOLD:
                    category = "positive"
                elif compound <= NEGATIVE_COMPOUND_THRESHOLD:
                    category = "negative"
                else:
                    category = "neutral"
                counts[aspect][category] += 1
                scored_articles.add(identity)

        observed = [aspect for aspect in configured_aspects if sum(counts[aspect].values()) > 0]
        sample_count = len(scored_articles)
        if sample_count == 0 or not observed:
            return NewsRssAspectSentimentResult(
                metadata=AnalysisResultMetadata(
                    subject_index=request.scope.subject_index,
                    subject_name=request.scope.subject_name,
                    time_window=request.scope.time_window,
                    status=AnalysisRunStatus.UNAVAILABLE,
                    content_basis=ContentBasis.NEWS_RSS_SUMMARY,
                    method=None,
                    version=None,
                    sample_count=0,
                    records_seen=records_seen,
                    coverage=AnalysisCoverage.UNAVAILABLE,
                    limitations=[AnalysisLimitation.SUMMARY_ONLY],
                ),
                aspects=[],
            )

        aspect_counts = [sum(counts[aspect].values()) for aspect in observed]
        has_incomplete = any(exclusions[reason] for reason in _INCOMPLETE_REASONS)
        has_small_aspect = any(count < 5 for count in aspect_counts)
        missing_configured_aspects = len(observed) < len(configured_aspects)
        partial = (
            sample_count < 5
            or has_incomplete
            or has_small_aspect
            or missing_configured_aspects
        )
        limitations = {AnalysisLimitation.SUMMARY_ONLY, AnalysisLimitation.SAMPLED_DATA_NOT_POPULATION}
        if sample_count < 5 or has_small_aspect:
            limitations.add(AnalysisLimitation.SMALL_SAMPLE)
        if has_incomplete or missing_configured_aspects:
            limitations.add(AnalysisLimitation.SOURCE_COVERAGE_INCOMPLETE)

        aspect_results = []
        for aspect in sorted(observed):
            aspect_counts_by_class = counts[aspect]
            total = sum(aspect_counts_by_class.values())
            distribution = SentimentDistribution(
                positive_count=aspect_counts_by_class["positive"],
                neutral_count=aspect_counts_by_class["neutral"],
                negative_count=aspect_counts_by_class["negative"],
                positive_share=aspect_counts_by_class["positive"] / total,
                neutral_share=aspect_counts_by_class["neutral"] / total,
                negative_share=aspect_counts_by_class["negative"] / total,
            )
            aspect_results.append(AspectSentimentValue(
                aspect_id=_aspect_id(request.scope.subject_index, aspect),
                distribution=distribution,
            ))

        return NewsRssAspectSentimentResult(
            metadata=AnalysisResultMetadata(
                subject_index=request.scope.subject_index,
                subject_name=request.scope.subject_name,
                time_window=request.scope.time_window,
                status=AnalysisRunStatus.PARTIAL if partial else AnalysisRunStatus.SUCCESS,
                content_basis=ContentBasis.NEWS_RSS_SUMMARY,
                method=METHOD,
                version=self._version,
                sample_count=sample_count,
                records_seen=records_seen,
                coverage=AnalysisCoverage.PARTIAL if partial else AnalysisCoverage.COMPLETE,
                limitations=sorted(limitations, key=lambda item: item.value),
            ),
            aspects=aspect_results,
        )
