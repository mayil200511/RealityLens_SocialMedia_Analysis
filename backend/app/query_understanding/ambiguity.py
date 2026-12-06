"""Clarification prompts for incomplete, ambiguous, or overly broad queries."""

from app.core.config import Settings
from app.query_understanding.subject_identification import SubjectCandidate
from app.schemas.query_understanding import QueryIntent, SubjectType


def clarify(
    query: str,
    intent: QueryIntent,
    subjects: list[SubjectCandidate],
    settings: Settings,
) -> tuple[list[str], list[str]]:
    ambiguities: list[str] = []
    questions: list[str] = []
    if not subjects:
        ambiguities.append("No subject could be confidently identified.")
        if "claim" in query.casefold() or "proposition" in query.casefold():
            questions.append("What claim or proposition would you like evaluated?")
        else:
            questions.append("Which subject would you like to explore?")

    if intent == QueryIntent.UNKNOWN and subjects:
        ambiguities.append("The query does not make the intended question clear.")
        subject_name = subjects[0].name
        if "claim" in query.casefold() or "proposition" in query.casefold():
            questions.append("What claim or proposition would you like evaluated?")
        elif subjects[0].subject_type == SubjectType.TOPIC:
            questions.append(
                f"What would you like to explore about {subject_name}—public opinion, its impact, or a comparison?"
            )
        else:
            questions.append(
                f"What would you like to know about {subject_name}—opinions, reviews, reputation, or something else?"
            )

    vague_evaluation = any(word in query.casefold().split() for word in ("good", "bad"))
    ambiguous_brand = (
        len(subjects) == 1
        and subjects[0].subject_type == SubjectType.COMPANY_OR_BRAND
        and (len(query.split()) <= 3 or vague_evaluation)
        and not any(word in query.casefold() for word in ("company", "products", "product", "brand"))
    )
    if ambiguous_brand:
        ambiguities.append(f"{subjects[0].name} could mean the company or one of its products.")
        questions.append(
            f"Do you mean {subjects[0].name} as a company, a specific product, or another subject?"
        )

    if len(subjects) > settings.query_understanding_max_subjects:
        ambiguities.append(
            f"{len(subjects)} subjects were detected, above the comparison limit of "
            f"{settings.query_understanding_max_subjects}."
        )
        questions.append(
            "Which subjects should be compared? Please narrow the list to "
            f"{settings.query_understanding_max_subjects} or fewer."
        )

    return list(dict.fromkeys(ambiguities)), list(dict.fromkeys(questions))
