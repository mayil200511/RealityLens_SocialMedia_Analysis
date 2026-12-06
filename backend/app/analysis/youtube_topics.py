"""Offline TF-IDF phrase grouping for temporary YouTube comments."""

from __future__ import annotations

from collections import Counter
from math import log
from threading import Event

from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisExclusionCount,
    AnalysisExclusionReason,
    AnalysisLimitation,
    AnalysisResultMetadata,
    AnalysisRunStatus,
    ContentBasis,
    YouTubeSentimentAnalyzerInput,
    YouTubeTopicValue,
    YouTubeTopicResult,
)
from app.analysis.news_rss_sentiment import (
    AnalysisCancelled,
    LanguageDetector,
    MIN_COMPLETE_ARTICLES,
    MIN_ENGLISH_CONFIDENCE,
    MIN_ENGLISH_MARGIN,
    MIN_SUMMARY_CHARACTERS,
    MIN_SUMMARY_WORDS,
    OfflineLinguaLanguageDetector,
)
from app.analysis.news_rss_topics import MAX_TOPICS, MIN_TOPIC_TERMS, _WORD, _features, _topic_id

METHOD = "tfidf_shared_phrase_grouping"
VERSION = "realitylens-youtube-topic-tfidf-v1"
_INCOMPLETE = {
    AnalysisExclusionReason.EMPTY_TEXT,
    AnalysisExclusionReason.TOO_SHORT,
    AnalysisExclusionReason.DUPLICATE,
    AnalysisExclusionReason.LANGUAGE_UNCERTAIN,
    AnalysisExclusionReason.UNSUPPORTED_LANGUAGE,
    AnalysisExclusionReason.SCORING_ERROR,
    AnalysisExclusionReason.SAMPLE_LIMIT,
    AnalysisExclusionReason.IRRELEVANT,
    AnalysisExclusionReason.RELEVANCE_UNCERTAIN,
}


class YouTubeCommentTopicAnalyzer:
    """Cluster subject-scoped English comments by recurring lexical phrases."""

    def __init__(self, language_detector: LanguageDetector | None = None) -> None:
        self._language_detector = language_detector or OfflineLinguaLanguageDetector()

    def analyze(
        self,
        request: YouTubeSentimentAnalyzerInput,
        *,
        cancel_event: Event | None = None,
    ) -> YouTubeTopicResult:
        subject_tokens = set(_WORD.findall(request.scope.subject_name.casefold()))
        documents: list[tuple[str, Counter[str]]] = []
        seen_ids: set[str] = set()
        exclusions: Counter[AnalysisExclusionReason] = Counter(
            {item.reason: item.count for item in request.preexcluded}
        )
        for sample in request.samples:
            if cancel_event is not None and cancel_event.is_set():
                raise AnalysisCancelled("Worker lease lost during YouTube topic analysis.")
            text = sample.text.strip()
            if not text:
                exclusions[AnalysisExclusionReason.EMPTY_TEXT] += 1
                continue
            identity = sample.comment_id
            if identity in seen_ids:
                exclusions[AnalysisExclusionReason.DUPLICATE] += 1
                continue
            seen_ids.add(identity)
            decision = self._language_detector.detect(text)
            if (decision.language is None or decision.confidence < MIN_ENGLISH_CONFIDENCE
                    or decision.margin < MIN_ENGLISH_MARGIN):
                exclusions[AnalysisExclusionReason.LANGUAGE_UNCERTAIN] += 1
                continue
            if decision.language.casefold() not in {"en", "eng", "english"}:
                exclusions[AnalysisExclusionReason.UNSUPPORTED_LANGUAGE] += 1
                continue
            words = _WORD.findall(text)
            if len(text) < MIN_SUMMARY_CHARACTERS or len(words) < MIN_SUMMARY_WORDS:
                exclusions[AnalysisExclusionReason.TOO_SHORT] += 1
                continue
            features = _features(text, subject_tokens)
            if sum(1 for feature in features if " " not in feature) < MIN_TOPIC_TERMS:
                exclusions[AnalysisExclusionReason.TOO_SHORT] += 1
                continue
            documents.append((sample.comment_id, features))

        records_seen = len(request.samples) + sum(item.count for item in request.preexcluded)
        if not documents:
            return YouTubeTopicResult(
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
                topics=[],
                exclusions=[
                    AnalysisExclusionCount(reason=reason, count=count)
                    for reason, count in sorted(exclusions.items(), key=lambda item: item[0].value) if count
                ],
            )

        document_frequency: Counter[str] = Counter()
        for _, features in documents:
            document_frequency.update(features.keys())
        assigned: dict[str, list[str]] = {}
        unassigned_comment_ids: list[str] = []
        for comment_id, features in documents:
            if cancel_event is not None and cancel_event.is_set():
                raise AnalysisCancelled("Worker lease lost during YouTube topic grouping.")
            shared = [feature for feature in features if document_frequency[feature] >= 2]
            if not shared:
                unassigned_comment_ids.append(comment_id)
                continue
            feature = max(
                shared,
                key=lambda item: (
                    features[item] * (log((len(documents) + 1) / (document_frequency[item] + 1)) + 1)
                    * (1.15 if " " in item else 1.0),
                    " " in item,
                    item,
                ),
            )
            assigned.setdefault(feature, []).append(comment_id)
        ranked = sorted(assigned.items(), key=lambda item: (-len(item[1]), item[0]))
        if len(ranked) > MAX_TOPICS:
            retained = ranked[: MAX_TOPICS - 1]
            overflow = [comment_id for _, comment_ids in ranked[MAX_TOPICS - 1:] for comment_id in comment_ids]
            assigned = dict(retained)
            unassigned_comment_ids.extend(overflow)
        topics = [
            YouTubeTopicValue(
                topic_id=_topic_id(feature),
                label=feature.title(),
                sample_count=len(comment_ids),
                sample_share=len(comment_ids) / len(documents),
                comment_ids=comment_ids,
            )
            for feature, comment_ids in sorted(assigned.items(), key=lambda item: (-len(item[1]), item[0]))
        ]
        unassigned_comment_ids.sort()
        unassigned_count = len(unassigned_comment_ids)
        incomplete = any(exclusions[reason] for reason in _INCOMPLETE)
        partial = len(documents) < MIN_COMPLETE_ARTICLES or incomplete or unassigned_count > 0
        limitations = {AnalysisLimitation.SAMPLED_DATA_NOT_POPULATION}
        if len(documents) < MIN_COMPLETE_ARTICLES:
            limitations.add(AnalysisLimitation.SMALL_SAMPLE)
        if incomplete:
            limitations.add(AnalysisLimitation.SOURCE_COVERAGE_INCOMPLETE)
        if unassigned_count:
            limitations.add(AnalysisLimitation.LANGUAGE_OR_MODEL_LIMITATIONS)
        if exclusions[AnalysisExclusionReason.LANGUAGE_UNCERTAIN] or exclusions[AnalysisExclusionReason.UNSUPPORTED_LANGUAGE]:
            limitations.add(AnalysisLimitation.LANGUAGE_OR_MODEL_LIMITATIONS)
        return YouTubeTopicResult(
            metadata=AnalysisResultMetadata(
                subject_index=request.scope.subject_index,
                subject_name=request.scope.subject_name,
                status=AnalysisRunStatus.PARTIAL if partial else AnalysisRunStatus.SUCCESS,
                content_basis=ContentBasis.YOUTUBE_COMMENT,
                method=METHOD,
                version=VERSION,
                sample_count=len(documents),
                records_seen=records_seen,
                coverage=AnalysisCoverage.PARTIAL if partial else AnalysisCoverage.COMPLETE,
                limitations=sorted(limitations, key=lambda item: item.value),
            ),
            topics=topics,
            unassigned_count=unassigned_count,
            unassigned_comment_ids=unassigned_comment_ids,
            exclusions=[
                AnalysisExclusionCount(reason=reason, count=count)
                for reason, count in sorted(exclusions.items(), key=lambda item: item[0].value) if count
            ],
        )
