"""Offline aspect sentiment for temporary, subject-scoped YouTube comments."""

from __future__ import annotations

from collections import Counter
from threading import Event

from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisExclusionReason,
    AnalysisLimitation,
    AnalysisResultMetadata,
    AnalysisRunStatus,
    AspectSentimentValue,
    ContentBasis,
    SentimentDistribution,
    YouTubeSentimentAnalyzerInput,
    YouTubeAspectSentimentResult,
)
from app.analysis.news_rss_aspects import (
    _INCOMPLETE_REASONS,
    _aspect_evidence,
    _aspect_id,
    _aspect_matches,
    _normalized_aspect,
    _version,
)
from app.analysis.news_rss_sentiment import (
    AnalysisCancelled,
    LanguageDetector,
    MIN_COMPLETE_ARTICLES,
    MIN_ENGLISH_CONFIDENCE,
    MIN_ENGLISH_MARGIN,
    MIN_SUMMARY_CHARACTERS,
    MIN_SUMMARY_WORDS,
    NEGATIVE_COMPOUND_THRESHOLD,
    OfflineLinguaLanguageDetector,
    POSITIVE_COMPOUND_THRESHOLD,
    SentimentScorer,
    _WORD_PATTERN,
)
from app.collections.preprocessing import clean_text

METHOD = "vader_compound_per_confirmed_aspect"


class YouTubeCommentAspectSentimentAnalyzer:
    """Score each confirmed aspect independently; emit counts and shares only."""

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
        request: YouTubeSentimentAnalyzerInput,
        *,
        cancel_event: Event | None = None,
    ) -> YouTubeAspectSentimentResult:
        configured = {
            _normalized_aspect(aspect): clean_text(aspect)
            for aspect in request.scope.matched_aspects
            if _normalized_aspect(aspect)
        }
        counts: dict[str, Counter[str]] = {aspect: Counter() for aspect in configured}
        exclusions = Counter({item.reason: item.count for item in request.preexcluded})
        seen_ids: set[str] = set()
        scored_ids: set[str] = set()
        records_seen = len(request.samples) + sum(item.count for item in request.preexcluded)

        for sample in request.samples:
            if cancel_event is not None and cancel_event.is_set():
                raise AnalysisCancelled("Worker lease lost during YouTube aspect sentiment analysis.")
            text = clean_text(sample.text)
            if not text:
                exclusions[AnalysisExclusionReason.EMPTY_TEXT] += 1
                continue
            if len(text) < MIN_SUMMARY_CHARACTERS or len(_WORD_PATTERN.findall(text)) < MIN_SUMMARY_WORDS:
                exclusions[AnalysisExclusionReason.TOO_SHORT] += 1
                continue
            identity = sample.comment_id
            if identity in seen_ids:
                exclusions[AnalysisExclusionReason.DUPLICATE] += 1
                continue
            seen_ids.add(identity)
            matched = {
                _normalized_aspect(aspect)
                for aspect in sample.matched_aspects
                if _normalized_aspect(aspect) in configured and _aspect_matches(text, aspect)
            }
            if not matched:
                continue
            decision = self._language_detector.detect(text)
            if (decision.language is None or decision.confidence < MIN_ENGLISH_CONFIDENCE
                    or decision.margin < MIN_ENGLISH_MARGIN):
                exclusions[AnalysisExclusionReason.LANGUAGE_UNCERTAIN] += 1
                continue
            if decision.language.casefold() not in {"en", "eng", "english"}:
                exclusions[AnalysisExclusionReason.UNSUPPORTED_LANGUAGE] += 1
                continue
            for aspect in matched:
                evidence = _aspect_evidence(None, text, configured[aspect])
                if not evidence:
                    continue
                try:
                    compound = float(self._scorer.polarity_scores(evidence)["compound"])
                    if not -1 <= compound <= 1:
                        raise ValueError("Invalid VADER compound score.")
                except Exception:
                    exclusions[AnalysisExclusionReason.SCORING_ERROR] += 1
                    continue
                category = "positive" if compound >= POSITIVE_COMPOUND_THRESHOLD else (
                    "negative" if compound <= NEGATIVE_COMPOUND_THRESHOLD else "neutral"
                )
                counts[aspect][category] += 1
                scored_ids.add(identity)

        observed = [aspect for aspect in configured if sum(counts[aspect].values()) > 0]
        sample_count = len(scored_ids)
        if not observed or sample_count == 0:
            return YouTubeAspectSentimentResult(
                metadata=AnalysisResultMetadata(
                    subject_index=request.scope.subject_index,
                    subject_name=request.scope.subject_name,
                    status=AnalysisRunStatus.UNAVAILABLE,
                    content_basis=ContentBasis.YOUTUBE_COMMENT,
                    sample_count=0,
                    records_seen=records_seen,
                    coverage=AnalysisCoverage.UNAVAILABLE,
                    limitations=[AnalysisLimitation.LANGUAGE_OR_MODEL_LIMITATIONS],
                ),
                aspects=[],
            )

        aspect_counts = [sum(counts[aspect].values()) for aspect in observed]
        missing_aspects = len(observed) < len(configured)
        incomplete = missing_aspects or any(exclusions[reason] for reason in _INCOMPLETE_REASONS)
        small = sample_count < MIN_COMPLETE_ARTICLES or any(count < MIN_COMPLETE_ARTICLES for count in aspect_counts)
        partial = incomplete or small
        limitations = {AnalysisLimitation.SAMPLED_DATA_NOT_POPULATION}
        if small:
            limitations.add(AnalysisLimitation.SMALL_SAMPLE)
        if incomplete:
            limitations.add(AnalysisLimitation.SOURCE_COVERAGE_INCOMPLETE)
        if exclusions[AnalysisExclusionReason.LANGUAGE_UNCERTAIN] or exclusions[AnalysisExclusionReason.UNSUPPORTED_LANGUAGE]:
            limitations.add(AnalysisLimitation.LANGUAGE_OR_MODEL_LIMITATIONS)
        aspect_results = []
        for aspect in sorted(observed):
            group = counts[aspect]
            total = sum(group.values())
            aspect_results.append(AspectSentimentValue(
                aspect_id=_aspect_id(request.scope.subject_index, aspect),
                distribution=SentimentDistribution(
                    positive_count=group["positive"],
                    neutral_count=group["neutral"],
                    negative_count=group["negative"],
                    positive_share=group["positive"] / total,
                    neutral_share=group["neutral"] / total,
                    negative_share=group["negative"] / total,
                ),
            ))
        return YouTubeAspectSentimentResult(
            metadata=AnalysisResultMetadata(
                subject_index=request.scope.subject_index,
                subject_name=request.scope.subject_name,
                status=AnalysisRunStatus.PARTIAL if partial else AnalysisRunStatus.SUCCESS,
                content_basis=ContentBasis.YOUTUBE_COMMENT,
                method=METHOD,
                version=self._version,
                sample_count=sample_count,
                records_seen=records_seen,
                coverage=AnalysisCoverage.PARTIAL if partial else AnalysisCoverage.COMPLETE,
                limitations=sorted(limitations, key=lambda item: item.value),
            ),
            aspects=aspect_results,
        )
