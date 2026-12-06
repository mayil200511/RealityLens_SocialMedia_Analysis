"""Authentication API tests; email delivery and databases are fully isolated."""

from datetime import datetime, timedelta, timezone

import jwt
from sqlalchemy import select

from app.auth.otp import OtpService
from app.auth.email import VerificationEmail
from app.db.models.email_verification import EmailVerification
from app.db.models.auth_session import AuthSession
from app.db.models.login_challenge import LoginChallenge
from app.db.models.user import User
from app.services.auth import _digest
from app.services.auth import AuthService
from app.core.errors import ApiError
from concurrent.futures import ThreadPoolExecutor

REGISTER = {
    "name": "Ada Lovelace",
    "email": "Ada@example.com",
    "password": "correct-horse-battery-staple",
}


def register(context: dict) -> dict:
    response = context["client"].post("/api/v1/auth/register", json=REGISTER)
    assert response.status_code == 202, response.text
    return response.json()["data"]


def verify(context: dict, otp: str | None = None) -> None:
    code = otp or context["email"].messages[-1].code
    response = context["client"].post(
        "/api/v1/auth/verify-email",
        json={"email": REGISTER["email"], "otp": code},
    )
    assert response.status_code == 200, response.text


def test_successful_registration_stores_only_password_and_otp_hashes(auth_context: dict) -> None:
    result = register(auth_context)
    assert result["message"] == "If registration can proceed, verification instructions will be sent."
    assert "otp" not in result
    assert len(auth_context["email"].messages) == 1
    message = auth_context["email"].messages[0]
    assert message.email == "ada@example.com"
    assert message.expires_in_seconds == 600
    with auth_context["sessions"]() as session:
        user = session.scalar(select(User).where(User.email == "ada@example.com"))
        challenge = session.scalar(
            select(EmailVerification).where(EmailVerification.user_id == user.id)
        )
        assert user.name == "Ada Lovelace"
        assert user.password_hash != REGISTER["password"]
        assert challenge.code_hash != message.code
        assert len(challenge.code_hash) == 64
        assert user.is_verified is False


def test_duplicate_email_registration_uses_same_generic_response(auth_context: dict) -> None:
    new_registration = register(auth_context)
    duplicate = {**REGISTER, "email": "ADA@EXAMPLE.COM"}
    response = auth_context["client"].post("/api/v1/auth/register", json=duplicate)
    assert response.status_code == 202
    assert response.json()["data"] == new_registration
    assert len(auth_context["email"].messages) == 1


def test_invalid_email_registration_is_rejected(auth_context: dict) -> None:
    invalid = {**REGISTER, "email": "not-an-email"}
    response = auth_context["client"].post("/api/v1/auth/register", json=invalid)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert len(auth_context["email"].messages) == 0


def test_valid_otp_verifies_account(auth_context: dict) -> None:
    register(auth_context)
    verify(auth_context)
    with auth_context["sessions"]() as session:
        user = session.scalar(select(User).where(User.email == "ada@example.com"))
        assert user.is_verified is True
        challenge = session.scalar(select(EmailVerification).where(EmailVerification.user_id == user.id))
        assert challenge.consumed_at is not None

    reused = auth_context["client"].post(
        "/api/v1/auth/verify-email",
        json={"email": REGISTER["email"], "otp": auth_context["email"].messages[0].code},
    )
    assert reused.status_code == 400


def test_invalid_otp_is_rejected_and_counted(auth_context: dict) -> None:
    register(auth_context)
    response = auth_context["client"].post(
        "/api/v1/auth/verify-email",
        json={"email": REGISTER["email"], "otp": "999999"},
    )
    assert response.status_code == 400
    with auth_context["sessions"]() as session:
        challenge = session.scalar(select(EmailVerification))
        assert challenge.attempt_count == 1


def test_expired_otp_is_rejected(auth_context: dict) -> None:
    register(auth_context)
    with auth_context["sessions"]() as session:
        challenge = session.scalar(select(EmailVerification))
        challenge.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.commit()
    response = auth_context["client"].post(
        "/api/v1/auth/verify-email",
        json={"email": REGISTER["email"], "otp": auth_context["email"].messages[0].code},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_verification"


def test_fifth_invalid_attempt_exhausts_otp(auth_context: dict) -> None:
    register(auth_context)
    for attempt in range(5):
        response = auth_context["client"].post(
            "/api/v1/auth/verify-email",
            json={"email": REGISTER["email"], "otp": "999999"},
        )
        assert response.status_code == 400
        expected = "verification_attempts_exceeded" if attempt == 4 else "invalid_verification"
        assert response.json()["error"]["code"] == expected
    with auth_context["sessions"]() as session:
        challenge = session.scalar(select(EmailVerification))
        assert challenge.attempt_count == 5
        assert challenge.consumed_at is not None
    blocked_correct_code = auth_context["client"].post(
        "/api/v1/auth/verify-email",
        json={"email": REGISTER["email"], "otp": auth_context["email"].messages[0].code},
    )
    assert blocked_correct_code.status_code == 400


def test_resend_cooldown_and_resend_after_cooldown(auth_context: dict) -> None:
    register(auth_context)
    original = auth_context["email"].messages[0].code
    response = auth_context["client"].post(
        "/api/v1/auth/resend-otp", json={"email": REGISTER["email"]}
    )
    assert response.status_code == 202
    assert len(auth_context["email"].messages) == 1

    with auth_context["sessions"]() as session:
        challenge = session.scalar(select(EmailVerification))
        challenge.resend_available_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.commit()
    response = auth_context["client"].post(
        "/api/v1/auth/resend-otp", json={"email": REGISTER["email"]}
    )
    assert response.status_code == 202
    assert len(auth_context["email"].messages) == 2
    assert auth_context["email"].messages[-1].code != original
    old_code = auth_context["client"].post(
        "/api/v1/auth/verify-email",
        json={"email": REGISTER["email"], "otp": original},
    )
    assert old_code.status_code == 400
    verify(auth_context)


def test_login_rejected_before_verification(auth_context: dict) -> None:
    register(auth_context)
    response = auth_context["client"].post(
        "/api/v1/auth/login",
        json={"email": REGISTER["email"], "password": REGISTER["password"]},
    )
    assert response.status_code == 401
    assert response.json()["error"]["message"] == "Invalid email or password."


def test_login_succeeds_after_verification(auth_context: dict) -> None:
    register(auth_context)
    verify(auth_context)
    response = auth_context["client"].post(
        "/api/v1/auth/login",
        json={"email": REGISTER["email"], "password": REGISTER["password"]},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["token_type"] == "bearer"
    assert data["user"]["is_verified"] is True
    assert data["access_token"]


def test_incorrect_password_is_rejected(auth_context: dict) -> None:
    register(auth_context)
    verify(auth_context)
    response = auth_context["client"].post(
        "/api/v1/auth/login",
        json={"email": REGISTER["email"], "password": "incorrect-password"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["message"] == "Invalid email or password."


def test_unknown_email_uses_the_same_login_error(auth_context: dict) -> None:
    response = auth_context["client"].post(
        "/api/v1/auth/login",
        json={"email": "unknown@example.com", "password": REGISTER["password"]},
    )
    assert response.status_code == 401
    assert response.json()["error"]["message"] == "Invalid email or password."


def test_email_delivery_failure_returns_sanitized_service_error(
    auth_context: dict, monkeypatch, caplog
) -> None:
    attempted_codes: list[str] = []
    attempts = 0

    def fail_delivery(email: str, code: str, expires_in_seconds: int) -> None:
        nonlocal attempts
        attempts += 1
        attempted_codes.append(code)
        if attempts == 1:
            raise RuntimeError(f"SMTP password is private; attempted OTP {code}")
        auth_context["email"].messages.append(
            VerificationEmail(email, code, expires_in_seconds)
        )

    monkeypatch.setattr(auth_context["email"], "send_verification_code", fail_delivery)
    response = auth_context["client"].post("/api/v1/auth/register", json=REGISTER)

    assert response.status_code == 202
    assert response.json()["data"]["message"] == (
        "If registration can proceed, verification instructions will be sent."
    )
    assert "SMTP password" not in response.text
    assert attempted_codes[0] not in response.text
    assert "SMTP password" not in caplog.text
    assert attempted_codes[0] not in caplog.text
    with auth_context["sessions"]() as session:
        user = session.scalar(select(User).where(User.email == "ada@example.com"))
        challenge = session.scalar(select(EmailVerification).where(EmailVerification.user_id == user.id))
        assert user.is_verified is False
        assert challenge.consumed_at is None
        assert OtpService(auth_context["settings"]).matches(
            user.id, attempted_codes[0], challenge.code_hash
        )

    # During cooldown the response stays generic and no additional email is sent.
    first_resend = auth_context["client"].post(
        "/api/v1/auth/resend-otp", json={"email": REGISTER["email"]}
    )
    assert first_resend.status_code == 202
    assert attempts == 1

    with auth_context["sessions"]() as session:
        challenge = session.scalar(select(EmailVerification))
        challenge.resend_available_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.commit()

    retry = auth_context["client"].post(
        "/api/v1/auth/resend-otp", json={"email": REGISTER["email"]}
    )
    assert retry.status_code == 202
    assert attempts == 2
    assert len(auth_context["email"].messages) == 1
    new_code = auth_context["email"].messages[0].code
    assert new_code != attempted_codes[0]

    with auth_context["sessions"]() as session:
        user = session.scalar(select(User).where(User.email == "ada@example.com"))
        challenge = session.scalar(select(EmailVerification).where(EmailVerification.user_id == user.id))
        assert user.is_verified is False
        assert OtpService(auth_context["settings"]).matches(user.id, new_code, challenge.code_hash)
        assert not OtpService(auth_context["settings"]).matches(
            user.id, attempted_codes[0], challenge.code_hash
        )

    stale = auth_context["client"].post(
        "/api/v1/auth/verify-email",
        json={"email": REGISTER["email"], "otp": attempted_codes[0]},
    )
    assert stale.status_code == 400
    verify(auth_context, new_code)


def test_invalid_and_expired_jwts_are_rejected(auth_context: dict) -> None:
    client = auth_context["client"]
    invalid = client.get("/api/v1/users/me", headers={"Authorization": "Bearer not-a-jwt"})
    assert invalid.status_code == 401

    secret = auth_context["settings"].auth_secret_key.get_secret_value()
    expired = jwt.encode(
        {
            "sub": "00000000-0000-0000-0000-000000000001",
            "type": "access",
            "exp": datetime.now(timezone.utc) - timedelta(seconds=1),
        },
        secret,
        algorithm="HS256",
    )
    response = client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {expired}"})
    assert response.status_code == 401


def test_protected_current_user_endpoint(auth_context: dict) -> None:
    register(auth_context)
    verify(auth_context)
    login = auth_context["client"].post(
        "/api/v1/auth/login",
        json={"email": REGISTER["email"], "password": REGISTER["password"]},
    )
    token = login.json()["data"]["access_token"]
    response = auth_context["client"].get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 200
    assert response.json()["data"]["email"] == "ada@example.com"
    assert auth_context["client"].get("/api/v1/users/me").status_code == 401


def test_logout_revokes_only_the_current_session(auth_context: dict) -> None:
    register(auth_context)
    verify(auth_context)
    login = auth_context["client"].post(
        "/api/v1/auth/login",
        json={"email": REGISTER["email"], "password": REGISTER["password"]},
    )
    token = login.json()["data"]["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert auth_context["client"].post("/api/v1/auth/logout", headers=headers).status_code == 200
    assert auth_context["client"].get("/api/v1/users/me", headers=headers).status_code == 401
    assert auth_context["client"].post("/api/v1/auth/refresh").status_code == 403


def verified_login(context: dict) -> dict:
    register(context)
    verify(context)
    return context["client"].post(
        "/api/v1/auth/login",
        json={"email": REGISTER["email"], "password": REGISTER["password"]},
    )


def test_first_login_creates_persistent_session_and_secure_refresh_cookies(auth_context: dict) -> None:
    email_count_before_login = len(auth_context["email"].messages)
    login = verified_login(auth_context)
    assert login.status_code == 200
    assert len(auth_context["email"].messages) == email_count_before_login + 1
    assert login.json()["data"]["access_token"]
    refresh_cookie = login.cookies.get("realitylens_refresh")
    csrf_cookie = login.cookies.get("realitylens_csrf")
    assert refresh_cookie and csrf_cookie
    refresh_header = login.headers.get("set-cookie", "").lower()
    assert "realitylens_refresh=" in refresh_header
    assert "httponly" in refresh_header
    assert "samesite=strict" in refresh_header
    cookie_headers = [header.lower() for header in login.headers.get_list("set-cookie")]
    assert any("realitylens_refresh=" in header and "path=/api/v1/auth" in header for header in cookie_headers)
    assert any("realitylens_csrf=" in header and "path=/" in header and "httponly" not in header for header in cookie_headers)
    with auth_context["sessions"]() as session:
        current = session.scalar(select(AuthSession))
        assert current is not None
        assert current.refresh_token_hash == _digest(refresh_cookie)
        assert current.refresh_token_hash != refresh_cookie
        assert current.revoked_at is None


def test_second_login_requires_email_otp_then_replaces_session_atomically(auth_context: dict) -> None:
    first = verified_login(auth_context)
    old_token = first.json()["data"]["access_token"]
    old_refresh = first.cookies.get("realitylens_refresh")
    old_email_count = len(auth_context["email"].messages)
    second = auth_context["client"].post(
        "/api/v1/auth/login",
        json={"email": REGISTER["email"], "password": REGISTER["password"]},
    )
    assert second.status_code == 202
    challenge_data = second.json()["data"]
    assert challenge_data["status"] == "otp_required"
    assert "access_token" not in challenge_data
    assert len(auth_context["email"].messages) == old_email_count + 1
    assert auth_context["client"].get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {old_token}"}
    ).status_code == 200

    with auth_context["sessions"]() as session:
        challenge = session.scalar(select(LoginChallenge))
        previous = session.scalar(select(AuthSession))
        assert challenge is not None and str(challenge.id) == challenge_data["challenge_id"]
        previous_session_id = previous.session_id

    verified = auth_context["client"].post(
        "/api/v1/auth/login/verify",
        json={"challenge_id": challenge_data["challenge_id"], "otp": auth_context["email"].messages[-1].code},
    )
    assert verified.status_code == 200, verified.text
    new_token = verified.json()["data"]["access_token"]
    new_refresh = verified.cookies.get("realitylens_refresh")
    assert new_refresh and new_refresh != old_refresh
    assert auth_context["client"].get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {old_token}"}
    ).status_code == 401
    assert auth_context["client"].get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {new_token}"}
    ).status_code == 200
    with auth_context["sessions"]() as session:
        current = session.scalar(select(AuthSession))
        challenge = session.scalar(select(LoginChallenge))
        assert current.session_id != previous_session_id
        assert current.refresh_token_hash == _digest(new_refresh)
        assert challenge.consumed_at is not None


def test_incorrect_and_expired_login_otp_preserve_existing_session(auth_context: dict) -> None:
    first = verified_login(auth_context)
    old_token = first.json()["data"]["access_token"]
    challenge_response = auth_context["client"].post(
        "/api/v1/auth/login",
        json={"email": REGISTER["email"], "password": REGISTER["password"]},
    )
    challenge_id = challenge_response.json()["data"]["challenge_id"]
    incorrect = auth_context["client"].post(
        "/api/v1/auth/login/verify",
        json={"challenge_id": challenge_id, "otp": "999999"},
    )
    assert incorrect.status_code == 401
    assert auth_context["client"].get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {old_token}"}
    ).status_code == 200
    with auth_context["sessions"]() as session:
        challenge = session.scalar(select(LoginChallenge))
        challenge.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.commit()
    expired = auth_context["client"].post(
        "/api/v1/auth/login/verify",
        json={"challenge_id": challenge_id, "otp": auth_context["email"].messages[-1].code},
    )
    assert expired.status_code == 401
    assert auth_context["client"].get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {old_token}"}
    ).status_code == 200


def test_login_otp_attempts_are_limited_without_replacing_the_active_session(auth_context: dict) -> None:
    first = verified_login(auth_context)
    old_token = first.json()["data"]["access_token"]
    pending = auth_context["client"].post(
        "/api/v1/auth/login",
        json={"email": REGISTER["email"], "password": REGISTER["password"]},
    ).json()["data"]
    for attempt in range(5):
        response = auth_context["client"].post(
            "/api/v1/auth/login/verify",
            json={"challenge_id": pending["challenge_id"], "otp": "999999"},
        )
        assert response.status_code == (429 if attempt == 4 else 401)
    correct_after_limit = auth_context["client"].post(
        "/api/v1/auth/login/verify",
        json={"challenge_id": pending["challenge_id"], "otp": auth_context["email"].messages[-1].code},
    )
    assert correct_after_limit.status_code == 401
    assert auth_context["client"].get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {old_token}"}
    ).status_code == 200


def test_login_otp_resend_cooldown_and_maximum(auth_context: dict) -> None:
    verified_login(auth_context)
    pending = auth_context["client"].post(
        "/api/v1/auth/login",
        json={"email": REGISTER["email"], "password": REGISTER["password"]},
    ).json()["data"]
    challenge_id = pending["challenge_id"]
    initial_count = len(auth_context["email"].messages)
    resend_body = {"challenge_id": challenge_id}
    response = auth_context["client"].post("/api/v1/auth/login/resend", json=resend_body)
    assert response.status_code == 202
    assert len(auth_context["email"].messages) == initial_count

    for expected_resends in range(1, 4):
        with auth_context["sessions"]() as session:
            challenge = session.scalar(select(LoginChallenge))
            challenge.resend_available_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            session.commit()
        response = auth_context["client"].post("/api/v1/auth/login/resend", json=resend_body)
        assert response.status_code == 202
        assert len(auth_context["email"].messages) == initial_count + expected_resends

    with auth_context["sessions"]() as session:
        challenge = session.scalar(select(LoginChallenge))
        challenge.resend_available_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.commit()
    auth_context["client"].post("/api/v1/auth/login/resend", json=resend_body)
    assert len(auth_context["email"].messages) == initial_count + 3


def test_concurrent_login_otp_verification_consumes_challenge_once(auth_context: dict) -> None:
    first = verified_login(auth_context)
    old_token = first.json()["data"]["access_token"]
    pending = auth_context["client"].post(
        "/api/v1/auth/login",
        json={"email": REGISTER["email"], "password": REGISTER["password"]},
    ).json()["data"]
    body = {
        "challenge_id": pending["challenge_id"],
        "otp": auth_context["email"].messages[-1].code,
    }
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _index: auth_context["client"].post("/api/v1/auth/login/verify", json=body), range(2)))
    assert sorted(response.status_code for response in responses) == [200, 401]
    with auth_context["sessions"]() as session:
        challenge = session.scalar(select(LoginChallenge))
        current = session.scalar(select(AuthSession))
        assert challenge.consumed_at is not None
        assert current.generation == 2
    assert auth_context["client"].get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {old_token}"}
    ).status_code == 401


def test_refresh_rotates_cookie_and_rejects_reuse(auth_context: dict) -> None:
    login = verified_login(auth_context)
    access = login.json()["data"]["access_token"]
    old_refresh = login.cookies.get("realitylens_refresh")
    csrf = login.cookies.get("realitylens_csrf")
    assert old_refresh and csrf
    refreshed = auth_context["client"].post(
        "/api/v1/auth/refresh", headers={"X-CSRF-Token": csrf}
    )
    assert refreshed.status_code == 200, refreshed.text
    rotated_refresh = refreshed.cookies.get("realitylens_refresh")
    assert rotated_refresh and rotated_refresh != old_refresh
    new_access = refreshed.json()["data"]["access_token"]
    assert new_access != access
    assert auth_context["client"].get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {new_access}"}
    ).status_code == 200

    auth_context["client"].cookies.clear()
    auth_context["client"].cookies.set("realitylens_refresh", old_refresh, path="/api/v1/auth")
    auth_context["client"].cookies.set("realitylens_csrf", csrf, path="/api/v1/auth")
    reused = auth_context["client"].post(
        "/api/v1/auth/refresh", headers={"X-CSRF-Token": csrf},
    )
    assert reused.status_code == 401
    assert reused.json()["error"]["code"] == "refresh_token_reuse"
    assert auth_context["client"].get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {new_access}"}
    ).status_code == 401


def test_concurrent_refresh_with_same_token_is_single_use(auth_context: dict) -> None:
    login = verified_login(auth_context)
    refresh_cookie = login.cookies.get("realitylens_refresh")
    csrf = login.cookies.get("realitylens_csrf")

    def refresh_once() -> int:
        with auth_context["sessions"]() as session:
            service = AuthService(session, auth_context["email"], auth_context["settings"])
            try:
                service.refresh_session(refresh_cookie, csrf, csrf)
                return 200
            except ApiError as exc:
                return exc.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(lambda _index: refresh_once(), range(2)))
    assert sorted(statuses) == [200, 401]
    with auth_context["sessions"]() as session:
        current = session.scalar(select(AuthSession))
        assert current.generation == 2
        assert current.revoked_at is not None


def test_refresh_requires_csrf_and_revoked_session_cannot_refresh(auth_context: dict) -> None:
    login = verified_login(auth_context)
    access = login.json()["data"]["access_token"]
    assert auth_context["client"].post("/api/v1/auth/refresh").status_code == 403
    assert auth_context["client"].get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {access}"}
    ).status_code == 200
    assert auth_context["client"].post(
        "/api/v1/auth/logout", headers={"Authorization": f"Bearer {access}"}
    ).status_code == 200
    csrf = login.cookies.get("realitylens_csrf")
    auth_context["client"].cookies.set(
        "realitylens_refresh", login.cookies.get("realitylens_refresh"), path="/api/v1/auth"
    )
    auth_context["client"].cookies.set("realitylens_csrf", csrf, path="/api/v1/auth")
    rejected = auth_context["client"].post(
        "/api/v1/auth/refresh",
        headers={"X-CSRF-Token": csrf},
    )
    assert rejected.status_code == 401


def test_concurrent_login_attempts_yield_one_session_and_one_otp_challenge(auth_context: dict) -> None:
    register(auth_context)
    verify(auth_context)
    body = {"email": REGISTER["email"], "password": REGISTER["password"]}
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _index: auth_context["client"].post("/api/v1/auth/login", json=body), range(2)))
    assert sorted(response.status_code for response in responses) == [200, 202]
    with auth_context["sessions"]() as session:
        assert len(list(session.scalars(select(AuthSession)))) == 1
        assert len(list(session.scalars(select(LoginChallenge)))) == 1
