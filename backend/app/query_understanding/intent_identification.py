"""Rule-based intent, aspect, context, and explicit time-period identification."""

import re

from app.query_understanding.subject_identification import SubjectCandidate
from app.schemas.query_understanding import QueryIntent, SubjectType


_INTENT_RULES: tuple[tuple[QueryIntent, re.Pattern[str]], ...] = (
    (QueryIntent.COMPARISON, re.compile(r"\b(compare|comparison|versus|vs\.?|better than)\b", re.I)),
    (
        QueryIntent.CLAIM_EVALUATION,
        re.compile(r"\b(is it true|is this claim true|claim|fact check|evaluate the claim|verify whether)\b", re.I),
    ),
    (
        QueryIntent.PRODUCT_REVIEWS,
        re.compile(r"\b(reviews?|ratings?|worth buying|worth it|pros and cons|product quality)\b", re.I),
    ),
    (
        QueryIntent.COMPANY_REPUTATION,
        re.compile(r"\b(company reputation|brand reputation|trustworthy|trust|ethics|reputation)\b", re.I),
    ),
    (
        QueryIntent.EVENT_REACTIONS,
        re.compile(r"\b(reactions?|responded|response to|public reaction)\b", re.I),
    ),
    (
        QueryIntent.PUBLIC_OPINIONS,
        re.compile(r"\b(public opinion|opinions?|what do people think|people think|views on)\b", re.I),
    ),
    (
        QueryIntent.TOPIC_DISCUSSIONS,
        re.compile(r"\b(discussions?|discuss|conversation|conversations|talking about)\b", re.I),
    ),
    (
        QueryIntent.GENERAL_INFORMATION,
        re.compile(r"\b(what is|who is|tell me about|explain|how does)\b", re.I),
    ),
)

_ASPECTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("price", re.compile(r"\b(price|cost|expensive|affordable)\b", re.I)),
    ("quality", re.compile(r"\b(quality|good|bad|reliable|durability)\b", re.I)),
    ("battery", re.compile(r"\bbattery(?: life)?\b", re.I)),
    ("performance", re.compile(r"\b(performance|speed|fast|slow)\b", re.I)),
    ("safety", re.compile(r"\b(safety|safe|dangerous)\b", re.I)),
    ("environment", re.compile(r"\b(environment(?:al)?|emissions?|climate impact)\b", re.I)),
    ("customer service", re.compile(r"\bcustomer service\b", re.I)),
    ("design", re.compile(r"\b(design|appearance|looks)\b", re.I)),
    ("privacy", re.compile(r"\b(privacy|data protection)\b", re.I)),
    ("ethics", re.compile(r"\bethics?\b", re.I)),
)

_TIME_PATTERNS = (
    re.compile(r"\b(?:from|between)\s+(?:(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+)?(?:19|20)\d{2}\s+(?:to|and|through)\s+(?:(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+)?(?:19|20)\d{2}\b", re.I),
    re.compile(r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+(?:19|20)\d{2}\b", re.I),
    re.compile(r"\b(?:during|in|over|for)\s+(?:the\s+)?(?:last|past)\s+\d+\s+(?:days?|weeks?|months?|years?)\b", re.I),
    re.compile(r"\b(?:last|past)\s+\d+\s+(?:days?|weeks?|months?|years?)\b", re.I),
    re.compile(r"\b(?:this|last)\s+(?:week|month|year|quarter)\b", re.I),
    re.compile(r"\b(?:since|during|in)\s+(?:19|20)\d{2}\b", re.I),
    re.compile(r"\b(?:19|20)\d{2}\b"),
)


def identify_intent(query: str, subjects: list[SubjectCandidate]) -> tuple[QueryIntent, float]:
    explicit_comparison = bool(
        re.search(r"\b(compare|comparison|versus|vs\.?|compared with|compared to|compare with|compare to|better than)\b", query, re.I)
    )
    if explicit_comparison and len({subject.name.casefold() for subject in subjects}) >= 2:
        return QueryIntent.COMPARISON, 0.9
    if re.search(r"\bcompany\s+products?\b", query, re.I) and re.search(r"\b(good|bad|quality|reviews?)\b", query, re.I):
        return QueryIntent.PRODUCT_REVIEWS, 0.82
    if re.search(r"\breviews?\b", query, re.I):
        if any(subject.subject_type == SubjectType.EVENT for subject in subjects) or re.search(r"\bconcert\b|\bevent\b", query, re.I):
            return QueryIntent.EVENT_REVIEWS, 0.82
        if any(subject.subject_type == SubjectType.PRODUCT for subject in subjects) or re.search(r"\bproducts?\b", query, re.I):
            return QueryIntent.PRODUCT_REVIEWS, 0.82
    for intent, pattern in _INTENT_RULES:
        if pattern.search(query):
            return intent, 0.9 if intent in {QueryIntent.COMPARISON, QueryIntent.CLAIM_EVALUATION} else 0.82
    if subjects and all(subject.subject_type == SubjectType.TOPIC for subject in subjects):
        return QueryIntent.UNKNOWN, 0.25
    return QueryIntent.UNKNOWN, 0.2


def identify_aspects(query: str) -> list[str]:
    return [name for name, pattern in _ASPECTS if pattern.search(query)]


def identify_time_period(query: str) -> str | None:
    for pattern in _TIME_PATTERNS:
        match = pattern.search(query)
        if match:
            return match.group(0)
    return None


def identify_context(query: str, aspects: list[str]) -> str | None:
    context_match = re.search(
        r"\b(?:in terms of|with respect to|especially|specifically regarding)\s+(.+)",
        query,
        re.I,
    )
    if context_match:
        context = context_match.group(1).strip(" ?.! ")
        return context[:500] or None
    if aspects:
        return "Aspects of interest: " + ", ".join(aspects)
    return None
