# Query understanding (Stage 6.1)

RealityLens interprets a query before any analysis job or data collection is
started. This stage uses an explainable deterministic baseline, not an AI
provider or a data source. The `QueryInterpreter` protocol in
`app.query_understanding.engine` provides a replaceable strategy boundary.

## Endpoints

Both endpoints require a verified user's access token.

### Interpret a query

`POST /api/v1/query-understanding`

```json
{"query": "Compare Samsung, Apple, Google and Microsoft"}
```

The response contains the original query, intent, subjects and subject types,
subject-specific context and aspects, query-wide context and aspects,
comparison relationships, explicit time period, analysis recommendations with
a rationale for each, currently enabled analyses, confidence, ambiguities, and
clarification and confirmation flags. For example, an ambiguous `Samsung`
query returns `intent: "unknown"`, a company-or-brand subject, and short
questions asking whether the user means the company or a particular product.

The interpretation response has this shape (the values shown are illustrative):

```json
{
  "data": {
    "original_query": "Samsung is good",
    "intent": "unknown",
    "intended_question": null,
    "subjects": [{"name": "Samsung", "subject_type": "company_or_brand", "confidence": 0.88}],
    "context": "Aspects of interest: quality",
    "aspects": ["quality"],
    "comparison_relationships": [],
    "time_period": null,
    "recommended_analyses": [],
    "enabled_analyses": ["sentiment_analysis", "engagement_analysis"],
    "confidence": 0.54,
    "ambiguities": [
      "The query does not make the intended question clear.",
      "Samsung could mean the company or one of its products."
    ],
    "clarification_required": true,
    "clarification_questions": [
      "What would you like to know about Samsung—opinions, reviews, reputation, or something else?",
      "Do you mean Samsung as a company, a specific product, or another subject?"
    ],
    "confirmation_required": true
  }
}
```

### Confirm a corrected interpretation

`POST /api/v1/query-understanding/confirm`

The caller submits the original query and corrected intent, subjects/types,
context, aspects, relationships, and time period. The response returns the
confirmed structured interpretation and `collection_started: false`. This
endpoint does not create an analysis job or persist an interpretation; it
accepts only the authenticated caller's submitted content. A later stage that
creates jobs should persist and bind the user's confirmation to the exact query
and interpretation before collection can begin.

Stage 6.2.3 adds separate owner-scoped analysis draft endpoints for a complete
configuration review. This query confirmation endpoint remains stateless and
does not start jobs. One-time confirmation and job creation are reserved for
Stage 6.2.4.

## Detection and limits

The baseline supports products, companies/brands, people, events, topics,
claims, and other/unknown subjects. It has a small named-entity lexicon and
explicit phrase rules for intent, aspects, and time periods. It preserves all
detected subjects. If the number exceeds
`REALITYLENS_QUERY_UNDERSTANDING_MAX_SUBJECTS` (default 5, range 2–20), it asks
the user to narrow the scope; the limit is a usability threshold, not a
truncation rule. Comparisons produce pairwise relationships among detected
subjects.

The interpreter does not infer a time period unless it finds an explicit year,
date range, or relative period in the query. Low-confidence or unclear intent
produces clarification questions. Its confidence values are heuristic and are
not calibrated probabilities. The entity lexicon and phrase rules will miss
many uncommon names, languages, aliases, and nuanced requests; users should
review and correct the interpretation.

Optional analysis recommendations are separate from enabled analyses and each
includes a short relevance rationale. Claim-analysis recommendations describe
text similarity and keyword extraction as review aids; neither establishes
whether a claim is objectively true. General-information queries receive no
optional recommendation by default. Recommendations do not change settings or
execute algorithms. Sentiment and engagement enabled
state, plus optional technique settings, are read from the current user's saved
preferences; absent settings use the existing defaults. This module performs
no collection, sentiment analysis, or engagement analysis.

The tests use the existing in-memory SQLite fixture and fixed rule inputs. They
do not call external services or prove behavior of future collectors or AI
providers.
