"""Mock-only tests for aggregate summary generation and provider fallbacks."""

import pytest
from pydantic import SecretStr
from requests import Timeout

from app.analysis.contracts import (
    AnalysisCoverage, AnalysisLimitation, AnalysisResultMetadata, AnalysisRunStatus,
    ContentBasis, NewsRssSentimentResult, SentimentDistribution,
)
from app.core.config import Settings, generate_auth_secret
from app.schemas.analysis_results import AnalysisJobResult
from app.summaries.adapter import build_summary_evidence
from app.summaries.service import AnalysisSummaryService, rule_based_summary


def settings(**kwargs):
    return Settings(_env_file=None, auth_secret_key=generate_auth_secret(), **kwargs)


def result():
    row = NewsRssSentimentResult(
        metadata=AnalysisResultMetadata(
            subject_index=0, subject_name="Example Company", status=AnalysisRunStatus.SUCCESS,
            content_basis=ContentBasis.NEWS_RSS_SUMMARY, method="synthetic", version="1",
            sample_count=4, records_seen=4, coverage=AnalysisCoverage.COMPLETE,
            time_window=None, limitations=[AnalysisLimitation.SUMMARY_ONLY],
        ),
        distribution=SentimentDistribution(
            positive_count=2, neutral_count=1, negative_count=1,
            positive_share=.5, neutral_share=.25, negative_share=.25,
        ),
    )
    return AnalysisJobResult(analysis_results=[row])


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def test_ai_success_uses_configured_model_and_only_compact_metrics():
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return FakeResponse(payload={"choices": [{"message": {"content": "RSS sentiment is mixed.\nYouTube unavailable.\nNo causal inference is made."}}]})

    service = AnalysisSummaryService(settings(
        ai_summary_api_key=SecretStr("mock-openrouter-key"),
        ai_summary_model="liquid/lfm-3-1.7b:free",
    ), post=post)
    summary = service.summarize(build_summary_evidence(result()))

    assert summary.generation_method == "ai"
    assert summary.status == "generated"
    assert summary.model_metadata.model == "liquid/lfm-3-1.7b:free"
    assert calls[0][0] == "https://openrouter.ai/api/v1/chat/completions"
    payload = calls[0][1]["json"]
    prompt = payload["messages"][1]["content"]
    assert "positive_share" in prompt
    assert "comments" not in prompt.lower()
    assert "raw" not in prompt.lower()
    assert calls[0][1]["timeout"] == 8
    assert calls[0][1]["headers"]["Authorization"] == "Bearer mock-openrouter-key"
    assert "mock-openrouter-key" not in prompt


def test_missing_key_returns_four_line_metric_based_fallback_and_marks_missing_source():
    summary = AnalysisSummaryService(settings()).summarize(build_summary_evidence(result()))
    lines = summary.summary_text.splitlines()
    assert summary.generation_method == "rule_based"
    assert summary.status == "fallback"
    assert summary.fallback_reason == "missing_api_key"
    assert len(lines) == 4
    assert "positive_share=50.0%" in lines[0]
    assert "youtube sentiment=unavailable" in lines[0]
    assert "unavailable" in lines[1]


@pytest.mark.parametrize(("failure", "reason"), [
    (Timeout("secret detail"), "timeout"),
    (FakeResponse(status_code=429), "rate_limited"),
    (FakeResponse(status_code=402), "quota_exhausted"),
    (FakeResponse(status_code=500), "provider_failure"),
    (FakeResponse(payload=ValueError("secret payload")), "invalid_response"),
    (FakeResponse(payload={"wrong": "shape"}), "invalid_response"),
    (FakeResponse(payload={"choices": [{"message": {"content": "  "}}]}), "empty_response"),
    (FakeResponse(payload={"choices": [{"message": {"content": "RSS observed 99 units.\nNo other figures.\nNo cause is inferred."}}]}), "invalid_response"),
])
def test_provider_failures_use_safe_rule_fallback(failure, reason):
    def post(*_args, **_kwargs):
        if isinstance(failure, Exception):
            raise failure
        return failure

    summary = AnalysisSummaryService(settings(ai_summary_api_key="mock-key"), post=post).summarize(build_summary_evidence(result()))
    assert summary.generation_method == "rule_based"
    assert summary.fallback_reason == reason
    assert "secret" not in summary.summary_text


def test_summary_projection_omits_topic_ids_and_raw_content_fields():
    evidence = build_summary_evidence(result())
    serialized = evidence.model_dump_json()
    assert "topic_" not in serialized
    assert "comment_id" not in serialized
    assert "raw_comments" not in serialized
    assert "Example Company" in serialized


def test_rule_summary_does_not_label_missing_metric_as_zero():
    summary = rule_based_summary(build_summary_evidence(AnalysisJobResult()), "provider_failure")
    assert len(summary.summary_text.splitlines()) == 4
    assert "unavailable" in summary.summary_text
    assert "=0" not in summary.summary_text


def test_empty_evidence_uses_fallback_without_calling_provider():
    def unexpected(*_args, **_kwargs):
        raise AssertionError("The provider must not be called without evidence.")

    summary = AnalysisSummaryService(
        settings(ai_summary_api_key="mock-key"), post=unexpected
    ).summarize(build_summary_evidence(AnalysisJobResult()))
    assert summary.generation_method == "rule_based"
    assert summary.fallback_reason == "insufficient_evidence"
