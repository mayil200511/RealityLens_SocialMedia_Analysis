"""Temporary, source-specific aggregation of News RSS coverage metadata."""

from __future__ import annotations

from collections import Counter
from datetime import date, timezone
from hashlib import sha256
from threading import Event
from typing import Iterable
from urllib.parse import urlsplit, urlunsplit

from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisKind,
    AnalysisLimitation,
    AnalysisResultMetadata,
    AnalysisRunStatus,
    ContentBasis,
    NewsRssCoverageDateBucket,
    NewsRssCoverageResult,
    NewsRssPublisherCoverage,
)
from app.collections.contracts import NewsRssArticleRecord, SourceOutcomeStatus
from app.collections.preprocessing import clean_text, normalized_text_fingerprint, relevance_for_subjects
from app.schemas.query_understanding import QuerySubject


class CoverageAnalysisCancelled(RuntimeError):
    """Raised when the job lease is lost during coverage aggregation."""


class NewsRssCoverageAnalyzer:
    """Counts relevant RSS articles by publisher and valid publication date.

    Only title and description are read for subject relevance. `full_text` and
    `retrieved_at` are deliberately excluded from the analysis.
    """

    METHOD = "rss_metadata_coverage"
    VERSION = "1.0"

    def analyze(
        self,
        records: Iterable[NewsRssArticleRecord],
        subject: QuerySubject,
        *,
        subject_index: int,
        source_status: SourceOutcomeStatus = SourceOutcomeStatus.SUCCESS,
        cancel_event: Event | None = None,
    ) -> NewsRssCoverageResult:
        records = tuple(records)
        publisher_counts: Counter[str] = Counter()
        publisher_labels: dict[str, str] = {}
        dates: list[date] = []
        seen_ids: set[str] = set()
        seen_urls: set[str] = set()
        seen_text: set[str] = set()
        duplicates = empty = irrelevant = missing_publisher = missing_timestamp = 0
        unique_count = 0

        for record in records:
            self._check_cancel(cancel_event)
            title = clean_text(record.title)
            summary = clean_text(record.description)
            projected = " ".join(part for part in (title, summary) if part)
            if not projected:
                empty += 1
                continue

            guid = clean_text(record.guid).casefold() if record.guid else ""
            url = self._canonical_url(record.article_url)
            fingerprint = normalized_text_fingerprint(projected)
            if (guid and guid in seen_ids) or (url and url in seen_urls) or fingerprint in seen_text:
                duplicates += 1
                continue
            if guid:
                seen_ids.add(guid)
            if url:
                seen_urls.add(url)
            seen_text.add(fingerprint)

            if not relevance_for_subjects(projected, (subject,)):
                irrelevant += 1
                continue

            unique_count += 1
            publisher = clean_text(record.publisher)[:200] if record.publisher else ""
            if publisher:
                key = publisher.casefold()
                publisher_labels.setdefault(key, publisher)
                publisher_counts[key] += 1
            else:
                missing_publisher += 1
                publisher_counts["unknown publisher"] += 1

            published = record.published_at
            if published is not None and published.tzinfo is not None and published.utcoffset() is not None:
                dates.append(published.astimezone(timezone.utc).date())
            else:
                missing_timestamp += 1

        self._check_cancel(cancel_event)
        dated_count = len(dates)
        buckets: list[NewsRssCoverageDateBucket] = []
        granularity: str | None = None
        enough_dates = dated_count >= 3 and len(set(dates)) >= 2
        if enough_dates:
            span = (max(dates) - min(dates)).days
            granularity = "day" if span <= 31 else "week"
            grouped: Counter[date] = Counter()
            for item in dates:
                bucket = item if granularity == "day" else date.fromordinal(item.toordinal() - item.weekday())
                grouped[bucket] += 1
            buckets = [NewsRssCoverageDateBucket(period_start=period, article_count=count)
                       for period, count in sorted(grouped.items())]

        limitations: set[AnalysisLimitation] = set()
        if source_status == SourceOutcomeStatus.PARTIAL:
            limitations.add(AnalysisLimitation.SOURCE_COVERAGE_INCOMPLETE)
        if missing_timestamp or not enough_dates:
            limitations.add(AnalysisLimitation.HISTORICAL_WINDOW_UNAVAILABLE)
        if missing_publisher:
            limitations.add(AnalysisLimitation.MISSING_SOURCE_METADATA)

        if unique_count == 0 and source_status == SourceOutcomeStatus.FAILED:
            status, coverage, method, version = (
                AnalysisRunStatus.FAILED, AnalysisCoverage.UNAVAILABLE, None, None
            )
        elif unique_count == 0:
            status, coverage, method, version = (
                AnalysisRunStatus.UNAVAILABLE, AnalysisCoverage.UNAVAILABLE, None, None
            )
        elif source_status == SourceOutcomeStatus.FAILED:
            status, coverage, method, version = (
                AnalysisRunStatus.FAILED, AnalysisCoverage.UNAVAILABLE, None, None
            )
        elif (
            source_status == SourceOutcomeStatus.SUCCESS
            and not missing_publisher and not missing_timestamp and enough_dates
        ):
            status, coverage, method, version = (
                AnalysisRunStatus.SUCCESS, AnalysisCoverage.COMPLETE, self.METHOD, self.VERSION
            )
        else:
            status, coverage, method, version = (
                AnalysisRunStatus.PARTIAL, AnalysisCoverage.PARTIAL, self.METHOD, self.VERSION
            )

        publishers_sorted = sorted(publisher_counts.items(), key=lambda pair: (-pair[1], pair[0]))
        if len(publishers_sorted) > 100:
            remainder = publishers_sorted[99:]
            publisher_counts["other publishers"] = sum(count for _, count in remainder)
            publisher_labels["other publishers"] = "Other publishers"
            publishers_sorted = publishers_sorted[:99] + [("other publishers", publisher_counts["other publishers"])]
        publishers = [
            NewsRssPublisherCoverage(
                publisher_id="publisher_" + sha256(key.encode("utf-8")).hexdigest()[:16],
                publisher_name=("Unknown publisher" if key == "unknown publisher" else publisher_labels.get(key, key)[:200]),
                article_count=count,
                article_share=round(count / unique_count, 2),
                rank=rank,
            )
            for rank, (key, count) in enumerate(publishers_sorted, 1)
        ]
        # Rounding each category independently can exceed the contract's total
        # tolerance for many publishers; retain full precision in persistence.
        publishers = [item.model_copy(update={"article_share": item.article_count / unique_count}) for item in publishers]

        return NewsRssCoverageResult(
            metadata=AnalysisResultMetadata(
                subject_index=subject_index,
                subject_name=subject.name,
                time_window=None,
                status=status,
                content_basis=ContentBasis.NEWS_RSS_METADATA,
                method=method,
                version=version,
                sample_count=unique_count if status in (AnalysisRunStatus.SUCCESS, AnalysisRunStatus.PARTIAL) else 0,
                records_seen=len(records),
                coverage=coverage,
                limitations=sorted(limitations, key=lambda value: value.value),
            ),
            publishers=publishers if unique_count else [],
            dated_article_count=dated_count if unique_count else 0,
            missing_publisher_count=missing_publisher if unique_count else 0,
            missing_timestamp_count=missing_timestamp if unique_count else 0,
            duplicate_count=duplicates,
            empty_count=empty,
            irrelevant_count=irrelevant,
            date_granularity=granularity if unique_count else None,
            date_buckets=buckets if unique_count else [],
        )

    @staticmethod
    def _check_cancel(cancel_event: Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise CoverageAnalysisCancelled("Worker lease lost during RSS coverage analysis.")

    @staticmethod
    def _canonical_url(value: str | None) -> str | None:
        if not value:
            return None
        try:
            parts = urlsplit(value.strip())
            if not parts.scheme or not parts.netloc:
                return value.strip().casefold()
            host = (parts.hostname or "").casefold()
            port = parts.port
            netloc = host if port is None or (parts.scheme.casefold(), port) in {("https", 443), ("http", 80)} else f"{host}:{port}"
            return urlunsplit((parts.scheme.casefold(), netloc, parts.path.rstrip("/"), parts.query, ""))
        except ValueError:
            return value.strip().casefold()
