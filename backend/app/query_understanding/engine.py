"""Interpreter strategy interface and deterministic rule-based implementation."""

from dataclasses import dataclass
from itertools import combinations
from typing import Protocol

from app.core.config import Settings
from app.query_understanding.ambiguity import clarify
from app.query_understanding.intent_identification import (
    identify_aspects,
    identify_context,
    identify_intent,
    identify_time_period,
)
from app.query_understanding.recommendations import recommend_analyses
from app.query_understanding.subject_identification import (
    SubjectCandidate,
    identify_subjects,
)
from app.schemas.query_understanding import (
    AnalysisRecommendation,
    ComparisonRelationship,
    QueryIntent,
)


# Bump only when the interpretation algorithm/contract changes incompatibly.
INTERPRETATION_VERSION = "6.2"


@dataclass(frozen=True)
class InterpretationDraft:
    intent: QueryIntent
    intended_question: str | None
    subjects: list[SubjectCandidate]
    context: str | None
    aspects: list[str]
    comparison_relationships: list[ComparisonRelationship]
    time_period: str | None
    recommended_analyses: list[AnalysisRecommendation]
    confidence: float
    ambiguities: list[str]
    clarification_questions: list[str]


class QueryInterpreter(Protocol):
    """Strategy boundary for replacing deterministic rules with another model."""

    def interpret(self, query: str, settings: Settings) -> InterpretationDraft:
        """Return a structured draft without persistence or data collection."""


class RuleBasedQueryInterpreter:
    """Explainable baseline based on explicit cues and a small entity lexicon."""

    def interpret(self, query: str, settings: Settings) -> InterpretationDraft:
        candidates, is_claim = identify_subjects(query)
        intent, intent_confidence = identify_intent(query, candidates)
        if is_claim and intent == QueryIntent.UNKNOWN:
            intent, intent_confidence = QueryIntent.CLAIM_EVALUATION, 0.9

        aspects = identify_aspects(query)
        if is_claim and not query.strip().casefold().startswith(("is it true that", "is the claim true that", "evaluate the claim that", "claim:")):
            intent = QueryIntent.CLAIM_EVALUATION
            intent_confidence = 0.2
        time_period = identify_time_period(query)
        context = identify_context(query, aspects)
        ambiguities, questions = clarify(query, intent, candidates, settings)
        relationships = self._relationships(candidates, intent)
        subject_confidence = (
            sum(subject.confidence for subject in candidates) / len(candidates)
            if candidates
            else 0.0
        )
        confidence = round((subject_confidence + intent_confidence) / 2, 2)
        if not candidates or intent_confidence < 0.3:
            confidence = min(confidence, 0.35)
        return InterpretationDraft(
            intent=intent,
            intended_question=query if intent != QueryIntent.UNKNOWN else None,
            subjects=candidates,
            context=context,
            aspects=aspects,
            comparison_relationships=relationships,
            time_period=time_period,
            recommended_analyses=recommend_analyses(intent),
            confidence=confidence,
            ambiguities=ambiguities,
            clarification_questions=questions,
        )

    @staticmethod
    def _relationships(
        subjects: list[SubjectCandidate], intent: QueryIntent
    ) -> list[ComparisonRelationship]:
        if intent != QueryIntent.COMPARISON:
            return []
        return [
            ComparisonRelationship(first_subject=first.name, second_subject=second.name)
            for first, second in combinations(subjects, 2)
        ]
