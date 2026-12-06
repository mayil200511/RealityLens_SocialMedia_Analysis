"""Offline, subject-scoped News RSS temporal aggregates."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
from threading import Event
from typing import Iterable

from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisLimitation,
    AnalysisResultMetadata,
    AnalysisRunStatus,
    ContentBasis,
    NewsRssSentimentAnalyzerInput,
    NewsRssTopicResult,
    NewsRssTrendResult,
    NewsRssTrendSeries,
    NewsRssTrendSeriesPoint,
)
from app.analysis.news_rss_sentiment import (
    AnalysisCancelled,
    NewsRssVaderSentimentAnalyzer,
)
from app.analysis.news_rss_topics import NewsRssTopicAnalyzer
from app.collections.contracts import NewsRssArticleRecord, SourceOutcomeStatus
from app.collections.preprocessing import clean_text, normalized_text_fingerprint


class TrendAnalysisCancelled(RuntimeError):
    """Raised when the worker lease is lost during temporal aggregation."""


class NewsRssTrendAnalyzer:
    """Analyze publication volume, summary sentiment and selected topic activity.

    Publication dates must be explicitly timezone-aware. The processor supplies
    only subject-scoped summary inputs. Article text and per-article labels are
    transient; output contains aggregate time buckets only.
    """

    METHOD = "rss_daily_weekly_trend_aggregates"
    VERSION = "1.0"
    MIN_HISTORY_BUCKETS = 3
    MIN_HISTORY_ARTICLES = 5

    def __init__(self, sentiment_analyzer=None, topic_analyzer=None) -> None:
        self._sentiment = sentiment_analyzer
        self._topics = topic_analyzer or NewsRssTopicAnalyzer()

    def analyze(
        self,
        request: NewsRssSentimentAnalyzerInput,
        records: Iterable[NewsRssArticleRecord],
        *,
        source_status: SourceOutcomeStatus,
        topic_result: NewsRssTopicResult | None = None,
        cancel_event: Event | None = None,
    ) -> NewsRssTrendResult:
        records = tuple(records)
        self._check_lease(cancel_event)
        record_by_id = {}
        for record in records:
            record_by_id.setdefault(self._sample_id(record), record)
        dated: list[tuple[object, NewsRssArticleRecord, date]] = []
        missing_timestamps = 0
        seen_fingerprint: set[str] = set()
        duplicates = sum(
            item.count for item in request.preexcluded if item.reason.value == "duplicate"
        )
        for sample in request.samples:
            self._check_lease(cancel_event)
            record = record_by_id.get(sample.article_id)
            if record is None:
                missing_timestamps += 1
                continue
            text = clean_text(" ".join(part for part in (record.title or "", record.description or "") if part))
            fingerprint = normalized_text_fingerprint(text)
            if fingerprint in seen_fingerprint:
                duplicates += 1
                continue
            seen_fingerprint.add(fingerprint)
            published = record.published_at
            if published is None or published.tzinfo is None or published.utcoffset() is None:
                missing_timestamps += 1
                continue
            dated.append((sample, record, published.astimezone(timezone.utc).date()))

        if not dated:
            return self._unavailable(request, len(records), missing_timestamps, duplicates)
        start_date = min(item[2] for item in dated)
        end_date = max(item[2] for item in dated)
        granularity = "day" if (end_date - start_date).days <= 31 else "week"
        bucket_dates = self._bucket_dates(start_date, end_date, granularity)
        bucket_articles: dict[date, list[tuple[object, NewsRssArticleRecord, date]]] = defaultdict(list)
        for item in dated:
            bucket_articles[self._bucket(item[2], granularity)].append(item)

        if len(bucket_dates) < self.MIN_HISTORY_BUCKETS or len(dated) < self.MIN_HISTORY_ARTICLES:
            return self._unavailable(
                request, len(records), missing_timestamps, duplicates,
                sample_count=len(dated),
                extra_limitations=[AnalysisLimitation.SMALL_SAMPLE],
            )

        self._check_lease(cancel_event)
        sentiment_analyzer = self._sentiment
        if sentiment_analyzer is None:
            sentiment_analyzer = NewsRssVaderSentimentAnalyzer()
            self._sentiment = sentiment_analyzer
        try:
            observations = sentiment_analyzer.classify_timed_samples(request, cancel_event=cancel_event)
        except AnalysisCancelled as exc:
            raise TrendAnalysisCancelled("Worker lease lost during RSS trend sentiment scoring.") from exc
        label_by_id = {item.article_id: item.label for item in observations}
        valid_ids = {item[0].article_id for item in dated}
        sentiment_labels = {article_id: label for article_id, label in label_by_id.items() if article_id in valid_ids}
        sentiment_by_bucket: dict[date, Counter[str]] = defaultdict(Counter)
        for sample, _record, published_date in dated:
            label = sentiment_labels.get(sample.article_id)
            if label:
                sentiment_by_bucket[self._bucket(published_date, granularity)][label] += 1

        coverage_points: list[NewsRssTrendSeriesPoint] = []
        sentiment_points: dict[str, list[NewsRssTrendSeriesPoint]] = {
            "positive": [], "neutral": [], "negative": []
        }
        for period in bucket_dates:
            self._check_lease(cancel_event)
            bucket_items = bucket_articles.get(period, [])
            coverage_count = len(bucket_items)
            coverage_points.append(self._point(period, granularity, coverage_count, coverage_count, coverage_count))
            labels = sentiment_by_bucket.get(period, Counter())
            scored = sum(labels.values())
            if scored:
                for label in sentiment_points:
                    count = labels[label]
                    sentiment_points[label].append(
                        self._point(period, granularity, scored, count, count / scored)
                    )

        series = [NewsRssTrendSeries(
            metric="coverage_article_count",
            direction=self._direction(coverage_points, share=False, include_empty=True),
            points=coverage_points,
        )]
        for label, points in sentiment_points.items():
            if points:
                series.append(NewsRssTrendSeries(
                    metric=f"sentiment_{label}_share",
                    direction=self._direction(points, share=True),
                    points=points,
                ))

        # Topic time series are emitted only if the user also selected Topic
        # Analysis and that aggregate result contains topic IDs. Re-running the
        # existing deterministic grouping per period gives those same opaque IDs.
        topic_ids = {item.topic_id for item in topic_result.topics} if topic_result else set()
        if topic_ids:
            per_topic: dict[str, dict[date, int]] = {topic_id: {} for topic_id in topic_ids}
            for period in bucket_dates:
                self._check_lease(cancel_event)
                bucket_samples = [item[0] for item in bucket_articles.get(period, [])]
                if not bucket_samples:
                    continue
                scoped = request.model_copy(update={"samples": bucket_samples})
                bucket_topics = self._topics.analyze(scoped, cancel_event=cancel_event)
                for value in bucket_topics.topics:
                    if value.topic_id in per_topic:
                        per_topic[value.topic_id][period] = value.sample_count
            for topic_id, count_by_date in per_topic.items():
                points = [
                    self._point(period, granularity, len(bucket_articles.get(period, [])), count, count)
                    for period in bucket_dates
                    for count in [count_by_date.get(period, 0)]
                ]
                series.append(NewsRssTrendSeries(
                    metric="topic_article_count",
                    topic_id=topic_id,
                    direction=self._direction(points, share=False, include_empty=True),
                    points=points,
                ))

        partial = (
            source_status == SourceOutcomeStatus.PARTIAL
            or missing_timestamps > 0
            or len(sentiment_labels) < len(dated)
            or any(item.direction == "insufficient_history" for item in series)
        )
        limitations = {AnalysisLimitation.SAMPLED_DATA_NOT_POPULATION}
        if source_status == SourceOutcomeStatus.PARTIAL:
            limitations.add(AnalysisLimitation.SOURCE_COVERAGE_INCOMPLETE)
        if missing_timestamps:
            limitations.add(AnalysisLimitation.HISTORICAL_WINDOW_UNAVAILABLE)
        if len(sentiment_labels) < len(dated):
            limitations.add(AnalysisLimitation.LANGUAGE_OR_MODEL_LIMITATIONS)
        return NewsRssTrendResult(
            metadata=AnalysisResultMetadata(
                subject_index=request.scope.subject_index,
                subject_name=request.scope.subject_name,
                time_window=None,
                status=AnalysisRunStatus.PARTIAL if partial else AnalysisRunStatus.SUCCESS,
                content_basis=ContentBasis.NEWS_RSS_SUMMARY_METADATA,
                method=self.METHOD,
                version=self.VERSION,
                sample_count=len(dated),
                records_seen=len(records),
                coverage=AnalysisCoverage.PARTIAL if partial else AnalysisCoverage.COMPLETE,
                limitations=sorted(limitations, key=lambda value: value.value),
            ),
            granularity=granularity,
            missing_timestamp_count=missing_timestamps,
            duplicate_count=duplicates,
            series=series,
        )

    def _unavailable(
        self, request, records_seen: int, missing: int, duplicates: int,
        *, sample_count: int = 0, extra_limitations=(),
    ) -> NewsRssTrendResult:
        limitations = {AnalysisLimitation.HISTORICAL_WINDOW_UNAVAILABLE, *extra_limitations}
        if sample_count and sample_count < self.MIN_HISTORY_ARTICLES:
            limitations.add(AnalysisLimitation.SMALL_SAMPLE)
        return NewsRssTrendResult(
            metadata=AnalysisResultMetadata(
                subject_index=request.scope.subject_index,
                subject_name=request.scope.subject_name,
                time_window=None,
                status=AnalysisRunStatus.UNAVAILABLE,
                content_basis=ContentBasis.NEWS_RSS_SUMMARY_METADATA,
                method=None,
                version=None,
                sample_count=0,
                records_seen=records_seen,
                coverage=AnalysisCoverage.UNAVAILABLE,
                limitations=sorted(limitations, key=lambda value: value.value),
            ),
            missing_timestamp_count=missing,
            duplicate_count=duplicates,
        )

    @staticmethod
    def _sample_id(record: NewsRssArticleRecord) -> str:
        stable = record.guid or record.article_url
        if stable:
            return "rss:" + sha256(f"{record.feed_url}\0{stable}".encode("utf-8")).hexdigest()
        fingerprint = normalized_text_fingerprint(clean_text(" ".join(
            part for part in (record.title or "", record.description or "") if part
        )))
        return "summary:" + fingerprint

    @staticmethod
    def _bucket(day: date, granularity: str) -> date:
        return day if granularity == "day" else day - timedelta(days=day.weekday())

    @classmethod
    def _bucket_dates(cls, start: date, end: date, granularity: str) -> list[date]:
        first = cls._bucket(start, granularity)
        last = cls._bucket(end, granularity)
        step = timedelta(days=1 if granularity == "day" else 7)
        values = []
        current = first
        while current <= last:
            values.append(current)
            current += step
        return values

    @staticmethod
    def _point(period: date, granularity: str, sample_count: int, article_count: int, value: float) -> NewsRssTrendSeriesPoint:
        start = datetime.combine(period, time.min, tzinfo=timezone.utc)
        end = start + timedelta(days=1 if granularity == "day" else 7)
        return NewsRssTrendSeriesPoint(
            bucket_start=start, bucket_end=end, sample_count=sample_count,
            article_count=article_count, value=float(value),
        )

    @classmethod
    def _direction(cls, points: list[NewsRssTrendSeriesPoint], *, share: bool, include_empty: bool = False) -> str:
        populated = [point.value for point in points if include_empty or point.sample_count > 0]
        if len(populated) < cls.MIN_HISTORY_BUCKETS:
            return "insufficient_history"
        midpoint = len(populated) // 2
        earlier = sum(populated[:midpoint]) / midpoint
        later_values = populated[midpoint:]
        later = sum(later_values) / len(later_values)
        delta = later - earlier
        if share:
            threshold = 0.10
            if delta >= threshold:
                return "increasing"
            if delta <= -threshold:
                return "decreasing"
        else:
            if earlier == 0 and later > 0:
                return "increasing"
            if earlier > 0 and later >= earlier * 1.15:
                return "increasing"
            if earlier > 0 and later <= earlier * 0.85:
                return "decreasing"
        return "stable"

    @staticmethod
    def _check_lease(cancel_event: Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise TrendAnalysisCancelled("Worker lease lost during RSS trend analysis.")
