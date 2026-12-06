"""Business rules for owner-scoped analysis drafts and configuration review."""

from datetime import datetime, timedelta, timezone
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import ApiError
from app.db.models.analysis_draft import AnalysisDraft
from app.query_understanding.engine import INTERPRETATION_VERSION
from app.repositories.analysis_drafts import AnalysisDraftRepository
from app.repositories.analysis_jobs import AnalysisJobRepository
from app.schemas.analyses import (
    AnalysisDraftStartResponse,
    AnalysisDraftResponse,
    JobStatus,
    AnalysisDraftUpdateRequest,
    ConfirmedAnalysisConfiguration,
    ConfirmedInterpretationSnapshot,
)
from app.schemas.user_settings import SUPPORTED_OPTIONAL_ANALYSIS_PREFERENCES
from app.services.user_settings import UserSettingsService


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    """SQLite returns timezone-naive values for timezone-aware columns."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class AnalysisDraftService:
    def __init__(self, db: Session, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self.repository = AnalysisDraftRepository(db)
        self.user_settings = UserSettingsService(db, settings)

    def create(
        self, user_id: UUID, configuration: ConfirmedAnalysisConfiguration
    ) -> AnalysisDraftResponse:
        if configuration.interpretation.interpretation_version != INTERPRETATION_VERSION:
            raise ApiError(
                422,
                "interpretation_version_unsupported",
                "The interpretation version is not supported. Re-run query understanding and confirm the current interpretation.",
            )
        use_preference_sampling = "youtube_sampling" not in configuration.model_fields_set
        use_preference_analyses = "analyses" not in configuration.model_fields_set
        supplied_analysis_fields = set(configuration.analyses.model_fields_set)
        try:
            _settings_row, preferences = self.user_settings.get(user_id)
        except ApiError:
            raise
        except Exception as exc:
            raise self._storage_error() from exc
        if use_preference_sampling:
            payload = configuration.model_dump(mode="json")
            payload["youtube_sampling"] = preferences.youtube_sampling.model_dump(
                mode="json"
            )
            configuration = ConfirmedAnalysisConfiguration.model_validate(payload)
        selected = preferences.analysis
        optional = [
            SUPPORTED_OPTIONAL_ANALYSIS_PREFERENCES[name]
            for name, enabled in selected.optional_techniques.model_dump().items()
            if enabled and name in SUPPORTED_OPTIONAL_ANALYSIS_PREFERENCES
        ]
        if use_preference_analyses or not {
            "sentiment_enabled", "engagement_enabled", "optional_analyses"
        }.issubset(supplied_analysis_fields):
            payload = configuration.model_dump(mode="json")
            current = payload["analyses"]
            if use_preference_analyses or "sentiment_enabled" not in supplied_analysis_fields:
                current["sentiment_enabled"] = selected.sentiment_enabled
            if use_preference_analyses or "engagement_enabled" not in supplied_analysis_fields:
                current["engagement_enabled"] = selected.engagement_enabled
            if use_preference_analyses or "optional_analyses" not in supplied_analysis_fields:
                current["optional_analyses"] = optional
            payload["analyses"] = current
            configuration = ConfirmedAnalysisConfiguration.model_validate(payload)
        self._validate_sampling(configuration)

        created_at = utc_now()
        try:
            draft = self.repository.create(
                user_id=user_id,
                original_query=configuration.interpretation.original_query,
                confirmed_interpretation_snapshot=configuration.interpretation.model_dump(
                    mode="json"
                ),
                configuration_snapshot=configuration.model_dump(mode="json"),
                interpretation_version=configuration.interpretation.interpretation_version,
                created_at=created_at,
                expires_at=created_at + timedelta(minutes=15),
            )
        except Exception as exc:
            raise self._storage_error() from exc
        return self._response(draft)

    def get(self, user_id: UUID, draft_id: UUID) -> AnalysisDraftResponse:
        draft = self._get_owned(user_id, draft_id)
        self._require_live(draft)
        return self._response(draft)

    def update(
        self, user_id: UUID, draft_id: UUID, request: AnalysisDraftUpdateRequest
    ) -> AnalysisDraftResponse:
        draft = self._get_owned(user_id, draft_id)
        now = utc_now()
        self._require_live(draft, now)
        if draft.draft_revision != request.expected_revision:
            raise self._revision_conflict()

        try:
            _settings_row, _preferences = self.user_settings.get(user_id)
        except ApiError:
            raise
        except Exception as exc:
            raise self._storage_error() from exc
        configuration = request.configuration
        self._validate_sampling(configuration)
        try:
            stored_interpretation = ConfirmedInterpretationSnapshot.model_validate(
                draft.confirmed_interpretation_snapshot
            )
        except ValidationError as exc:
            raise ApiError(
                500, "analysis_draft_invalid", "The saved draft could not be validated."
            ) from exc
        if (
            configuration.interpretation != stored_interpretation
            or configuration.interpretation.original_query != draft.original_query
            or configuration.interpretation.interpretation_version
            != draft.interpretation_version
        ):
            raise ApiError(
                422,
                "interpretation_immutable",
                "Draft updates may change configuration but not the confirmed interpretation.",
            )

        update_now = utc_now()
        self._require_live(draft, update_now)
        try:
            updated = self.repository.update_for_revision(
                draft_id=draft_id,
                user_id=user_id,
                expected_revision=request.expected_revision,
                now=update_now,
                configuration_snapshot=configuration.model_dump(mode="json"),
            )
        except Exception as exc:
            raise self._storage_error() from exc
        if not updated:
            current = self._get_owned(user_id, draft_id)
            self._require_live(current)
            raise self._revision_conflict()

        current = self._get_owned(user_id, draft_id)
        return self._response(current)

    def start(
        self, user_id: UUID, draft_id: UUID, expected_revision: int
    ) -> AnalysisDraftStartResponse:
        draft = self._get_owned(user_id, draft_id)
        now = utc_now()
        self._require_live(draft, now)
        if draft.draft_revision != expected_revision:
            raise self._revision_conflict()
        try:
            configuration = ConfirmedAnalysisConfiguration.model_validate(
                draft.configuration_snapshot
            )
            interpretation = ConfirmedInterpretationSnapshot.model_validate(
                draft.confirmed_interpretation_snapshot
            )
            if (
                configuration.interpretation != interpretation
                or configuration.interpretation.original_query != draft.original_query
                or configuration.interpretation.interpretation_version
                != draft.interpretation_version
            ):
                raise ApiError(
                    500,
                    "analysis_draft_invalid",
                    "The saved draft could not be validated.",
                )
            if configuration.interpretation.interpretation_version != INTERPRETATION_VERSION:
                raise ApiError(
                    422,
                    "interpretation_version_unsupported",
                    "Re-run query understanding and confirm the current interpretation before starting this draft.",
                )
            configuration.validate_application_limits(self.settings)
            configuration.validate_complete_execution_snapshot()
        except ApiError:
            raise
        except (ValidationError, ValueError) as exc:
            raise ApiError(
                500, "analysis_draft_invalid", "The saved draft could not be validated."
            ) from exc

        try:
            # Use a fresh timestamp after validation so a draft expiring during
            # validation cannot pass the conditional consume check.
            consume_now = utc_now()
            consumed = self.repository.consume_for_start(
                draft_id=draft_id,
                user_id=user_id,
                expected_revision=expected_revision,
                now=consume_now,
            )
            if not consumed:
                self.db.rollback()
                current = self._get_owned(user_id, draft_id)
                self._require_live(current)
                raise self._revision_conflict()

            job = AnalysisJobRepository(self.db).create_pending_from_draft(
                user_id=user_id,
                query=configuration.interpretation.original_query,
                configuration_snapshot=configuration.model_dump(mode="json"),
            )
            job_id = job.id
            self.db.commit()
        except ApiError:
            raise
        except Exception as exc:
            self.db.rollback()
            raise ApiError(
                500,
                "analysis_start_failed",
                "Analysis could not be started. The draft remains available for retry.",
            ) from exc
        return AnalysisDraftStartResponse(
            job_id=job_id, status=JobStatus.PENDING
        )

    def _get_owned(self, user_id: UUID, draft_id: UUID) -> AnalysisDraft:
        try:
            draft = self.repository.get_for_user(draft_id, user_id)
        except Exception as exc:
            raise self._storage_error() from exc
        if draft is None:
            raise self._not_found()
        return draft

    @staticmethod
    def _storage_error() -> ApiError:
        return ApiError(
            500,
            "analysis_draft_storage_error",
            "The analysis draft could not be processed.",
        )

    @staticmethod
    def _not_found() -> ApiError:
        return ApiError(404, "analysis_draft_not_found", "Analysis draft was not found.")

    @staticmethod
    def _revision_conflict() -> ApiError:
        return ApiError(
            409,
            "analysis_draft_revision_conflict",
            "The draft has changed or was already started. Retrieve its current state before retrying.",
        )

    @staticmethod
    def _require_live(draft: AnalysisDraft, now: datetime | None = None) -> None:
        if draft.consumed_at is not None:
            raise ApiError(409, "analysis_draft_consumed", "This analysis draft has already been consumed.")
        if as_utc(draft.expires_at) <= (now or utc_now()):
            raise ApiError(410, "analysis_draft_expired", "This analysis draft has expired.")

    def _validate_sampling(
        self, configuration: ConfirmedAnalysisConfiguration
    ) -> None:
        try:
            configuration.validate_application_limits(self.settings)
        except ValueError as exc:
            raise ApiError(
                422,
                "sampling_limit_exceeded",
                "Requested sampling configuration exceeds application safety limits.",
            ) from exc

    def _response(self, draft: AnalysisDraft) -> AnalysisDraftResponse:
        try:
            configuration = ConfirmedAnalysisConfiguration.model_validate(
                draft.configuration_snapshot
            )
        except ValidationError as exc:
            raise ApiError(
                500, "analysis_draft_invalid", "The saved draft could not be validated."
            ) from exc
        return AnalysisDraftResponse(
            id=draft.id,
            revision=draft.draft_revision,
            created_at=as_utc(draft.created_at),
            expires_at=as_utc(draft.expires_at),
            configuration=configuration,
        )
