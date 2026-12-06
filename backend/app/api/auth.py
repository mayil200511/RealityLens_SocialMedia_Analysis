"""Thin authentication HTTP routes; business rules live in AuthService."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, status

from app.auth.dependencies import AuthenticatedSession, get_auth_service, get_current_auth_session
from app.core.errors import ApiError
from app.db.models.user import User
from app.schemas.auth import (
    EmailRequest,
    LoginRequest,
    LoginOtpRequest,
    LoginOtpResendRequest,
    LoginChallengeResponse,
    MessageResponse,
    RegisterRequest,
    TokenResponse,
    UserResponse,
    VerificationResponse,
    VerifyEmailRequest,
)
from app.schemas.common import ApiResponse
from app.services.auth import AuthService, LoginChallengeRequired, SessionCredentials

router = APIRouter(prefix="/auth", tags=["authentication"])
REFRESH_COOKIE = "realitylens_refresh"
CSRF_COOKIE = "realitylens_csrf"


def _set_session_cookies(response: Response, credentials: SessionCredentials, settings) -> None:
    path = f"{settings.api_prefix}/auth"
    response.set_cookie(
        REFRESH_COOKIE,
        credentials.refresh_cookie,
        max_age=credentials.refresh_expires_in,
        httponly=True,
        secure=settings.auth_cookie_secure,
        samesite="strict",
        path=path,
    )
    response.set_cookie(
        CSRF_COOKIE,
        credentials.csrf_token,
        max_age=credentials.refresh_expires_in,
        httponly=False,
        secure=settings.auth_cookie_secure,
        samesite="strict",
        # The frontend reads this non-secret double-submit value to set the
        # refresh header. The opaque refresh cookie remains scoped to /auth.
        path="/",
    )


def _clear_session_cookies(response: Response, settings) -> None:
    path = f"{settings.api_prefix}/auth"
    response.delete_cookie(REFRESH_COOKIE, path=path, secure=settings.auth_cookie_secure, httponly=True, samesite="strict")
    response.delete_cookie(CSRF_COOKIE, path="/", secure=settings.auth_cookie_secure, httponly=False, samesite="strict")


@router.post("/register", response_model=ApiResponse[MessageResponse], status_code=status.HTTP_202_ACCEPTED)
def register(
    body: RegisterRequest,
    auth: Annotated[AuthService, Depends(get_auth_service)],
) -> ApiResponse[MessageResponse]:
    try:
        auth.register(body.name, str(body.email), body.password.get_secret_value())
    except ApiError as exc:
        if exc.code != "email_delivery_unavailable":
            raise
    return ApiResponse(
        data=MessageResponse(
            message="If registration can proceed, verification instructions will be sent."
        )
    )


@router.post("/verify-email", response_model=ApiResponse[VerificationResponse])
def verify_email(
    body: VerifyEmailRequest,
    auth: Annotated[AuthService, Depends(get_auth_service)],
) -> ApiResponse[VerificationResponse]:
    user = auth.verify_email(str(body.email), body.otp)
    return ApiResponse(data=VerificationResponse(user=UserResponse.model_validate(user, from_attributes=True)))


@router.post("/resend-otp", response_model=ApiResponse[MessageResponse], status_code=status.HTTP_202_ACCEPTED)
def resend_otp(
    body: EmailRequest,
    auth: Annotated[AuthService, Depends(get_auth_service)],
) -> ApiResponse[MessageResponse]:
    try:
        auth.resend_otp(str(body.email))
    except ApiError as exc:
        if exc.code != "email_delivery_unavailable":
            raise
    return ApiResponse(
        data=MessageResponse(
            message="If verification is needed, a code has been sent when the resend cooldown allows."
        )
    )


@router.post("/login", response_model=ApiResponse[TokenResponse | LoginChallengeResponse])
def login(
    body: LoginRequest,
    response: Response,
    auth: Annotated[AuthService, Depends(get_auth_service)],
) -> ApiResponse[TokenResponse | LoginChallengeResponse]:
    outcome = auth.login(str(body.email), body.password.get_secret_value())
    if isinstance(outcome, LoginChallengeRequired):
        response.status_code = status.HTTP_202_ACCEPTED
        return ApiResponse(data=LoginChallengeResponse(
            challenge_id=outcome.challenge_id,
            expires_in=outcome.expires_in,
        ))
    _set_session_cookies(response, outcome, auth.settings)
    return ApiResponse(
        data=TokenResponse(
            access_token=outcome.access_token,
            expires_in=outcome.expires_in,
            user=UserResponse.model_validate(outcome.user, from_attributes=True),
        )
    )


@router.post("/login/verify", response_model=ApiResponse[TokenResponse])
def verify_login(
    body: LoginOtpRequest,
    response: Response,
    auth: Annotated[AuthService, Depends(get_auth_service)],
) -> ApiResponse[TokenResponse]:
    credentials = auth.verify_login_otp(body.challenge_id, body.otp)
    _set_session_cookies(response, credentials, auth.settings)
    return ApiResponse(data=TokenResponse(
        access_token=credentials.access_token,
        expires_in=credentials.expires_in,
        user=UserResponse.model_validate(credentials.user, from_attributes=True),
    ))


@router.post("/login/resend", response_model=ApiResponse[MessageResponse], status_code=status.HTTP_202_ACCEPTED)
def resend_login_otp(
    body: LoginOtpResendRequest,
    auth: Annotated[AuthService, Depends(get_auth_service)],
) -> ApiResponse[MessageResponse]:
    auth.resend_login_otp(body.challenge_id)
    return ApiResponse(data=MessageResponse(message="If the login challenge is active, a code may be sent when limits allow."))


@router.post("/refresh", response_model=ApiResponse[TokenResponse])
def refresh(
    request: Request,
    response: Response,
    auth: Annotated[AuthService, Depends(get_auth_service)],
) -> ApiResponse[TokenResponse]:
    credentials = auth.refresh_session(
        request.cookies.get(REFRESH_COOKIE),
        request.cookies.get(CSRF_COOKIE),
        request.headers.get("X-CSRF-Token"),
    )
    _set_session_cookies(response, credentials, auth.settings)
    return ApiResponse(data=TokenResponse(
        access_token=credentials.access_token,
        expires_in=credentials.expires_in,
        user=UserResponse.model_validate(credentials.user, from_attributes=True),
    ))


@router.post("/logout", response_model=ApiResponse[MessageResponse])
def logout(
    response: Response,
    authenticated: Annotated[AuthenticatedSession, Depends(get_current_auth_session)],
    auth: Annotated[AuthService, Depends(get_auth_service)],
) -> ApiResponse[MessageResponse]:
    auth.revoke_session(authenticated.user.id, authenticated.session.session_id)
    _clear_session_cookies(response, auth.settings)
    return ApiResponse(
        data=MessageResponse(message="The current session was logged out.")
    )
