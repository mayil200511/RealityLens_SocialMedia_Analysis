"""Validated input and API schemas for query interpretation and confirmation."""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class SubjectType(StrEnum):
    PRODUCT = "product"
    COMPANY_OR_BRAND = "company_or_brand"
    PERSON = "person"
    EVENT = "event"
    TOPIC = "topic"
    CLAIM = "claim"
    OTHER = "other"


class QueryIntent(StrEnum):
    PUBLIC_OPINIONS = "public_opinions"
    PRODUCT_REVIEWS = "product_reviews"
    EVENT_REVIEWS = "event_reviews"
    COMPANY_REPUTATION = "company_reputation"
    EVENT_REACTIONS = "event_reactions"
    TOPIC_DISCUSSIONS = "topic_discussions"
    CLAIM_EVALUATION = "claim_evaluation"
    COMPARISON = "comparison"
    GENERAL_INFORMATION = "general_information"
    UNKNOWN = "unknown"


class AnalysisName(StrEnum):
    SENTIMENT = "sentiment_analysis"
    ENGAGEMENT = "engagement_analysis"
    KEYWORD_EXTRACTION = "keyword_extraction"
    TOPIC_IDENTIFICATION = "topic_identification"
    ASPECT_BASED_SENTIMENT = "aspect_based_sentiment"
    EMOTION_ANALYSIS = "emotion_analysis"
    TREND_ANALYSIS = "trend_analysis"
    TEXT_SIMILARITY = "text_similarity"


class QueryUnderstandingRequest(BaseModel):
    query: str = Field(min_length=1, max_length=1000)

    @field_validator("query")
    @classmethod
    def trim_and_require_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Query cannot be blank.")
        return cleaned


class QuerySubject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    subject_type: SubjectType
    aliases: list[str] = Field(default_factory=list, max_length=20)
    confidence: float = Field(default=1.0, ge=0, le=1)
    context: str | None = Field(default=None, max_length=500)
    aspects: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Subject name cannot be blank.")
        return cleaned

    @field_validator("aliases")
    @classmethod
    def clean_aliases(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip() for value in values]
        if any(not value or len(value) > 200 for value in cleaned):
            raise ValueError("Aliases must contain 1 to 200 characters.")
        normalized = [value.casefold() for value in cleaned]
        if len(normalized) != len(set(normalized)):
            raise ValueError("Aliases must be unique.")
        return cleaned


class AnalysisRecommendation(BaseModel):
    analysis: AnalysisName
    rationale: str = Field(min_length=1, max_length=300)

class ComparisonRelationship(BaseModel):
    model_config = ConfigDict(extra="forbid")

    first_subject: str = Field(min_length=1, max_length=200)
    second_subject: str = Field(min_length=1, max_length=200)
    relationship: Literal["compared_with"] = "compared_with"


class QueryInterpretation(BaseModel):
    original_query: str
    intent: QueryIntent
    intended_question: str | None
    subjects: list[QuerySubject]
    context: str | None
    aspects: list[str]
    comparison_relationships: list[ComparisonRelationship]
    time_period: str | None
    interpretation_version: str = Field(min_length=1, max_length=32)
    recommended_analyses: list[AnalysisRecommendation]
    enabled_analyses: list[AnalysisName]
    confidence: float = Field(ge=0, le=1)
    ambiguities: list[str]
    clarification_required: bool
    clarification_questions: list[str]
    confirmation_required: bool


class QueryConfirmationRequest(BaseModel):
    """Caller-supplied corrected interpretation; this endpoint creates no job."""

    model_config = ConfigDict(extra="forbid")

    original_query: str = Field(min_length=1, max_length=1000)
    intent: QueryIntent
    subjects: list[QuerySubject] = Field(min_length=1, max_length=20)
    context: str | None = Field(default=None, max_length=500)
    aspects: list[str] = Field(default_factory=list, max_length=20)
    comparison_relationships: list[ComparisonRelationship] = Field(
        default_factory=list, max_length=100
    )
    time_period: str | None = Field(default=None, max_length=100)
    interpretation_version: str = Field(min_length=1, max_length=32)

    @field_validator("original_query")
    @classmethod
    def trim_original_query(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Query cannot be blank.")
        return cleaned

    @model_validator(mode="after")
    def require_distinct_subjects_and_relationships(self) -> "QueryConfirmationRequest":
        names = [subject.name.casefold() for subject in self.subjects]
        if len(names) != len(set(names)):
            raise ValueError("Corrected subjects must be unique.")
        known = set(names)
        for relation in self.comparison_relationships:
            if (
                relation.first_subject.casefold() not in known
                or relation.second_subject.casefold() not in known
                or relation.first_subject.casefold() == relation.second_subject.casefold()
            ):
                raise ValueError("Comparison relationships must refer to two distinct subjects.")
        if self.intent == QueryIntent.UNKNOWN:
            raise ValueError("Select an intent before confirming the interpretation.")
        return self


class QueryConfirmationResponse(BaseModel):
    confirmed_interpretation: QueryInterpretation
    collection_started: bool = False
