"""Orchestrate deterministic interpretation without starting analysis jobs."""

from itertools import combinations
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import ApiError
from app.db.models.user_settings import UserSettings
from app.query_understanding.engine import (
    INTERPRETATION_VERSION,
    QueryInterpreter,
    RuleBasedQueryInterpreter,
)
from app.query_understanding.recommendations import recommend_analyses
from app.query_understanding.subject_identification import SUBJECT_ALIASES
from app.schemas.query_understanding import (
    AnalysisName,
    ComparisonRelationship,
    QueryConfirmationRequest,
    QueryConfirmationResponse,
    QueryIntent,
    QueryInterpretation,
    QuerySubject,
    QueryUnderstandingRequest,
)
from app.schemas.user_settings import UserSettingsData, unavailable_enabled_analysis_preferences


class QueryUnderstandingService:
    """Provide a lightweight replaceable query interpreter for the fresh backend."""

    def __init__(
        self,
        db: Session,
        settings: Settings,
        interpreter: QueryInterpreter | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.interpreter = interpreter or RuleBasedQueryInterpreter()

    def understand(
        self, request: QueryUnderstandingRequest, user_id: UUID
    ) -> QueryInterpretation:
        draft = self.interpreter.interpret(request.query, self.settings)

        return QueryInterpretation(
            original_query=request.query,
            intent=draft.intent,
            intended_question=draft.intended_question,
            subjects=[
                QuerySubject(
                    name=subject.name,
                    subject_type=subject.subject_type,
                    aliases=list(SUBJECT_ALIASES.get(subject.name.casefold(), ())),
                    confidence=subject.confidence,
                    context=subject.context,
                    aspects=list(subject.aspects),
                )
                for subject in draft.subjects
            ],
            context=draft.context,
            aspects=draft.aspects,
            comparison_relationships=draft.comparison_relationships,
            time_period=draft.time_period,
            interpretation_version=INTERPRETATION_VERSION,
            recommended_analyses=draft.recommended_analyses,
            enabled_analyses=self._enabled_analyses(user_id),
            confidence=draft.confidence,
            ambiguities=draft.ambiguities,
            clarification_required=bool(draft.clarification_questions),
            clarification_questions=draft.clarification_questions,
            confirmation_required=True,
        )

    def confirm(
        self, request: QueryConfirmationRequest, user_id: UUID
    ) -> QueryConfirmationResponse:
        if request.interpretation_version != INTERPRETATION_VERSION:
            raise ApiError(
                422,
                "interpretation_version_unsupported",
                "Re-run query understanding and confirm its current interpretation.",
            )
        if len(request.subjects) > self.settings.query_understanding_max_subjects:
            raise ApiError(
                422,
                "too_many_subjects",
                "Narrow the corrected interpretation to the configured comparison limit.",
            )
        if request.intent == QueryIntent.COMPARISON and len(request.subjects) < 2:
            raise ApiError(
                422,
                "comparison_needs_multiple_subjects",
                "A comparison requires at least two corrected subjects.",
            )

        relationships = request.comparison_relationships or self._relationships(
            request.subjects, request.intent
        )
        interpretation = QueryInterpretation(
            original_query=request.original_query,
            intent=request.intent,
            intended_question=request.original_query,
            subjects=request.subjects,
            context=request.context,
            aspects=request.aspects,
            comparison_relationships=relationships,
            time_period=request.time_period,
            interpretation_version=INTERPRETATION_VERSION,
            recommended_analyses=recommend_analyses(request.intent),
            enabled_analyses=self._enabled_analyses(user_id),
            confidence=1.0,
            ambiguities=[],
            clarification_required=False,
            clarification_questions=[],
            confirmation_required=False,
        )
        return QueryConfirmationResponse(confirmed_interpretation=interpretation)

    @staticmethod
    def _relationships(subjects, intent: QueryIntent) -> list[ComparisonRelationship]:
        if intent != QueryIntent.COMPARISON:
            return []
        return [
            ComparisonRelationship(first_subject=first.name, second_subject=second.name)
            for first, second in combinations(subjects, 2)
        ]

    def _enabled_analyses(self, user_id: UUID) -> list[AnalysisName]:
        row = self.db.get(UserSettings, user_id)
        preferences = UserSettingsData.model_validate(row.preferences if row else {})
        unavailable = unavailable_enabled_analysis_preferences(preferences)
        if unavailable:
            raise ApiError(
                422,
                "analysis_unavailable",
                "Enabled analysis preferences are not supported: " + ", ".join(unavailable) + ".",
            )
        enabled: list[AnalysisName] = []
        if preferences.analysis.sentiment_enabled:
            enabled.append(AnalysisName.SENTIMENT)
        if preferences.analysis.engagement_enabled:
            enabled.append(AnalysisName.ENGAGEMENT)
        for name in preferences.analysis.optional_techniques.enabled_techniques():
            enabled.append(AnalysisName(name))
        return enabled
