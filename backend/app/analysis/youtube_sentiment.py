"""English-only, local VADER sentiment for temporary YouTube comments."""

from __future__ import annotations

from collections import Counter
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version as package_version
import importlib.util
import json
import math
import os
from pathlib import Path
import re
from threading import Event
from typing import Sequence
import unicodedata

from app.analysis.contracts import (
    AnalysisCoverage,
    AnalysisExclusionCount,
    AnalysisExclusionReason,
    AnalysisKind,
    AnalysisLimitation,
    AnalysisResultMetadata,
    AnalysisRunStatus,
    AnalysisScope,
    ContentBasis,
    SentimentClassProbabilities,
    SentimentDistribution,
    SentimentChartCategory,
    SentimentChartDistribution,
    YouTubeCommentProcessingSummary,
    YouTubeSentimentVideoSummary,
    YouTubeCommentSample,
    YouTubeCommentInputExclusion,
    YouTubeCommentSentimentTrace,
    YouTubeIndicSentimentResult,
    YouTubeLanguageCount,
    YouTubeSentimentProcessingStatus,
    YouTubeSentimentAnalyzerInput,
    YouTubeSentimentResult,
)
from app.analysis.news_rss_sentiment import (
    AnalysisCancelled,
    LanguageDecision,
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
)
from app.collections.contracts import YouTubeCommentRecord, YouTubeVideoRecord
from app.collections.preprocessing import preprocess_records
from app.schemas.query_understanding import QuerySubject

_WORD_PATTERN = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*", re.UNICODE)
MAX_YOUTUBE_ANALYZER_SAMPLES = 500
INDIC_MODEL_NAME = "cbx-indic-sentiment-classifier-36M"
INDIC_MODEL_PATH = Path(__file__).resolve().parents[3] / "models" / "sentiment" / "indic_sentiment_36m"
INDIC_MIN_CONFIDENCE = 0.55
INDIC_MIN_MARGIN = 0.10
INDIC_SUPPORTED_LANGUAGES = {"en", "eng", "hi", "bn", "mr", "ta", "te", "kn", "ml", "gu", "pa", "or", "as", "ur"}


def _contains_non_latin_script(text: str) -> bool:
    for character in text:
        if not character.isalpha():
            continue
        if "LATIN" not in unicodedata.name(character, ""):
            return True
    return False


def _version(distribution: str) -> str:
    try:
        return package_version(distribution)
    except PackageNotFoundError:
        return "unknown"


@lru_cache(maxsize=1)
def load_indic_36m_classifier(model_path: str | Path = INDIC_MODEL_PATH):
    """Load only the checked-in local model, once per process, pinned to CPU."""
    path = Path(model_path).resolve()
    required = ("cbx_config.json", "config.json", "model.safetensors", "tokenizer.json", "tokenizer_config.json")
    missing = [name for name in required if not (path / name).is_file()]
    if missing:
        raise RuntimeError(f"Local Indic 36M model files are missing: {', '.join(missing)}")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    spec = importlib.util.spec_from_file_location("realitylens_cbx_indic_sentiment", path / "cbx_sentiment.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not load the local Indic 36M inference module.")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    classifier = module.SentimentClassifier(str(path), device="cpu")
    if str(classifier.device) != "cpu":
        raise RuntimeError("Indic 36M inference must run on CPU.")
    return classifier


def build_youtube_sentiment_inputs(
    comments: Sequence[YouTubeCommentRecord],
    subjects: Sequence[QuerySubject],
    *,
    cancel_event: Event | None = None,
    videos: Sequence[YouTubeVideoRecord] = (),
) -> dict[int, YouTubeSentimentAnalyzerInput]:
    """Clean, deduplicate and independently subject-filter temporary comments."""
    requests: dict[int, YouTubeSentimentAnalyzerInput] = {}
    for subject_index, subject in enumerate(subjects):
        prepared = preprocess_records(comments, (subject,), cancel_event, parent_records=videos)
        exclusions: Counter[AnalysisExclusionReason] = Counter()
        exclusions[AnalysisExclusionReason.EMPTY_TEXT] += prepared.dropped_empty
        exclusions[AnalysisExclusionReason.DUPLICATE] += prepared.dropped_duplicates
        exclusions[AnalysisExclusionReason.IRRELEVANT] += prepared.dropped_irrelevant
        exclusions[AnalysisExclusionReason.RELEVANCE_UNCERTAIN] += prepared.dropped_uncertain
        samples: list[YouTubeCommentSample] = []
        # Each preprocessing call receives a one-subject tuple, so its decision
        # index is local zero even when the analyzer request uses a global index.
        comment_exclusions = _comment_input_exclusions(prepared.decisions, 0)
        for record in prepared.records:
            if cancel_event is not None and cancel_event.is_set():
                raise AnalysisCancelled("Worker lease lost while building YouTube sentiment inputs.")
            subject_match = next((item for item in record.relevance
                                  if item.classification.value in {"DIRECT", "CONTEXTUAL"}), None)
            if subject_match is None:
                exclusions[AnalysisExclusionReason.IRRELEVANT] += 1
                continue
            comment = record.source_record
            if not isinstance(comment, YouTubeCommentRecord):
                continue
            if len(samples) >= MAX_YOUTUBE_ANALYZER_SAMPLES:
                exclusions[AnalysisExclusionReason.SAMPLE_LIMIT] += 1
                comment_exclusions.append(YouTubeCommentInputExclusion(
                    comment_id=comment.comment_id, video_id=comment.video_id,
                    reason=AnalysisExclusionReason.SAMPLE_LIMIT,
                ))
                continue
            samples.append(YouTubeCommentSample(
                comment_id=comment.comment_id,
                video_id=comment.video_id,
                text=record.text,
                original_text=comment.text,
                published_at=record.timestamp,
                subject_index=subject_index,
                matched_aspects=list(subject_match.matched_aspects),
                relevance_status=subject_match.classification.value,
                relevance_reason=subject_match.reason,
            ))
        requests[subject_index] = YouTubeSentimentAnalyzerInput(
            scope=AnalysisScope(
                subject_index=subject_index,
                subject_name=subject.name,
                matched_aspects=list(subject.aspects),
            ),
            samples=samples,
            preexcluded=[
                AnalysisExclusionCount(reason=reason, count=count)
                for reason, count in sorted(exclusions.items(), key=lambda item: item[0].value)
                if count
            ],
            comment_exclusions=comment_exclusions,
        )
    return requests


def _comment_input_exclusions(decisions, subject_index: int = 0) -> list[YouTubeCommentInputExclusion]:
    excluded: list[YouTubeCommentInputExclusion] = []
    seen_ids: set[str] = set()
    for decision in decisions:
        if decision.record_type != "comment" or not decision.provider_id or not decision.video_id:
            continue
        if decision.provider_id in seen_ids:
            continue
        seen_ids.add(decision.provider_id)
        if decision.disposition == "accepted":
            continue
        relevance = next((item for item in decision.relevance if item.subject_index == subject_index), None)
        if decision.reason == "duplicate_platform_comment_id":
            reason = AnalysisExclusionReason.DUPLICATE
        elif decision.reason == "empty_after_cleaning":
            reason = AnalysisExclusionReason.EMPTY_TEXT
        else:
            reason = (AnalysisExclusionReason.RELEVANCE_UNCERTAIN
                      if relevance and relevance.classification.value == "UNCERTAIN"
                      else AnalysisExclusionReason.IRRELEVANT)
        excluded.append(YouTubeCommentInputExclusion(
            comment_id=decision.provider_id, video_id=decision.video_id, reason=reason,
            relevance_status=(relevance.classification.value if relevance and
                              relevance.classification.value in {"UNCERTAIN", "IRRELEVANT"} else None),
            relevance_reason=relevance.reason if relevance else decision.reason,
        ))
    return excluded


class YouTubeCommentSentimentAnalyzer:
    """Apply the RSS analyzer's English gates and VADER thresholds to comments."""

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
            raise ValueError("Minimum comment length must be positive.")
        if not 0 <= minimum_language_confidence <= 1 or not 0 <= minimum_language_margin <= 1:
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
            f"vader-sentiment-{_version('vader-sentiment')}"
            f"+lingua-language-detector-{_version('lingua-language-detector')}"
        )

    @staticmethod
    def _trace(
        *, comment_id, video_id, subject_index, status, reason, model, version,
        label=None, probabilities=None, relevance_status=None, relevance_reason=None,
    ):
        return YouTubeCommentSentimentTrace(
            comment_id=comment_id, video_id=video_id, subject_index=subject_index,
            label=label, probabilities=probabilities, model=model, version=version,
            status=status, reason=reason, relevance_status=relevance_status,
            relevance_reason=relevance_reason,
        )

    def analyze(
        self, request: YouTubeSentimentAnalyzerInput, *, cancel_event: Event | None = None
    ) -> YouTubeSentimentResult:
        exclusions: Counter[AnalysisExclusionReason] = Counter(
            {item.reason: item.count for item in request.preexcluded}
        )
        counts: Counter[str] = Counter()
        seen_ids: set[str] = set()
        traces: list[YouTubeCommentSentimentTrace] = []
        scored = 0
        model = "vader-sentiment"
        version = self._version
        for excluded in request.comment_exclusions:
            if excluded.comment_id in seen_ids:
                continue
            seen_ids.add(excluded.comment_id)
            status = (YouTubeSentimentProcessingStatus.UNCERTAIN
                      if excluded.reason == AnalysisExclusionReason.RELEVANCE_UNCERTAIN else
                      YouTubeSentimentProcessingStatus.UNSUPPORTED
                      if excluded.reason == AnalysisExclusionReason.UNSUPPORTED_LANGUAGE else
                      YouTubeSentimentProcessingStatus.EXCLUDED)
            traces.append(self._trace(
                comment_id=excluded.comment_id, video_id=excluded.video_id,
                subject_index=request.scope.subject_index, status=status, reason=excluded.reason,
                model=model, version=version, relevance_status=excluded.relevance_status,
                relevance_reason=excluded.relevance_reason,
            ))
        for sample in request.samples:
            if cancel_event is not None and cancel_event.is_set():
                raise AnalysisCancelled("Worker lease lost during YouTube sentiment analysis.")
            text = sample.text.strip()
            words = _WORD_PATTERN.findall(text)
            if not text:
                exclusions[AnalysisExclusionReason.EMPTY_TEXT] += 1
                traces.append(self._trace(comment_id=sample.comment_id, video_id=sample.video_id,
                    subject_index=sample.subject_index, status=YouTubeSentimentProcessingStatus.EXCLUDED,
                    reason=AnalysisExclusionReason.EMPTY_TEXT, model=model, version=version,
                    relevance_status=sample.relevance_status, relevance_reason=sample.relevance_reason))
                continue
            if len(text) < self._minimum_characters or len(words) < self._minimum_words:
                exclusions[AnalysisExclusionReason.TOO_SHORT] += 1
                traces.append(self._trace(comment_id=sample.comment_id, video_id=sample.video_id,
                    subject_index=sample.subject_index, status=YouTubeSentimentProcessingStatus.EXCLUDED,
                    reason=AnalysisExclusionReason.TOO_SHORT, model=model, version=version,
                    relevance_status=sample.relevance_status, relevance_reason=sample.relevance_reason))
                continue
            identity = sample.comment_id
            if identity in seen_ids:
                exclusions[AnalysisExclusionReason.DUPLICATE] += 1
                continue
            seen_ids.add(identity)
            decision = self._language_detector.detect(text)
            if (decision.language is None or decision.confidence < self._minimum_language_confidence
                    or decision.margin < self._minimum_language_margin):
                exclusions[AnalysisExclusionReason.LANGUAGE_UNCERTAIN] += 1
                traces.append(self._trace(comment_id=sample.comment_id, video_id=sample.video_id,
                    subject_index=sample.subject_index, status=YouTubeSentimentProcessingStatus.UNCERTAIN,
                    reason=AnalysisExclusionReason.LANGUAGE_UNCERTAIN, model=model, version=version,
                    relevance_status=sample.relevance_status, relevance_reason=sample.relevance_reason))
                continue
            if decision.language.casefold() not in {"en", "eng", "english"}:
                exclusions[AnalysisExclusionReason.UNSUPPORTED_LANGUAGE] += 1
                traces.append(self._trace(comment_id=sample.comment_id, video_id=sample.video_id,
                    subject_index=sample.subject_index, status=YouTubeSentimentProcessingStatus.UNSUPPORTED,
                    reason=AnalysisExclusionReason.UNSUPPORTED_LANGUAGE, model=model, version=version,
                    relevance_status=sample.relevance_status, relevance_reason=sample.relevance_reason))
                continue
            try:
                raw_scores = self._scorer.polarity_scores(text)
                compound = float(raw_scores["compound"])
                if not math.isfinite(compound) or not -1 <= compound <= 1:
                    raise ValueError("Invalid VADER compound score.")
                label = ("positive" if compound >= POSITIVE_COMPOUND_THRESHOLD else
                         "negative" if compound <= NEGATIVE_COMPOUND_THRESHOLD else "neutral")
                probabilities = None
                if all(key in raw_scores for key in ("pos", "neg", "neu")):
                    probabilities = SentimentClassProbabilities(
                        positive=float(raw_scores["pos"]), negative=float(raw_scores["neg"]),
                        neutral=float(raw_scores["neu"]),
                    )
            except Exception:
                exclusions[AnalysisExclusionReason.SCORING_ERROR] += 1
                traces.append(self._trace(comment_id=sample.comment_id, video_id=sample.video_id,
                    subject_index=sample.subject_index, status=YouTubeSentimentProcessingStatus.FAILED,
                    reason=AnalysisExclusionReason.SCORING_ERROR, model=model, version=version,
                    relevance_status=sample.relevance_status, relevance_reason=sample.relevance_reason))
                continue
            counts[label] += 1
            scored += 1
            traces.append(self._trace(comment_id=sample.comment_id, video_id=sample.video_id,
                subject_index=sample.subject_index, status=YouTubeSentimentProcessingStatus.SCORED,
                reason=None, model=model, version=version, label=label, probabilities=probabilities,
                relevance_status=sample.relevance_status, relevance_reason=sample.relevance_reason))

        records_seen = len(request.samples) + sum(item.count for item in request.preexcluded)
        if scored == 0:
            status, coverage, method, version = AnalysisRunStatus.UNAVAILABLE, AnalysisCoverage.UNAVAILABLE, None, None
        elif scored < MIN_COMPLETE_ARTICLES or exclusions:
            status, coverage, method, version = AnalysisRunStatus.PARTIAL, AnalysisCoverage.PARTIAL, "vader_compound_three_class", self._version
        else:
            status, coverage, method, version = AnalysisRunStatus.SUCCESS, AnalysisCoverage.COMPLETE, "vader_compound_three_class", self._version
        limitations = {AnalysisLimitation.SAMPLED_DATA_NOT_POPULATION}
        if 0 < scored < MIN_COMPLETE_ARTICLES:
            limitations.add(AnalysisLimitation.SMALL_SAMPLE)
        if exclusions:
            limitations.add(AnalysisLimitation.SOURCE_COVERAGE_INCOMPLETE)
        if exclusions[AnalysisExclusionReason.LANGUAGE_UNCERTAIN] or exclusions[AnalysisExclusionReason.UNSUPPORTED_LANGUAGE] or exclusions[AnalysisExclusionReason.SCORING_ERROR]:
            limitations.add(AnalysisLimitation.LANGUAGE_OR_MODEL_LIMITATIONS)
        distribution = SentimentDistribution(
            positive_count=counts["positive"], neutral_count=counts["neutral"], negative_count=counts["negative"],
            positive_share=counts["positive"] / scored,
            neutral_share=counts["neutral"] / scored,
            negative_share=counts["negative"] / scored,
        ) if scored else None
        chart_distribution = _chart_distribution(counts, scored)
        processing_summary = _processing_summary(request, traces, exclusions, scored)
        per_video = _per_video_sentiment(traces)
        return YouTubeSentimentResult(
            metadata=AnalysisResultMetadata(
                subject_index=request.scope.subject_index,
                subject_name=request.scope.subject_name,
                status=status,
                content_basis=ContentBasis.YOUTUBE_COMMENT,
                method=method,
                version=version,
                sample_count=scored,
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
            comment_results=traces,
            chart_distribution=chart_distribution,
            per_video=per_video,
            processing_summary=processing_summary,
        )


def _chart_distribution(counts: Counter[str], denominator: int) -> SentimentChartDistribution | None:
    if denominator < 1:
        return None
    return SentimentChartDistribution(
        denominator=denominator,
        categories=[SentimentChartCategory(
            label=label, count=counts[label], percentage=counts[label] / denominator * 100,
        ) for label in ("positive", "negative", "neutral")],
    )


def _per_video_sentiment(traces: Sequence[YouTubeCommentSentimentTrace]) -> list[YouTubeSentimentVideoSummary]:
    grouped: dict[str, Counter[str]] = {}
    for trace in traces:
        if trace.status == YouTubeSentimentProcessingStatus.SCORED:
            grouped.setdefault(trace.video_id, Counter())[trace.label] += 1
    output = []
    for video_id, counts in sorted(grouped.items()):
        denominator = sum(counts.values())
        distribution = _chart_distribution(counts, denominator)
        if distribution is not None:
            output.append(YouTubeSentimentVideoSummary(video_id=video_id, distribution=distribution))
    return output


def _processing_summary(request, traces, exclusions, scored):
    records_seen = len(request.samples) + sum(item.count for item in request.preexcluded)
    outcomes = Counter(item.status for item in traces)
    uncertain = min(records_seen - scored, outcomes[YouTubeSentimentProcessingStatus.UNCERTAIN])
    excluded = min(records_seen - scored - uncertain, outcomes[YouTubeSentimentProcessingStatus.EXCLUDED])
    unsupported = min(records_seen - scored - uncertain - excluded,
                      outcomes[YouTubeSentimentProcessingStatus.UNSUPPORTED])
    failed = min(records_seen - scored - uncertain - excluded - unsupported,
                 outcomes[YouTubeSentimentProcessingStatus.FAILED])
    unscored = records_seen - scored - uncertain - excluded - unsupported - failed
    relevance = Counter({"direct": 0, "contextual": 0, "uncertain": 0, "irrelevant": 0})
    for trace in traces:
        if trace.relevance_status:
            relevance[trace.relevance_status.casefold()] += 1
    return YouTubeCommentProcessingSummary(
        records_seen=records_seen, scored_count=scored, uncertain_count=uncertain,
        excluded_count=excluded, unsupported_count=unsupported, failed_count=failed,
        unscored_count=unscored,
        relevance_counts=dict(relevance),
        exclusion_counts=[
            AnalysisExclusionCount(reason=reason, count=count)
            for reason, count in sorted(exclusions.items(), key=lambda item: item[0].value) if count
        ],
    )


class Indic36mYouTubeSentimentAnalyzer:
    """Local CPU-only Indic 36M sentiment; it never falls back to VADER."""

    def __init__(self, classifier=None, language_detector: LanguageDetector | None = None) -> None:
        self._classifier = classifier
        self._language_detector = language_detector or OfflineLinguaLanguageDetector()

    def _model(self):
        if self._classifier is None:
            try:
                self._classifier = load_indic_36m_classifier()
            except ModuleNotFoundError:
                # This isolated loader imports only the optional model stack.
                # Any missing module here means the server install is incomplete.
                raise IndicModelUnavailable("optional_dependencies_missing") from None
            except RuntimeError as exc:
                if str(exc).startswith("Local Indic 36M model files are missing:"):
                    raise IndicModelUnavailable("model_files_missing") from None
                raise IndicModelUnavailable("model_load_failed") from None
            except Exception:
                raise IndicModelUnavailable("model_load_failed") from None
        return self._classifier

    def analyze(
        self, request: YouTubeSentimentAnalyzerInput, *, cancel_event: Event | None = None
    ) -> YouTubeIndicSentimentResult:
        diagnostic_code = None
        try:
            classifier = self._model() if request.samples else None
        except IndicModelUnavailable as exc:
            classifier = None
            diagnostic_code = exc.code
        config_path = INDIC_MODEL_PATH / "cbx_config.json"
        try:
            configured_version = json.loads(config_path.read_text(encoding="utf-8")).get("version", "unknown")
        except (OSError, ValueError):
            configured_version = "unknown"
        model_version = str(classifier.cfg.get("version", configured_version) if classifier else configured_version)
        traces: list[YouTubeCommentSentimentTrace] = []
        exclusions: Counter[AnalysisExclusionReason] = Counter(
            {item.reason: item.count for item in request.preexcluded}
        )
        seen_ids: set[str] = set()

        for excluded in request.comment_exclusions:
            if excluded.comment_id in seen_ids:
                continue
            seen_ids.add(excluded.comment_id)
            status = (YouTubeSentimentProcessingStatus.UNCERTAIN
                      if excluded.reason == AnalysisExclusionReason.RELEVANCE_UNCERTAIN else
                      YouTubeSentimentProcessingStatus.UNSUPPORTED
                      if excluded.reason == AnalysisExclusionReason.UNSUPPORTED_LANGUAGE else
                      YouTubeSentimentProcessingStatus.EXCLUDED)
            traces.append(YouTubeCommentSentimentTrace(
                comment_id=excluded.comment_id, video_id=excluded.video_id,
                subject_index=request.scope.subject_index, model=INDIC_MODEL_NAME,
                version=model_version, status=status, reason=excluded.reason,
                relevance_status=excluded.relevance_status, relevance_reason=excluded.relevance_reason,
            ))

        counts: Counter[str] = Counter()
        language_counts: Counter[str] = Counter()
        scored = 0
        for sample in request.samples:
            if cancel_event is not None and cancel_event.is_set():
                raise AnalysisCancelled("Worker lease lost during Indic 36M YouTube sentiment analysis.")
            if sample.comment_id in seen_ids:
                exclusions[AnalysisExclusionReason.DUPLICATE] += 1
                continue
            seen_ids.add(sample.comment_id)
            text = sample.original_text if sample.original_text is not None else sample.text
            language_code = None
            language_confidence = None
            if diagnostic_code:
                exclusions[AnalysisExclusionReason.MODEL_UNAVAILABLE] += 1
                traces.append(YouTubeCommentSentimentTrace(
                    comment_id=sample.comment_id, video_id=sample.video_id,
                    subject_index=request.scope.subject_index, model=INDIC_MODEL_NAME,
                    version=model_version, status=YouTubeSentimentProcessingStatus.FAILED,
                    reason=AnalysisExclusionReason.MODEL_UNAVAILABLE,
                    relevance_status=sample.relevance_status, relevance_reason=sample.relevance_reason,
                ))
                continue
            if not text.strip():
                reason = AnalysisExclusionReason.EMPTY_TEXT
            elif len(text.strip()) < 8 or len(text.split()) < 2:
                reason = AnalysisExclusionReason.TOO_SHORT
            else:
                try:
                    language = self._language_detector.detect(text)
                    detected = (language.language or "").casefold()
                    language_code = detected or None
                    language_confidence = language.confidence if language_code else None
                    if language_code:
                        language_counts[language_code] += 1
                    if (detected and detected not in INDIC_SUPPORTED_LANGUAGES
                            and _contains_non_latin_script(text)
                            and language.confidence >= 0.85 and language.margin >= 0.40):
                        reason = AnalysisExclusionReason.UNSUPPORTED_LANGUAGE
                    else:
                        reason = None
                except Exception:
                    reason = AnalysisExclusionReason.LANGUAGE_UNCERTAIN
            if reason is not None:
                exclusions[reason] += 1
                traces.append(YouTubeCommentSentimentTrace(
                    comment_id=sample.comment_id, video_id=sample.video_id,
                    subject_index=request.scope.subject_index, model=INDIC_MODEL_NAME,
                    version=model_version,
                    status=(YouTubeSentimentProcessingStatus.UNSUPPORTED
                            if reason == AnalysisExclusionReason.UNSUPPORTED_LANGUAGE else
                            YouTubeSentimentProcessingStatus.UNCERTAIN
                            if reason == AnalysisExclusionReason.LANGUAGE_UNCERTAIN else
                            YouTubeSentimentProcessingStatus.EXCLUDED),
                    reason=reason,
                    detected_language=language_code,
                    language_confidence=language_confidence,
                    relevance_status=sample.relevance_status, relevance_reason=sample.relevance_reason,
                ))
                continue

            try:
                assert classifier is not None
                prediction = classifier.classify(text)
                probabilities = prediction.get("scores")
                expected_labels = ("positive", "negative", "neutral")
                if (not isinstance(prediction, dict) or not isinstance(prediction.get("truncated"), bool)
                        or not isinstance(probabilities, dict) or set(probabilities) != set(expected_labels)
                        or prediction.get("label") not in expected_labels):
                    raise ValueError("Model returned an invalid label/probability structure.")
                values = {label: float(probabilities[label]) for label in expected_labels}
                max_value = max(values.values())
                if (any(not math.isfinite(value) or value < 0 or value > 1 for value in values.values())
                        or abs(sum(values.values()) - 1.0) > 0.002
                        or values[prediction["label"]] != max_value):
                    raise ValueError("Model returned invalid class probabilities.")
                ordered = sorted(values.values(), reverse=True)
                reason = (AnalysisExclusionReason.MODEL_INPUT_TRUNCATED
                          if prediction.get("truncated") else
                          AnalysisExclusionReason.LOW_CONFIDENCE
                          if ordered[0] < INDIC_MIN_CONFIDENCE or ordered[0] - ordered[1] < INDIC_MIN_MARGIN
                          else None)
                if reason is not None:
                    exclusions[reason] += 1
                    traces.append(YouTubeCommentSentimentTrace(
                        comment_id=sample.comment_id, video_id=sample.video_id,
                        subject_index=request.scope.subject_index, model=INDIC_MODEL_NAME,
                        version=model_version, status=YouTubeSentimentProcessingStatus.UNCERTAIN,
                        reason=reason, relevance_status=sample.relevance_status,
                        detected_language=language_code, language_confidence=language_confidence,
                        relevance_reason=sample.relevance_reason,
                    ))
                    continue
                probabilities_model = SentimentClassProbabilities(**values)
                label = prediction["label"]
                counts[label] += 1
                scored += 1
                traces.append(YouTubeCommentSentimentTrace(
                    comment_id=sample.comment_id, video_id=sample.video_id,
                    subject_index=request.scope.subject_index, label=label,
                    probabilities=probabilities_model, model=INDIC_MODEL_NAME,
                    version=model_version, status=YouTubeSentimentProcessingStatus.SCORED,
                    detected_language=language_code, language_confidence=language_confidence,
                    relevance_status=sample.relevance_status, relevance_reason=sample.relevance_reason,
                ))
            except Exception:
                exclusions[AnalysisExclusionReason.MODEL_OUTPUT_INVALID] += 1
                traces.append(YouTubeCommentSentimentTrace(
                    comment_id=sample.comment_id, video_id=sample.video_id,
                    subject_index=request.scope.subject_index, model=INDIC_MODEL_NAME,
                    version=model_version, status=YouTubeSentimentProcessingStatus.FAILED,
                    reason=AnalysisExclusionReason.MODEL_OUTPUT_INVALID,
                    detected_language=language_code, language_confidence=language_confidence,
                    relevance_status=sample.relevance_status, relevance_reason=sample.relevance_reason,
                ))

        records_seen = len(request.samples) + sum(item.count for item in request.preexcluded)
        status = (AnalysisRunStatus.UNAVAILABLE if scored == 0 else
                  AnalysisRunStatus.PARTIAL if scored < MIN_COMPLETE_ARTICLES or exclusions else
                  AnalysisRunStatus.SUCCESS)
        coverage = (AnalysisCoverage.UNAVAILABLE if scored == 0 else
                    AnalysisCoverage.PARTIAL if status == AnalysisRunStatus.PARTIAL else AnalysisCoverage.COMPLETE)
        limitations = {AnalysisLimitation.SAMPLED_DATA_NOT_POPULATION}
        if 0 < scored < MIN_COMPLETE_ARTICLES:
            limitations.add(AnalysisLimitation.SMALL_SAMPLE)
        if exclusions:
            limitations.add(AnalysisLimitation.SOURCE_COVERAGE_INCOMPLETE)
        if any(reason in exclusions for reason in (
            AnalysisExclusionReason.UNSUPPORTED_LANGUAGE,
            AnalysisExclusionReason.LANGUAGE_UNCERTAIN,
            AnalysisExclusionReason.LOW_CONFIDENCE,
            AnalysisExclusionReason.MODEL_INPUT_TRUNCATED,
            AnalysisExclusionReason.MODEL_OUTPUT_INVALID,
        )):
            limitations.add(AnalysisLimitation.LANGUAGE_OR_MODEL_LIMITATIONS)
        distribution = SentimentDistribution(
            positive_count=counts["positive"], neutral_count=counts["neutral"], negative_count=counts["negative"],
            positive_share=counts["positive"] / scored, neutral_share=counts["neutral"] / scored,
            negative_share=counts["negative"] / scored,
        ) if scored else None
        chart_distribution = _chart_distribution(counts, scored)
        processing_summary = _processing_summary(request, traces, exclusions, scored)
        per_video = _per_video_sentiment(traces)
        return YouTubeIndicSentimentResult(
            metadata=AnalysisResultMetadata(
                subject_index=request.scope.subject_index, subject_name=request.scope.subject_name,
                status=status, content_basis=ContentBasis.YOUTUBE_COMMENT,
                method="indic_36m_three_class" if scored else None,
                version=f"{INDIC_MODEL_NAME}-{model_version}" if scored else None,
                sample_count=scored, records_seen=records_seen, coverage=coverage,
                limitations=sorted(limitations, key=lambda item: item.value),
            ),
            distribution=distribution,
            exclusions=[AnalysisExclusionCount(reason=reason, count=count)
                        for reason, count in sorted(exclusions.items(), key=lambda item: item[0].value) if count],
            comment_results=traces,
            chart_distribution=chart_distribution,
            per_video=per_video,
            processing_summary=processing_summary,
            language_counts=[YouTubeLanguageCount(language=language, count=count)
                             for language, count in sorted(language_counts.items())],
            diagnostic_code=diagnostic_code,
        )


class IndicModelUnavailable(Exception):
    """Safe, structured model initialization diagnostic."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def make_youtube_sentiment_analyzer(engine: str = "vader"):
    """Create an explicitly selected analyzer; Indic never silently falls back."""
    if engine == "indic_36m":
        return Indic36mYouTubeSentimentAnalyzer()
    if engine == "vader":
        return YouTubeCommentSentimentAnalyzer()
    raise ValueError(f"Unsupported YouTube sentiment engine: {engine}")
