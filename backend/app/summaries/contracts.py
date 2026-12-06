"""Small validated payloads for optional hosted analysis summaries."""

from typing import Literal
import math

from pydantic import BaseModel, ConfigDict, Field, model_validator


class SummaryMetric(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Literal["news_rss", "youtube"]
    name: str = Field(min_length=1, max_length=64)
    value: float | int | None = None
    unit: str = Field(min_length=1, max_length=32)
    sample_count: int | None = Field(default=None, ge=0)
    availability: Literal["available", "partial", "unavailable"]

    @model_validator(mode="after")
    def validate_availability(self):
        if self.availability == "unavailable" and self.value is not None:
            raise ValueError("Unavailable summary metrics cannot contain values.")
        if isinstance(self.value, float) and not math.isfinite(self.value):
            raise ValueError("Summary metric values must be finite.")
        return self


class SummaryAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    metric: str = Field(min_length=1, max_length=64)
    status: Literal["comparable", "incompatible", "unavailable", "insufficient"]
    reason: str = Field(min_length=1, max_length=64)
    rss_value: float | int | None = None
    youtube_value: float | int | None = None

    @model_validator(mode="after")
    def values_only_for_comparable(self):
        if self.status != "comparable" and (self.rss_value is not None or self.youtube_value is not None):
            raise ValueError("Only comparable summary assessments may carry paired values.")
        if any(isinstance(value, float) and not math.isfinite(value)
               for value in (self.rss_value, self.youtube_value)):
            raise ValueError("Summary assessment values must be finite.")
        return self


class SummarySubject(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    subject_index: int = Field(ge=0, le=19)
    label: str = Field(min_length=1, max_length=160)
    metrics: list[SummaryMetric] = Field(default_factory=list, max_length=40)
    assessments: list[SummaryAssessment] = Field(default_factory=list, max_length=100)


class SummaryEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    subjects: list[SummarySubject] = Field(default_factory=list, max_length=20)


class SummaryModelMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: Literal["openrouter"] | None = None
    model: str | None = Field(default=None, max_length=200)


class ComparativeSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    summary_text: str = Field(min_length=1, max_length=4000)
    generation_method: Literal["ai", "rule_based"]
    status: Literal["generated", "fallback"]
    fallback_reason: Literal[
        "missing_api_key", "timeout", "rate_limited", "quota_exhausted",
        "provider_failure", "invalid_response", "empty_response", "not_configured",
        "insufficient_evidence",
    ] | None = None
    model_metadata: SummaryModelMetadata = Field(default_factory=SummaryModelMetadata)

    @model_validator(mode="after")
    def validate_generation_status(self):
        if self.generation_method == "ai":
            if self.status != "generated" or self.fallback_reason is not None:
                raise ValueError("AI summaries require generated status and no fallback reason.")
            if self.model_metadata.provider is None or self.model_metadata.model is None:
                raise ValueError("AI summaries must identify provider and model.")
        elif self.status != "fallback" or self.fallback_reason is None:
            raise ValueError("Rule-based summaries require fallback status and a reason.")
        return self
