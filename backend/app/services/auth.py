"""Registration, email verification, OTP resend, and login workflows."""

from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
import hashlib
import hmac
import logging
import secrets
from threading import RLock
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.email import EmailDelivery
from app.auth.otp import OtpService
from app.auth.passwords import PasswordService
from app.auth.tokens import TokenService
from app.core.config import Settings
from app.core.errors import ApiError
from app.db.models.email_verification import EmailVerification
from app.db.models.auth_session import AuthSession
from app.db.models.login_challenge import LoginChallenge
from app.db.models.user import User

INVALID_LOGIN = "Invalid email or password."
INVALID_OTP = "Verification code is invalid or expired."
logger = logging.getLogger(__name__)
_auth_locks = tuple(RLock() for _ in range(64))


@dataclass(frozen=True)
class SessionCredentials:
    access_token: str
    refresh_cookie: str
    csrf_token: str
    expires_in: int
    refresh_expires_in: int
    user: User


@dataclass(frozen=True)
class LoginChallengeRequired:
    challenge_id: UUID
    expires_in: int


def _auth_lock(user_id: UUID) -> RLock:
    # The database row lock is authoritative across processes. This local lock
    # also makes SQLite-backed development/tests serialize same-account writes.
    return _auth_locks[user_id.int % len(_auth_locks)]


def _session_lock(session_id: UUID) -> RLock:
    """Serialize same-session refreshes before their first database read."""
    return _auth_locks[session_id.int % len(_auth_locks)]


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    """SQLite may return timezone columns as naive datetimes; treat them as UTC."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class AuthService:
    """Keep auth routes thin by owning persistence and auth policy here."""

    def __init__(
        self,
        db: Session,
        email_delivery: EmailDelivery,
        settings: Settings,
        now_provider=utc_now,
    ) -> None:
        self.db = db
        self.email_delivery = email_delivery
        self.settings = settings
        self.now = now_provider
        self.passwords = PasswordService()
        self.otp = OtpService(settings)
        self.tokens = TokenService(settings)

    @staticmethod
    def normalize_email(email: str) -> str:
        return email.strip().lower()

    def register(self, name: str, email: str, password: str) -> None:
        normalized_email = self.normalize_email(email)
        if self.db.scalar(select(User).where(User.email == normalized_email)):
            return

        user = User(
            name=name.strip(),
            email=normalized_email,
            password_hash=self.passwords.hash(password),
            is_verified=False,
        )
        self.db.add(user)
        try:
            self.db.flush()
            code = self._issue_otp(user)
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            # A concurrent duplicate gets the same public outcome as an existing
            # address; do not reveal uniqueness conflicts through the API.
            return

        self._deliver_code(user.email, code, self.settings.otp_expiry_seconds)

    def _issue_otp(self, user: User) -> str:
        now = self.now()
        code = self.otp.generate()
        challenge = self.db.scalar(
            select(EmailVerification)
            .where(EmailVerification.user_id == user.id)
            .with_for_update()
        )
        if challenge is None:
            challenge = EmailVerification(user_id=user.id)
            self.db.add(challenge)
        challenge.code_hash = self.otp.digest(user.id, code)
        challenge.expires_at = now + timedelta(seconds=self.settings.otp_expiry_seconds)
        challenge.resend_available_at = now + timedelta(
            seconds=self.settings.otp_resend_cooldown_seconds
        )
        challenge.consumed_at = None
        challenge.attempt_count = 0
        return code

    def _deliver_code(self, email: str, code: str, expiry: int) -> None:
        try:
            self.email_delivery.send_verification_code(email, code, expiry)
        except Exception as exc:
            # Log only the event; provider exceptions can contain sensitive detail.
            logger.warning("Verification email delivery failed.")
            raise ApiError(
                503,
                "email_delivery_unavailable",
                "Verification email could not be sent. You may request another code later.",
            ) from exc

    def verify_email(self, email: str, code: str) -> User:
        normalized_email = self.normalize_email(email)
        user = self.db.scalar(select(User).where(User.email == normalized_email))
        if user is None or user.is_verified:
            raise ApiError(400, "invalid_verification", INVALID_OTP)

        challenge = self.db.scalar(
            select(EmailVerification)
            .where(EmailVerification.user_id == user.id)
            .with_for_update()
        )
        if challenge is None or challenge.consumed_at is not None:
            raise ApiError(400, "invalid_verification", INVALID_OTP)

        now = self.now()
        if as_utc(challenge.expires_at) <= as_utc(now):
            challenge.consumed_at = now
            self.db.commit()
            raise ApiError(400, "invalid_verification", INVALID_OTP)

        if challenge.attempt_count >= self.settings.otp_max_attempts:
            raise ApiError(400, "verification_attempts_exceeded", INVALID_OTP)

        if not self.otp.matches(user.id, code, challenge.code_hash):
            challenge.attempt_count += 1
            exhausted = challenge.attempt_count >= self.settings.otp_max_attempts
            if exhausted:
                challenge.consumed_at = now
            self.db.commit()
            if exhausted:
                raise ApiError(400, "verification_attempts_exceeded", INVALID_OTP)
            raise ApiError(400, "invalid_verification", INVALID_OTP)

        challenge.consumed_at = now
        user.is_verified = True
        self.db.commit()
        return user

    def resend_otp(self, email: str) -> None:
        normalized_email = self.normalize_email(email)
        user = self.db.scalar(select(User).where(User.email == normalized_email))
        if user is None or user.is_verified:
            return
        challenge = self.db.scalar(
            select(EmailVerification)
            .where(EmailVerification.user_id == user.id)
            .with_for_update()
        )
        if challenge is None:
            return
        now = self.now()
        if as_utc(now) < as_utc(challenge.resend_available_at):
            return

        code = self.otp.generate()
        challenge.code_hash = self.otp.digest(user.id, code)
        challenge.expires_at = now + timedelta(seconds=self.settings.otp_expiry_seconds)
        challenge.resend_available_at = now + timedelta(
            seconds=self.settings.otp_resend_cooldown_seconds
        )
        challenge.consumed_at = None
        challenge.attempt_count = 0
        self.db.commit()
        self._deliver_code(user.email, code, self.settings.otp_expiry_seconds)

    def login(self, email: str, password: str) -> SessionCredentials | LoginChallengeRequired:
        normalized_email = self.normalize_email(email)
        user = self.db.scalar(select(User).where(User.email == normalized_email))
        valid_password = self.passwords.verify_for_login(
            password, user.password_hash if user is not None else None
        )
        if user is None or not valid_password or not user.is_verified:
            raise ApiError(401, "invalid_credentials", INVALID_LOGIN)

        code = None
        challenge = None
        with _auth_lock(user.id):
            user = self.db.scalar(select(User).where(User.id == user.id).with_for_update())
            if user is None or not user.is_verified:
                raise ApiError(401, "invalid_credentials", INVALID_LOGIN)
            now = self.now()
            current = self.db.scalar(
                select(AuthSession).where(AuthSession.user_id == user.id).with_for_update()
            )
            if self._session_is_active(current, now):
                challenge, code = self._issue_login_challenge_locked(user)
                if code is not None:
                    self.db.commit()
            else:
                try:
                    credentials = self._create_or_replace_session(user, current, commit=True)
                    return credentials
                except IntegrityError:
                    # A concurrent first login can win the unique account-session
                    # slot. Reload under the account lock and require OTP for the loser.
                    self.db.rollback()
                    user = self.db.scalar(select(User).where(User.id == user.id).with_for_update())
                    current = self.db.scalar(
                        select(AuthSession).where(AuthSession.user_id == user.id).with_for_update()
                    )
                    if not self._session_is_active(current, self.now()):
                        raise ApiError(503, "session_creation_failed", "Login could not be completed.")
                    challenge, code = self._issue_login_challenge_locked(user)
                    if code is not None:
                        self.db.commit()
        if code is not None:
            self._deliver_code(user.email, code, self.settings.otp_expiry_seconds)
        assert challenge is not None
        return challenge

    @staticmethod
    def _session_is_active(session: AuthSession | None, now: datetime) -> bool:
        return bool(
            session is not None
            and session.revoked_at is None
            and as_utc(session.refresh_expires_at) > as_utc(now)
        )

    def _issue_login_challenge_locked(
        self, user: User
    ) -> tuple[LoginChallengeRequired, str | None]:
        now = self.now()
        challenge = self.db.scalar(
            select(LoginChallenge).where(LoginChallenge.user_id == user.id).with_for_update()
        )
        active = bool(
            challenge is not None
            and challenge.consumed_at is None
            and as_utc(challenge.expires_at) > as_utc(now)
        )
        if active and (
            as_utc(now) < as_utc(challenge.resend_available_at)
            or challenge.resend_count >= self.settings.login_otp_max_resends
        ):
            remaining = max(0, int((as_utc(challenge.expires_at) - as_utc(now)).total_seconds()))
            return LoginChallengeRequired(challenge.id, remaining), None

        code = self.otp.generate()
        challenge_id = uuid4()
        if challenge is None:
            challenge = LoginChallenge(id=challenge_id, user_id=user.id)
            self.db.add(challenge)
            resend_count = 0
        elif active:
            challenge_id = challenge.id
            resend_count = challenge.resend_count + 1
        else:
            resend_count = 0
        challenge.id = challenge_id
        challenge.code_hash = self.otp.digest(user.id, code, purpose="login")
        challenge.expires_at = now + timedelta(seconds=self.settings.otp_expiry_seconds)
        challenge.resend_available_at = now + timedelta(
            seconds=self.settings.otp_resend_cooldown_seconds
        )
        challenge.consumed_at = None
        challenge.attempt_count = 0
        challenge.resend_count = resend_count
        self.db.flush()
        return LoginChallengeRequired(challenge.id, self.settings.otp_expiry_seconds), code

    def resend_login_otp(self, challenge_id: UUID) -> None:
        challenge = self.db.scalar(
            select(LoginChallenge).where(LoginChallenge.id == challenge_id)
        )
        if challenge is None:
            return
        email = None
        code = None
        with _auth_lock(challenge.user_id):
            challenge = self.db.scalar(
                select(LoginChallenge)
                .where(LoginChallenge.id == challenge_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if challenge is None or challenge.consumed_at is not None:
                return
            now = self.now()
            if (
                as_utc(challenge.expires_at) <= as_utc(now)
                or as_utc(now) < as_utc(challenge.resend_available_at)
                or challenge.resend_count >= self.settings.login_otp_max_resends
            ):
                return
            user = self.db.scalar(select(User).where(User.id == challenge.user_id))
            if user is None or not user.is_verified:
                return
            code = self.otp.generate()
            challenge.code_hash = self.otp.digest(user.id, code, purpose="login")
            challenge.expires_at = now + timedelta(seconds=self.settings.otp_expiry_seconds)
            challenge.resend_available_at = now + timedelta(
                seconds=self.settings.otp_resend_cooldown_seconds
            )
            challenge.attempt_count = 0
            challenge.resend_count += 1
            email = user.email
            self.db.commit()
        if code is not None and email is not None:
            self._deliver_code(email, code, self.settings.otp_expiry_seconds)

    def verify_login_otp(self, challenge_id: UUID, code: str) -> SessionCredentials:
        initial = self.db.scalar(
            select(LoginChallenge).where(LoginChallenge.id == challenge_id)
        )
        if initial is None:
            raise ApiError(401, "invalid_login_otp", INVALID_OTP)
        credentials = None
        with _auth_lock(initial.user_id):
            challenge = self.db.scalar(
                select(LoginChallenge)
                .where(LoginChallenge.id == challenge_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            user = self.db.scalar(
                select(User).where(User.id == initial.user_id).with_for_update()
            )
            now = self.now()
            if (
                challenge is None
                or user is None
                or not user.is_verified
                or challenge.consumed_at is not None
            ):
                raise ApiError(401, "invalid_login_otp", INVALID_OTP)
            if as_utc(challenge.expires_at) <= as_utc(now):
                challenge.consumed_at = now
                self.db.commit()
                raise ApiError(401, "invalid_login_otp", INVALID_OTP)
            if challenge.attempt_count >= self.settings.otp_max_attempts:
                raise ApiError(429, "login_otp_attempts_exceeded", INVALID_OTP)
            if not self.otp.matches(
                user.id, code, challenge.code_hash, purpose="login"
            ):
                challenge.attempt_count += 1
                exhausted = challenge.attempt_count >= self.settings.otp_max_attempts
                if exhausted:
                    challenge.consumed_at = now
                self.db.commit()
                if exhausted:
                    raise ApiError(429, "login_otp_attempts_exceeded", INVALID_OTP)
                raise ApiError(401, "invalid_login_otp", INVALID_OTP)

            challenge.consumed_at = now
            current = self.db.scalar(
                select(AuthSession).where(AuthSession.user_id == user.id).with_for_update()
            )
            credentials = self._create_or_replace_session(user, current, commit=False)
            self.db.commit()
        assert credentials is not None
        return credentials

    def _create_or_replace_session(
        self, user: User, current: AuthSession | None, *, commit: bool
    ) -> SessionCredentials:
        now = self.now()
        session_id = uuid4()
        secret = secrets.token_urlsafe(48)
        refresh_cookie = f"{session_id}.{secret}"
        csrf_token = secrets.token_urlsafe(32)
        expires_at = now + timedelta(days=self.settings.refresh_token_expiry_days)
        if current is None:
            current = AuthSession(
                user_id=user.id,
                session_id=session_id,
                refresh_token_hash=_digest(refresh_cookie),
                csrf_token_hash=_digest(csrf_token),
                refresh_expires_at=expires_at,
                generation=1,
            )
            self.db.add(current)
        else:
            current.session_id = session_id
            current.refresh_token_hash = _digest(refresh_cookie)
            current.csrf_token_hash = _digest(csrf_token)
            current.refresh_expires_at = expires_at
            current.revoked_at = None
            current.generation += 1
        self.db.flush()
        credentials = SessionCredentials(
            access_token=self.tokens.create_access_token(user.id, session_id),
            refresh_cookie=refresh_cookie,
            csrf_token=csrf_token,
            expires_in=int(self.tokens.expiry.total_seconds()),
            refresh_expires_in=max(0, int((as_utc(expires_at) - as_utc(now)).total_seconds())),
            user=user,
        )
        if commit:
            self.db.commit()
        return credentials

    def refresh_session(
        self,
        refresh_cookie: str | None,
        csrf_cookie: str | None,
        csrf_header: str | None,
    ) -> SessionCredentials:
        if (
            not csrf_cookie
            or not csrf_header
            or not hmac.compare_digest(csrf_cookie, csrf_header)
        ):
            raise ApiError(403, "csrf_validation_failed", "The refresh request could not be verified.")
        if not refresh_cookie or "." not in refresh_cookie:
            raise ApiError(401, "invalid_refresh_session", "The refresh session is invalid or expired.")
        raw_session_id, _secret = refresh_cookie.split(".", 1)
        try:
            session_id = UUID(raw_session_id)
        except ValueError as exc:
            raise ApiError(401, "invalid_refresh_session", "The refresh session is invalid or expired.") from exc

        with _session_lock(session_id):
            current = self.db.scalar(
                select(AuthSession).where(AuthSession.session_id == session_id)
            )
            if current is None:
                raise ApiError(401, "invalid_refresh_session", "The refresh session is invalid or expired.")
            if not hmac.compare_digest(current.csrf_token_hash, _digest(csrf_cookie)):
                raise ApiError(403, "csrf_validation_failed", "The refresh request could not be verified.")
            if current.revoked_at is not None:
                raise ApiError(401, "invalid_refresh_session", "The refresh session is invalid or expired.")
            return self._rotate_refresh_cookie(session_id, refresh_cookie, csrf_cookie)

    def _rotate_refresh_cookie(
        self, session_id: UUID, refresh_cookie: str, csrf_cookie: str
    ) -> SessionCredentials:
        current = self.db.scalar(
            select(AuthSession)
            .where(AuthSession.session_id == session_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            current is None
            or current.revoked_at is not None
            or not hmac.compare_digest(current.csrf_token_hash, _digest(csrf_cookie))
        ):
            raise ApiError(401, "invalid_refresh_session", "The refresh session is invalid or expired.")
        now = self.now()

        new_secret = secrets.token_urlsafe(48)
        new_cookie = f"{session_id}.{new_secret}"
        old_hash = _digest(refresh_cookie)
        result = self.db.execute(
            update(AuthSession)
            .where(
                AuthSession.user_id == current.user_id,
                AuthSession.session_id == session_id,
                AuthSession.refresh_token_hash == old_hash,
                AuthSession.revoked_at.is_(None),
                AuthSession.refresh_expires_at > now,
            )
            .values(
                refresh_token_hash=_digest(new_cookie),
                generation=AuthSession.generation + 1,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            self.db.rollback()
            latest = self.db.scalar(
                select(AuthSession).where(AuthSession.user_id == current.user_id)
            )
            if latest is not None and latest.session_id == session_id and latest.revoked_at is None:
                if not hmac.compare_digest(latest.refresh_token_hash, old_hash):
                    self.db.execute(
                        update(AuthSession)
                        .where(
                            AuthSession.user_id == latest.user_id,
                            AuthSession.session_id == session_id,
                            AuthSession.revoked_at.is_(None),
                            AuthSession.refresh_token_hash != old_hash,
                        )
                        .values(revoked_at=now)
                    )
                    self.db.commit()
                    raise ApiError(401, "refresh_token_reuse", "The refresh session is no longer valid.")
                if as_utc(latest.refresh_expires_at) <= as_utc(now):
                    self.db.execute(
                        update(AuthSession)
                        .where(AuthSession.user_id == latest.user_id, AuthSession.session_id == session_id)
                        .values(revoked_at=now)
                    )
                    self.db.commit()
            raise ApiError(401, "invalid_refresh_session", "The refresh session is invalid or expired.")

        user = self.db.scalar(select(User).where(User.id == current.user_id))
        if user is None or not user.is_verified:
            self.db.execute(
                update(AuthSession)
                .where(AuthSession.user_id == current.user_id, AuthSession.session_id == session_id)
                .values(revoked_at=now)
            )
            self.db.commit()
            raise ApiError(401, "invalid_refresh_session", "The refresh session is invalid or expired.")
        self.db.commit()
        return SessionCredentials(
            access_token=self.tokens.create_access_token(user.id, session_id),
            refresh_cookie=new_cookie,
            csrf_token=csrf_cookie,
            expires_in=int(self.tokens.expiry.total_seconds()),
            refresh_expires_in=max(
                0,
                int((as_utc(current.refresh_expires_at) - as_utc(now)).total_seconds()),
            ),
            user=user,
        )

    def revoke_session(self, user_id: UUID, session_id: UUID) -> None:
        now = self.now()
        self.db.execute(
            update(AuthSession)
            .where(
                AuthSession.user_id == user_id,
                AuthSession.session_id == session_id,
                AuthSession.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
        self.db.commit()
