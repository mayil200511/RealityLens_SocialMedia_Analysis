"""Deterministic, offline topic grouping for temporary News RSS summaries."""

from __future__ import annotations

from collections import Counter
from hashlib import sha256
from math import log
import re
from threading import Event

from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisLimitation,
    AnalysisResultMetadata,
    AnalysisRunStatus,
    ContentBasis,
    NewsRssSentimentAnalyzerInput,
    NewsRssTopicResult,
    TopicValue,
)
from app.analysis.news_rss_sentiment import AnalysisCancelled
from app.collections.contracts import CollectionSource
from app.collections.preprocessing import clean_text, normalized_text_fingerprint


METHOD = "tfidf_shared_phrase_grouping"
VERSION = "realitylens-topic-tfidf-v1"
MIN_TOPIC_TERMS = 2
MIN_COMPLETE_ARTICLES = 5
MAX_TOPICS = 100

_WORD = re.compile(r"[^\W\d_]{3,}", re.UNICODE)
_STOP_WORDS = frozenset({
    "about", "after", "also", "among", "and", "are", "because", "been", "before",
    "being", "between", "but", "can", "could", "does", "during", "each", "from",
    "have", "into", "its", "more", "most", "new", "not", "over", "said", "says",
    "than", "that", "their", "them", "then", "there", "these", "they", "this",
    "those", "through", "under", "very", "was", "were", "what", "when", "where",
    "which", "while", "with", "would", "your", "report", "reports", "review",
    "reviews", "article", "news", "latest", "according", "company", "companies",
    "product", "products",
})
_INCOMPLETE_REASONS = {
    "empty_text",
    "text_too_long",
    "too_short",
    "missing_timestamp",
    "sample_limit",
}


def _topic_id(feature: str) -> str:
    digest = sha256(f"realitylens-topic-v1\0{feature}".encode("utf-8")).hexdigest()[:16]
    return f"topic_{digest}"


def _features(text: str, subject_tokens: set[str]) -> Counter[str]:
    tokens = [
        token for token in _WORD.findall(clean_text(text).casefold())
        if token not in _STOP_WORDS and token not in subject_tokens
    ]
    features: Counter[str] = Counter(tokens)
    features.update(f"{left} {right}" for left, right in zip(tokens, tokens[1:]))
    return features


class NewsRssTopicAnalyzer:
    """Group relevant RSS articles by shared TF-IDF-weighted lexical phrases.

    Input is the existing subject-scoped summary contract. Article-to-topic
    assignments exist only during this call; output contains opaque IDs/counts.
    """

    def analyze(
        self,
        request: NewsRssSentimentAnalyzerInput,
        *,
        cancel_event: Event | None = None,
    ) -> NewsRssTopicResult:
        if request.source != CollectionSource.NEWS_RSS or request.content_basis != ContentBasis.NEWS_RSS_SUMMARY:
            raise ValueError("The RSS topic analyzer accepts summary-only News RSS input.")

        subject_tokens = set(_WORD.findall(request.scope.subject_name.casefold()))
        documents: list[Counter[str]] = []
        seen_ids: set[str] = set()
        seen_text: set[str] = set()
        unusable_count = 0
        for sample in request.samples:
            if cancel_event is not None and cancel_event.is_set():
                raise AnalysisCancelled("Worker lease lost during RSS topic analysis.")
            # Explicit projection: licensed_full_text is never accessed.
            text = clean_text(" ".join(part for part in (sample.title or "", sample.summary or "") if part))
            if not text:
                unusable_count += 1
                continue
            fingerprint = normalized_text_fingerprint(text)
            identity = sample.article_id.casefold()
            if identity in seen_ids or fingerprint in seen_text:
                continue
            seen_ids.add(identity)
            seen_text.add(fingerprint)
            features = _features(text, subject_tokens)
            if sum(1 for feature in features if " " not in feature) < MIN_TOPIC_TERMS:
                unusable_count += 1
                continue
            documents.append(features)

        records_seen = len(request.samples) + sum(item.count for item in request.preexcluded)
        if not documents:
            return NewsRssTopicResult(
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
                topics=[],
            )

        document_frequency: Counter[str] = Counter()
        for features in documents:
            document_frequency.update(features.keys())
        document_count = len(documents)
        assigned: Counter[str] = Counter()
        for features in documents:
            if cancel_event is not None and cancel_event.is_set():
                raise AnalysisCancelled("Worker lease lost during RSS topic analysis.")
            shared = [feature for feature in features if document_frequency[feature] >= 2]
            if not shared:
                assigned["unclassified"] += 1
                continue
            # Deterministic TF-IDF; modestly prefer a shared phrase over an
            # isolated token, and break ties lexically for reproducible IDs.
            feature = max(
                shared,
                key=lambda item: (
                    features[item] * (log((document_count + 1) / (document_frequency[item] + 1)) + 1)
                    * (1.15 if " " in item else 1.0),
                    " " in item,
                    item,
                ),
            )
            assigned[feature] += 1

        # Bound the dashboard contract. Less frequent groups are summarized
        # under one opaque fallback group rather than dropping articles.
        ranked = sorted(assigned.items(), key=lambda item: (-item[1], item[0]))
        if len(ranked) > MAX_TOPICS:
            retained = ranked[: MAX_TOPICS - 1]
            overflow = sum(count for _, count in ranked[MAX_TOPICS - 1 :])
            assigned = Counter(dict(retained))
            assigned["unclassified"] += overflow

        sample_count = document_count
        exclusions = {item.reason.value: item.count for item in request.preexcluded}
        has_incomplete = unusable_count > 0 or any(
            reason in _INCOMPLETE_REASONS and count > 0
            for reason, count in exclusions.items()
        )
        partial = sample_count < MIN_COMPLETE_ARTICLES or has_incomplete
        limitations = {
            AnalysisLimitation.SUMMARY_ONLY,
            AnalysisLimitation.SAMPLED_DATA_NOT_POPULATION,
        }
        if sample_count < MIN_COMPLETE_ARTICLES:
            limitations.add(AnalysisLimitation.SMALL_SAMPLE)
        if has_incomplete:
            limitations.add(AnalysisLimitation.SOURCE_COVERAGE_INCOMPLETE)

        topics = [
            TopicValue(
                topic_id=_topic_id(feature),
                sample_count=count,
                sample_share=count / sample_count,
            )
            for feature, count in sorted(assigned.items(), key=lambda item: (-item[1], item[0]))
        ]
        return NewsRssTopicResult(
            metadata=AnalysisResultMetadata(
                subject_index=request.scope.subject_index,
                subject_name=request.scope.subject_name,
                time_window=request.scope.time_window,
                status=AnalysisRunStatus.PARTIAL if partial else AnalysisRunStatus.SUCCESS,
                content_basis=ContentBasis.NEWS_RSS_SUMMARY,
                method=METHOD,
                version=VERSION,
                sample_count=sample_count,
                records_seen=records_seen,
                coverage=AnalysisCoverage.PARTIAL if partial else AnalysisCoverage.COMPLETE,
                limitations=sorted(limitations, key=lambda item: item.value),
            ),
            topics=topics,
        )
