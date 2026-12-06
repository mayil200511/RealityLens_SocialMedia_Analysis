"""Recommend optional techniques without changing a user's saved settings."""

from app.schemas.query_understanding import AnalysisName, AnalysisRecommendation, QueryIntent


_RECOMMENDATIONS: dict[QueryIntent, tuple[AnalysisName, ...]] = {
    QueryIntent.PUBLIC_OPINIONS: (AnalysisName.TOPIC_IDENTIFICATION, AnalysisName.EMOTION_ANALYSIS),
    QueryIntent.PRODUCT_REVIEWS: (AnalysisName.ASPECT_BASED_SENTIMENT, AnalysisName.TOPIC_IDENTIFICATION),
    QueryIntent.COMPANY_REPUTATION: (AnalysisName.TREND_ANALYSIS, AnalysisName.ASPECT_BASED_SENTIMENT),
    QueryIntent.EVENT_REACTIONS: (AnalysisName.TREND_ANALYSIS, AnalysisName.EMOTION_ANALYSIS),
    QueryIntent.TOPIC_DISCUSSIONS: (AnalysisName.TOPIC_IDENTIFICATION, AnalysisName.KEYWORD_EXTRACTION),
    QueryIntent.CLAIM_EVALUATION: (AnalysisName.TEXT_SIMILARITY, AnalysisName.KEYWORD_EXTRACTION),
    QueryIntent.COMPARISON: (AnalysisName.ASPECT_BASED_SENTIMENT, AnalysisName.TEXT_SIMILARITY),
    QueryIntent.EVENT_REVIEWS: (AnalysisName.EMOTION_ANALYSIS, AnalysisName.TREND_ANALYSIS),
    QueryIntent.GENERAL_INFORMATION: (),
    QueryIntent.UNKNOWN: (),
}


def recommend_analyses(intent: QueryIntent) -> list[AnalysisRecommendation]:
    """Return optional recommendations with intent-specific explanations."""
    rationales = {
        AnalysisName.TOPIC_IDENTIFICATION: "Groups recurring themes relevant to this query.",
        AnalysisName.EMOTION_ANALYSIS: "Can summarize emotional tone in relevant public discussion.",
        AnalysisName.ASPECT_BASED_SENTIMENT: "Separates opinions about specific product or reputation aspects.",
        AnalysisName.TREND_ANALYSIS: "Can show how discussion changes over time when dated data is available.",
        AnalysisName.TEXT_SIMILARITY: "Can find similarly worded material for human review; similarity does not establish truth.",
        AnalysisName.KEYWORD_EXTRACTION: "Can surface repeated terms for human review; this does not establish truth.",
    }
    return [
        AnalysisRecommendation(analysis=name, rationale=rationales[name])
        for name in _RECOMMENDATIONS[intent]
    ]
