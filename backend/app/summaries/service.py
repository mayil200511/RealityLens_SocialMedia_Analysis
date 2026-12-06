"""Replaceable summary service that accepts only validated aggregate evidence."""

import json
import re
from typing import Callable

import requests

from app.core.config import Settings
from app.summaries.contracts import ComparativeSummary, SummaryEvidence, SummaryMetric, SummaryModelMetadata


class AnalysisSummaryService:
    """Generate optional prose from compact metrics; failures return a rule fallback."""

    def __init__(self, settings: Settings, post: Callable | None = None) -> None:
        self._settings = settings
        self._post = post or requests.post

    def summarize(self, evidence: SummaryEvidence) -> ComparativeSummary:
        if not any(
            metric.value is not None
            for subject in evidence.subjects for metric in subject.metrics
        ) and not any(
            assessment.status in ("comparable", "incompatible", "insufficient")
            for subject in evidence.subjects for assessment in subject.assessments
        ):
            return rule_based_summary(evidence, "insufficient_evidence")
        key = self._settings.ai_summary_api_key
        if key is None:
            return rule_based_summary(evidence, "missing_api_key")
        try:
            response = self._post(
                f"{self._settings.ai_summary_base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {key.get_secret_value()}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": self._settings.ai_summary_model,
                    "messages": [
                        {"role": "system", "content": (
                            "Write a factual 3-4 line summary using only the supplied validated aggregate metrics. "
                            "Keep RSS and YouTube populations separate. State unavailable data as unavailable. "
                            "Describe compatibility statuses literally. Do not infer causes, invent values, or "
                            "claim shared topics from opaque identifiers. Return plain text only."
                        )},
                        {"role": "user", "content": json.dumps(
                            evidence.model_dump(mode="json"), separators=(",", ":")
                        )},
                    ],
                    "max_tokens": 220,
                    "temperature": 0,
                },
                timeout=self._settings.ai_summary_timeout_seconds,
                allow_redirects=False,
            )
        except requests.Timeout:
            return rule_based_summary(evidence, "timeout")
        except Exception:
            return rule_based_summary(evidence, "provider_failure")

        status_code = getattr(response, "status_code", 0)
        if status_code == 429:
            return rule_based_summary(evidence, "rate_limited")
        if status_code == 402:
            return rule_based_summary(evidence, "quota_exhausted")
        if status_code < 200 or status_code >= 300:
            return rule_based_summary(evidence, "provider_failure")
        try:
            payload = response.json()
        except Exception:
            return rule_based_summary(evidence, "invalid_response")
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            return rule_based_summary(evidence, "invalid_response")
        if not isinstance(content, str):
            return rule_based_summary(evidence, "invalid_response")
        text = "\n".join(line.strip() for line in content.splitlines() if line.strip())
        if not text:
            return rule_based_summary(evidence, "empty_response")
        if len(text) > 4000 or len(text.splitlines()) not in (3, 4):
            return rule_based_summary(evidence, "invalid_response")
        allowed_numbers = _allowed_number_tokens(evidence)
        observed_numbers = {
            _normalize_number(token) for token in re.findall(r"(?<![A-Za-z])\d+(?:\.\d+)?", text)
        }
        if not observed_numbers.issubset(allowed_numbers):
            return rule_based_summary(evidence, "invalid_response")
        if re.search(r"\b(caused?|because|due to|driven by|resulted in)\b", text, re.IGNORECASE):
            return rule_based_summary(evidence, "invalid_response")
        if not any(item.status == "comparable" for subject in evidence.subjects for item in subject.assessments):
            if re.search(r"\b(similar|same|agree|agreement|differ|difference|higher|lower|outperform)\b", text, re.IGNORECASE):
                return rule_based_summary(evidence, "invalid_response")
        return ComparativeSummary(
            summary_text=text, generation_method="ai", status="generated",
            model_metadata=SummaryModelMetadata(
                provider=self._settings.ai_summary_provider,
                model=self._settings.ai_summary_model,
            ),
        )

def _format_value(metric: SummaryMetric) -> str:
    if metric.availability == "unavailable" or metric.value is None:
        return f"{metric.name}=unavailable"
    value = f"{metric.value * 100:.1f}%" if metric.unit == "share_0_to_1" else str(metric.value)
    return f"{metric.name}={value} ({metric.sample_count if metric.sample_count is not None else 'sample count unavailable'} samples; {metric.availability})"


def _normalize_number(value) -> str:
    return f"{float(value):g}"


def _allowed_number_tokens(evidence: SummaryEvidence) -> set[str]:
    allowed = set()
    for subject in evidence.subjects:
        for metric in subject.metrics:
            if metric.value is not None:
                allowed.add(_normalize_number(metric.value))
                if metric.unit == "share_0_to_1":
                    allowed.add(_normalize_number(metric.value * 100))
            if metric.sample_count is not None:
                allowed.add(_normalize_number(metric.sample_count))
        for assessment in subject.assessments:
            for value in (assessment.rss_value, assessment.youtube_value):
                if value is not None:
                    allowed.add(_normalize_number(value))
    return allowed


def rule_based_summary(evidence: SummaryEvidence, reason: str) -> ComparativeSummary:
    subjects = evidence.subjects
    sentiment_parts, engagement_parts, other_parts, comparison_parts = [], [], [], []
    for subject in subjects:
        by_source = {source: [m for m in subject.metrics if m.source == source] for source in ("news_rss", "youtube")}
        sentiment_parts.append(
            f"{subject.label}: " + "; ".join(
                f"{source} " + ", ".join(_format_value(m) for m in metrics if m.name.startswith("sentiment_"))
                if any(m.name.startswith("sentiment_") for m in metrics)
                else f"{source} sentiment=unavailable"
                for source, metrics in by_source.items()
            )
        )
        engagement_parts.append(
            f"{subject.label}: " + "; ".join(
                f"{source} " + ", ".join(_format_value(m) for m in metrics if m.name.startswith(("mean_", "engagement_")))
                if any(m.name.startswith(("mean_", "engagement_")) for m in metrics)
                else f"{source} engagement=unavailable"
                for source, metrics in by_source.items()
            )
        )
        other_parts.append(
            f"{subject.label}: " + "; ".join(
                f"{source} " + ", ".join(_format_value(m) for m in metrics if m.name.startswith(("topic_", "aspect_", "trend_")))
                if any(m.name.startswith(("topic_", "aspect_", "trend_")) for m in metrics)
                else f"{source} topics/aspects/trends=unavailable"
                for source, metrics in by_source.items()
            )
        )
        comparison_parts.append(
            f"{subject.label}: " + (
                ", ".join(f"{a.metric}={a.status} ({a.reason})" for a in subject.assessments)
                if subject.assessments else "cross-source assessment=unavailable"
            )
        )
    lines = [
        "Sentiment (separate source populations): " + (" | ".join(sentiment_parts) or "unavailable"),
        "Engagement (source-native metrics): " + (" | ".join(engagement_parts) or "unavailable"),
        "Topics, aspects, and trends (IDs omitted): " + (" | ".join(other_parts) or "unavailable"),
        "Cross-source evidence: " + (" | ".join(comparison_parts) or "unavailable; no compatible evidence supplied"),
    ]
    lines = [line if len(line) <= 980 else line[:977].rsplit(" ", 1)[0] + " ..." for line in lines]
    return ComparativeSummary(
        summary_text="\n".join(lines), generation_method="rule_based", status="fallback",
        fallback_reason=reason, model_metadata=SummaryModelMetadata(),
    )
