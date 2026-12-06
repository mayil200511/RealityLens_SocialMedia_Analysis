"""Deterministic query-understanding API tests using isolated SQLite fixtures."""

from uuid import UUID

from sqlalchemy import select

from auth_test_support import attach_auth_session
from app.db.models.user import User
from app.db.models.analysis_job import AnalysisJob
from app.db.models.user_settings import UserSettings
from app.query_understanding.engine import INTERPRETATION_VERSION


def create_verified_user(context: dict, email: str) -> tuple[UUID, dict[str, str]]:
    with context["sessions"]() as session:
        user = User(
            name="Query Test User",
            email=email,
            password_hash="test-only",
            is_verified=True,
        )
        session.add(user)
        session.flush()
        token = attach_auth_session(session, context["settings"], user.id)
        session.commit()
        user_id = user.id
    return user_id, {"Authorization": f"Bearer {token}"}


def understand(context: dict, headers: dict[str, str], query: str) -> dict:
    response = context["client"].post(
        "/api/v1/query-understanding", headers=headers, json={"query": query}
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_product_query_identifies_product_intent_and_aspect(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "product-query@example.com")
    result = understand(auth_context, headers, "What are reviews of iPhone 16 battery life?")
    assert result["intent"] == "product_reviews"
    assert {item["name"] for item in result["subjects"]} == {"iPhone 16"}
    assert result["subjects"][0]["subject_type"] == "product"
    assert result["aspects"] == ["battery"]
    assert result["interpretation_version"] == INTERPRETATION_VERSION


def test_company_query_identifies_reputation_intent(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "company-query@example.com")
    result = understand(auth_context, headers, "What is Samsung company reputation?")
    assert result["intent"] == "company_reputation"
    assert result["subjects"][0]["subject_type"] == "company_or_brand"


def test_spacex_owner_keeps_entity_separate_from_research_wording(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "spacex-owner-query@example.com")
    result = understand(auth_context, headers, "SpaceX owner")
    assert result["original_query"] == "SpaceX owner"
    assert result["subjects"] == [
        {
            "name": "SpaceX",
            "subject_type": "company_or_brand",
            "aliases": ["Space X"],
            "confidence": 0.88,
            "context": None,
            "aspects": [],
        }
    ]


def test_person_query_identifies_person_and_public_opinion(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "person-query@example.com")
    result = understand(auth_context, headers, "What do people think about Taylor Swift?")
    assert result["intent"] == "public_opinions"
    assert result["subjects"][0]["name"] == "Taylor Swift"
    assert result["subjects"][0]["subject_type"] == "person"


def test_event_query_identifies_event_reactions_and_explicit_year(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "event-query@example.com")
    result = understand(auth_context, headers, "Reactions to the 2024 Olympics")
    assert result["intent"] == "event_reactions"
    assert result["subjects"][0]["subject_type"] == "event"
    assert result["time_period"] == "2024"


def test_topic_query_requests_intent_clarification(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "topic-query@example.com")
    result = understand(auth_context, headers, "Electric vehicles")
    assert result["subjects"][0]["subject_type"] == "topic"
    assert result["intent"] == "unknown"
    assert result["clarification_required"] is True
    assert "impact" in result["clarification_questions"][0]


def test_claim_query_identifies_claim_evaluation(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "claim-query@example.com")
    result = understand(
        auth_context,
        headers,
        "Is it true that climate change increases extreme heat?",
    )
    assert result["intent"] == "claim_evaluation"
    assert any(item["subject_type"] == "claim" for item in result["subjects"])
    assert any(item["name"] == "climate change" for item in result["subjects"])


def test_comparison_keeps_each_subject_and_relationship(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "compare-query@example.com")
    result = understand(
        auth_context,
        headers,
        "Compare Samsung, Apple, Google and Microsoft.",
    )
    assert result["intent"] == "comparison"
    assert [item["name"] for item in result["subjects"]] == [
        "Samsung",
        "Apple",
        "Google",
        "Microsoft",
    ]
    assert len(result["comparison_relationships"]) == 6


def test_unknown_entities_are_preserved_in_infix_comparison(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "unknown-compare@example.com")
    result = understand(auth_context, headers, "Acme Corp versus Globex Ltd")
    assert result["intent"] == "comparison"
    assert [subject["name"] for subject in result["subjects"]] == [
        "Acme Corp",
        "Globex Ltd",
    ]
    assert all(subject["subject_type"] == "company_or_brand" for subject in result["subjects"])


def test_many_subjects_are_preserved_and_user_is_asked_to_narrow(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "many-subjects@example.com")
    result = understand(
        auth_context,
        headers,
        "Compare Samsung, Apple, Google, Microsoft, Tesla, Nike and Sony.",
    )
    assert len(result["subjects"]) == 7
    assert result["clarification_required"] is True
    assert "5 or fewer" in result["clarification_questions"][-1]


def test_subject_limit_is_configurable_and_does_not_discard_detected_subjects(
    auth_context: dict,
) -> None:
    _, headers = create_verified_user(auth_context, "config-limit-query@example.com")
    auth_context["settings"].query_understanding_max_subjects = 3
    result = understand(
        auth_context, headers, "Compare Samsung, Apple, Google and Microsoft"
    )
    assert len(result["subjects"]) == 4
    assert "3 or fewer" in result["clarification_questions"][-1]


def test_product_company_and_topic_ambiguities_are_explicit(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "ambiguous-query@example.com")
    vague = understand(auth_context, headers, "Samsung is good")
    only_subject = understand(auth_context, headers, "Samsung")
    broad_topic = understand(auth_context, headers, "Electric vehicles")
    assert "specific product" in vague["clarification_questions"][-1]
    assert "specific product" in only_subject["clarification_questions"][-1]
    assert broad_topic["clarification_required"] is True


def test_explicit_time_is_preserved_and_missing_time_is_not_invented(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "time-query@example.com")
    explicit = understand(
        auth_context, headers, "Samsung reputation over the last 6 months"
    )
    absent = understand(auth_context, headers, "Samsung company reputation")
    assert explicit["time_period"] == "over the last 6 months"
    assert absent["time_period"] is None


def test_recommendations_do_not_enable_optional_analyses(auth_context: dict) -> None:
    user_id, headers = create_verified_user(auth_context, "recommend-query@example.com")
    result = understand(auth_context, headers, "iPhone 16 product reviews")
    recommendation = next(
        item for item in result["recommended_analyses"]
        if item["analysis"] == "aspect_based_sentiment"
    )
    assert "aspects" in recommendation["rationale"]
    assert result["enabled_analyses"] == ["sentiment_analysis", "engagement_analysis"]
    with auth_context["sessions"]() as session:
        assert session.scalar(select(UserSettings).where(UserSettings.user_id == user_id)) is None


def test_samsung_galaxy_s26_is_one_complete_product(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "s26-query@example.com")
    result = understand(auth_context, headers, "Samsung Galaxy S26 reviews")
    assert result["intent"] == "product_reviews"
    assert [(s["name"], s["subject_type"]) for s in result["subjects"]] == [
        ("Samsung Galaxy S26", "product")
    ]


def test_company_products_wording_is_not_ambiguous(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "company-products@example.com")
    result = understand(auth_context, headers, "Samsung company products are good")
    assert result["intent"] == "product_reviews"
    assert result["subjects"][0]["name"] == "Samsung"
    assert result["subjects"][0]["subject_type"] == "company_or_brand"
    assert "products" in result["subjects"][0]["context"]
    assert not any("specific product" in q for q in result["clarification_questions"])


def test_concert_reviews_are_event_reviews(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "concert-reviews@example.com")
    result = understand(auth_context, headers, "Taylor Swift concert reviews")
    assert result["intent"] == "event_reviews"
    assert any(s["name"] == "Taylor Swift" and s["subject_type"] == "person" for s in result["subjects"])
    assert any(s["name"] == "Taylor Swift concert" and s["subject_type"] == "event" for s in result["subjects"])


def test_event_and_product_reviews_are_compared_as_two_targets(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "event-product-compare@example.com")
    result = understand(
        auth_context,
        headers,
        "Taylor Swift concert reviews compared with Samsung Galaxy S26 reviews",
    )
    assert result["intent"] == "comparison"
    assert [(s["name"], s["subject_type"]) for s in result["subjects"]] == [
        ("Taylor Swift concert", "event"),
        ("Samsung Galaxy S26", "product"),
    ]
    by_name = {s["name"]: s for s in result["subjects"]}
    assert by_name["Taylor Swift concert"]["context"] == "concert reviews"
    assert by_name["Samsung Galaxy S26"]["context"] == "product reviews"
    assert [
        (relation["first_subject"], relation["second_subject"])
        for relation in result["comparison_relationships"]
    ] == [("Taylor Swift concert", "Samsung Galaxy S26")]


def test_apple_versus_samsung_remains_a_comparison(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "apple-samsung-compare@example.com")
    result = understand(auth_context, headers, "Apple vs Samsung")
    assert result["intent"] == "comparison"
    assert [s["name"] for s in result["subjects"]] == ["Apple", "Samsung"]
    assert len(result["comparison_relationships"]) == 1


def test_incomplete_claim_requests_the_missing_proposition(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "incomplete-claim@example.com")
    result = understand(auth_context, headers, "Is this claim true?")
    assert result["intent"] == "claim_evaluation"
    assert result["subjects"] == []
    assert result["clarification_required"] is True
    assert any("claim or proposition" in q for q in result["clarification_questions"])
    assert result["confidence"] <= 0.35


def test_comparison_preserves_subject_local_context_and_aspects(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "local-context@example.com")
    result = understand(
        auth_context, headers,
        "Compare Samsung smartphones, Apple company reputation, and Google Pixel camera quality",
    )
    by_name = {s["name"]: s for s in result["subjects"]}
    assert set(by_name) == {"Samsung", "Apple", "Google Pixel"}
    assert by_name["Samsung"]["subject_type"] == "company_or_brand"
    assert by_name["Apple"]["subject_type"] == "company_or_brand"
    assert by_name["Google Pixel"]["subject_type"] == "product"
    assert "smartphones" in by_name["Samsung"]["context"]
    assert "company" in by_name["Apple"]["context"]
    assert "reputation" in by_name["Apple"]["aspects"]
    assert "camera quality" in by_name["Google Pixel"]["aspects"]


def test_known_comparison_keeps_unlisted_organization(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "mixed-comparison@example.com")
    result = understand(auth_context, headers, "Compare Samsung, Apple, Acme Corp, and Google")
    assert [s["name"] for s in result["subjects"]] == ["Samsung", "Apple", "Acme Corp", "Google"]


def test_more_than_limit_keeps_all_comparison_subjects(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "over-limit@example.com")
    result = understand(
        auth_context, headers,
        "Compare Samsung, Apple, Google, Microsoft, Tesla, Nike, Sony and OpenAI",
    )
    assert len(result["subjects"]) == 8
    assert result["clarification_required"] is True
    assert any("5 or fewer" in q for q in result["clarification_questions"])


def test_complete_claim_recommends_only_review_aids_with_caveat(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "complete-claim@example.com")
    result = understand(auth_context, headers, "Is it true that climate change increases extreme heat?")
    assert result["intent"] == "claim_evaluation"
    assert any(s["subject_type"] == "claim" for s in result["subjects"])
    assert all(
        "does not establish truth" in rec["rationale"]
        for rec in result["recommended_analyses"]
    )


def test_general_information_has_no_unjustified_optional_recommendations(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "general-info@example.com")
    result = understand(auth_context, headers, "What is electric vehicles?")
    assert result["intent"] == "general_information"
    assert result["recommended_analyses"] == []


def test_enabled_analyses_follow_only_the_callers_saved_settings(auth_context: dict) -> None:
    first_id, first_headers = create_verified_user(auth_context, "first-settings-query@example.com")
    _, second_headers = create_verified_user(auth_context, "second-settings-query@example.com")
    with auth_context["sessions"]() as session:
        session.add(
            UserSettings(
                user_id=first_id,
                preferences={
                    "youtube_sampling": {},
                    "analysis": {
                        "sentiment_enabled": True,
                        "engagement_enabled": False,
                        "optional_techniques": {"topic_identification": True},
                    },
                },
            )
        )
        session.commit()
    first = understand(auth_context, first_headers, "Electric vehicle discussions")
    second = understand(auth_context, second_headers, "Electric vehicle discussions")
    assert first["enabled_analyses"] == ["sentiment_analysis", "topic_identification"]
    assert second["enabled_analyses"] == ["sentiment_analysis", "engagement_analysis"]


def test_confirmation_reports_current_preferences_after_settings_change(auth_context: dict) -> None:
    user_id, headers = create_verified_user(auth_context, "confirmation-preference-refresh@example.com")
    interpreted = understand(auth_context, headers, "Electric vehicle discussions")
    with auth_context["sessions"]() as session:
        session.add(UserSettings(user_id=user_id, preferences={
            "analysis": {
                "sentiment_enabled": False,
                "engagement_enabled": True,
                "optional_techniques": {"trend_analysis": True},
            },
        }))
        session.commit()
    response = auth_context["client"].post(
        "/api/v1/query-understanding/confirm", headers=headers,
        json={
            "original_query": interpreted["original_query"],
            "intent": interpreted["intent"],
            "subjects": interpreted["subjects"],
            "context": interpreted["context"],
            "aspects": interpreted["aspects"],
            "time_period": interpreted["time_period"],
            "interpretation_version": interpreted["interpretation_version"],
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["confirmed_interpretation"]["enabled_analyses"] == [
        "engagement_analysis", "trend_analysis"
    ]


def test_user_can_correct_subject_type_intent_and_context(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "correction-query@example.com")
    response = auth_context["client"].post(
        "/api/v1/query-understanding/confirm",
        headers=headers,
        json={
            "original_query": "Samsung is good",
            "intent": "product_reviews",
            "subjects": [
                {"name": "Samsung Galaxy phones", "subject_type": "product"}
            ],
            "context": "Camera quality and battery life",
            "aspects": ["camera quality", "battery life"],
            "time_period": None,
            "interpretation_version": INTERPRETATION_VERSION,
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()["data"]
    assert result["confirmed_interpretation"]["subjects"][0]["subject_type"] == "product"
    assert result["confirmed_interpretation"]["intent"] == "product_reviews"
    assert result["confirmed_interpretation"]["context"] == "Camera quality and battery life"
    assert result["confirmed_interpretation"]["interpretation_version"] == INTERPRETATION_VERSION
    assert result["collection_started"] is False
    with auth_context["sessions"]() as session:
        assert session.query(AnalysisJob).count() == 0


def test_confirmation_rejects_stale_preview_version_and_subject(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "client-version-confirm@example.com")
    interpreted = understand(auth_context, headers, "SpaceX owner")
    assert interpreted["interpretation_version"] == INTERPRETATION_VERSION
    response = auth_context["client"].post(
        "/api/v1/query-understanding/confirm",
        headers=headers,
        json={
            "original_query": interpreted["original_query"],
            "intent": "public_opinions",
            "subjects": [{"name": "spacex owner", "subject_type": "person"}],
            "context": "his cureent details",
            "interpretation_version": "6.1",
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "interpretation_version_unsupported"


def test_user_reviewed_elon_musk_subject_is_not_replaced_by_interpreter(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "spacex-owner-person@example.com")
    interpreted = understand(auth_context, headers, "SpaceX owner")
    response = auth_context["client"].post(
        "/api/v1/query-understanding/confirm",
        headers=headers,
        json={
            "original_query": interpreted["original_query"],
            "intent": "public_opinions",
            "subjects": [{
                "name": "Elon Musk", "subject_type": "person", "aliases": [],
                "context": None, "aspects": [],
            }],
            "context": None, "aspects": [], "time_period": None,
            "interpretation_version": interpreted["interpretation_version"],
        },
    )
    assert response.status_code == 200, response.text
    confirmed = response.json()["data"]["confirmed_interpretation"]
    assert confirmed["subjects"] == [{
        "name": "Elon Musk", "subject_type": "person", "aliases": [],
        "confidence": 1.0, "context": None, "aspects": [],
    }]


def test_confirmation_missing_version_returns_exact_validation_location(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "missing-version-confirm@example.com")
    response = auth_context["client"].post(
        "/api/v1/query-understanding/confirm",
        headers=headers,
        json={
            "original_query": "SpaceX owner",
            "intent": "company_reputation",
            "subjects": [{
                "name": "SpaceX", "subject_type": "company_or_brand",
                "aliases": ["Space X"], "context": None, "aspects": [],
            }],
            "context": None,
            "aspects": [],
            "comparison_relationships": [],
            "time_period": None,
        },
    )
    assert response.status_code == 422
    assert response.json() == {
        "error": {
            "code": "validation_error",
            "message": "Request validation failed.",
            "details": [{
                "field": "body.interpretation_version",
                "message": "Field required",
            }],
        }
    }


def test_understanding_and_confirmation_require_authentication(auth_context: dict) -> None:
    client = auth_context["client"]
    assert client.post("/api/v1/query-understanding", json={"query": "Samsung"}).status_code == 401
    assert client.post(
        "/api/v1/query-understanding/confirm",
        json={
            "original_query": "Samsung",
            "intent": "company_reputation",
            "subjects": [{"name": "Samsung", "subject_type": "company_or_brand"}],
            "interpretation_version": INTERPRETATION_VERSION,
        },
    ).status_code == 401


def test_unverified_user_cannot_use_either_query_endpoint(auth_context: dict) -> None:
    with auth_context["sessions"]() as session:
        user = User(
            name="Unverified Query User",
            email="unverified-query@example.com",
            password_hash="test-only",
            is_verified=False,
        )
        session.add(user)
        session.flush()
        token = attach_auth_session(session, auth_context["settings"], user.id)
        session.commit()
        user_id = user.id
    headers = {
        "Authorization": "Bearer " + token
    }
    client = auth_context["client"]
    understand_response = client.post(
        "/api/v1/query-understanding",
        headers=headers,
        json={"query": "Samsung"},
    )
    confirm_response = client.post(
        "/api/v1/query-understanding/confirm",
        headers=headers,
        json={
            "original_query": "Samsung",
            "intent": "company_reputation",
            "subjects": [{"name": "Samsung", "subject_type": "company_or_brand"}],
            "interpretation_version": INTERPRETATION_VERSION,
        },
    )
    assert understand_response.status_code == 401
    assert confirm_response.status_code == 401
    with auth_context["sessions"]() as session:
        assert session.query(AnalysisJob).count() == 0


def test_query_input_rejects_blank_and_oversized_values(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "invalid-query@example.com")
    for query in ("", "   ", "x" * 1001):
        response = auth_context["client"].post(
            "/api/v1/query-understanding", headers=headers, json={"query": query}
        )
        assert response.status_code == 422


def test_unknown_subject_is_not_misrepresented_as_a_known_entity(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "unknown-query@example.com")
    result = understand(auth_context, headers, "Zorbax")
    assert result["subjects"][0]["subject_type"] == "other"
    assert result["intent"] == "unknown"
    assert result["clarification_required"] is True


def test_confirmation_rejects_unknown_intent_and_unbounded_subject_count(auth_context: dict) -> None:
    _, headers = create_verified_user(auth_context, "invalid-confirm@example.com")
    unknown = auth_context["client"].post(
        "/api/v1/query-understanding/confirm",
        headers=headers,
        json={
            "original_query": "Samsung",
            "intent": "unknown",
            "subjects": [{"name": "Samsung", "subject_type": "company_or_brand"}],
            "interpretation_version": INTERPRETATION_VERSION,
        },
    )
    assert unknown.status_code == 422
    too_many = auth_context["client"].post(
        "/api/v1/query-understanding/confirm",
        headers=headers,
        json={
            "original_query": "Compare many brands",
            "intent": "comparison",
            "subjects": [
                {"name": name, "subject_type": "other"}
                for name in ("A", "B", "C", "D", "E", "F")
            ],
            "interpretation_version": INTERPRETATION_VERSION,
        },
    )
    assert too_many.status_code == 422
