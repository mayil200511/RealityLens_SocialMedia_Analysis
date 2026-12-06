"""Per-user analysis preference API validation tests."""

from uuid import UUID

from auth_test_support import attach_auth_session
from app.db.models.user import User


def user_headers(context: dict, email: str) -> dict[str, str]:
    with context["sessions"]() as session:
        user = User(
            name="Settings User",
            email=email,
            password_hash="unused-test-hash",
            is_verified=True,
        )
        session.add(user)
        session.flush()
        token = attach_auth_session(session, context["settings"], user.id)
        session.commit()
    return {"Authorization": f"Bearer {token}"}


def test_settings_endpoint_requires_authentication(auth_context: dict) -> None:
    response = auth_context["client"].get("/api/v1/users/me/settings")
    assert response.status_code == 401


def test_settings_defaults_include_mandatory_analysis(auth_context: dict) -> None:
    headers = user_headers(auth_context, "settings@example.com")
    response = auth_context["client"].get("/api/v1/users/me/settings", headers=headers)
    assert response.status_code == 200
    preferences = response.json()["data"]["preferences"]
    assert preferences["youtube_sampling"] == {
        "max_relevant_videos": 5,
        "comments_per_video": 100,
        "max_target_comments": 500,
    }
    assert preferences["analysis"]["sentiment_enabled"] is True
    assert preferences["analysis"]["engagement_enabled"] is True
    assert preferences["analysis"]["optional_techniques"] == {
        "keyword_extraction": False,
        "topic_identification": False,
        "aspect_based_sentiment": False,
        "emotion_analysis": False,
        "trend_analysis": False,
        "text_similarity": False,
    }


def test_settings_update_is_persisted_for_current_user(auth_context: dict) -> None:
    headers = user_headers(auth_context, "settings-update@example.com")
    payload = {
        "youtube_sampling": {
            "max_relevant_videos": 4,
            "comments_per_video": 50,
            "max_target_comments": 200,
        },
        "analysis": {
            "sentiment_enabled": False,
            "engagement_enabled": True,
            "optional_techniques": {
                "keyword_extraction": False,
                "topic_identification": False,
                "aspect_based_sentiment": False,
                "emotion_analysis": False,
                "trend_analysis": True,
                "text_similarity": False,
            },
        },
    }
    updated = auth_context["client"].put(
        "/api/v1/users/me/settings", headers=headers, json=payload
    )
    retrieved = auth_context["client"].get(
        "/api/v1/users/me/settings", headers=headers
    )
    assert updated.status_code == 200
    assert retrieved.status_code == 200
    assert retrieved.json()["data"]["preferences"] == payload
    assert updated.json()["data"]["user_id"]


def test_enabled_but_unsupported_analysis_preference_is_rejected(auth_context: dict) -> None:
    headers = user_headers(auth_context, "unsupported-analysis-pref@example.com")
    response = auth_context["client"].put(
        "/api/v1/users/me/settings",
        headers=headers,
        json={"analysis": {"optional_techniques": {"keyword_extraction": True}}},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "analysis_unavailable"


def test_settings_cannot_exceed_configured_sampling_limits(auth_context: dict) -> None:
    headers = user_headers(auth_context, "settings-limit@example.com")
    response = auth_context["client"].put(
        "/api/v1/users/me/settings",
        headers=headers,
        json={
            "youtube_sampling": {
                "max_relevant_videos": 21,
                "comments_per_video": 100,
                "max_target_comments": 500,
            },
            "analysis": {},
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "sampling_limit_exceeded"


def test_settings_cannot_exceed_sampled_comment_product(auth_context: dict) -> None:
    headers = user_headers(auth_context, "settings-product@example.com")
    response = auth_context["client"].put(
        "/api/v1/users/me/settings",
        headers=headers,
        json={
            "youtube_sampling": {
                "max_relevant_videos": 2,
                "comments_per_video": 10,
                "max_target_comments": 30,
            },
            "analysis": {},
        },
    )
    assert response.status_code == 422


def test_direct_job_creation_requires_reviewed_draft(auth_context: dict) -> None:
    headers = user_headers(auth_context, "settings-job@example.com")
    response = auth_context["client"].put(
        "/api/v1/users/me/settings",
        headers=headers,
        json={
            "youtube_sampling": {
                "max_relevant_videos": 5,
                "comments_per_video": 100,
                "max_target_comments": 500,
            },
            "analysis": {
                "optional_techniques": {"topic_identification": True}
            },
        },
    )
    assert response.status_code == 200
    job = auth_context["client"].post(
        "/api/v1/analyses",
        headers=headers,
        json={"query": "topics", "selected_sources": ["youtube"]},
    )
    assert job.status_code == 409
    assert job.json()["error"]["code"] == "analysis_draft_required"
