"""Isolated model, configuration, worker-state, and migration tests."""

from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.db.models.analysis_draft import AnalysisDraft
from app.db.models.analysis_job import AnalysisJob
from app.db.models.analysis_result import AnalysisResult
from app.db.models.user import User
from app.repositories.analysis_jobs import AnalysisJobRepository
from app.schemas.analyses import (
    ConfirmedAnalysisConfiguration,
    JobStatus,
)
from app.worker.service import AnalysisWorker


def interpretation_payload() -> dict:
    return {
        "original_query": "Compare Samsung smartphones with Google Pixel camera quality",
        "intent": "comparison",
        "subjects": [
            {
                "name": "Samsung",
                "subject_type": "company_or_brand",
                "context": "smartphones",
                "aspects": [],
            },
            {
                "name": "Google Pixel",
                "subject_type": "product",
                "context": "camera quality",
                "aspects": ["camera quality"],
            },
        ],
        "comparison_relationships": [
            {
                "first_subject": "Samsung",
                "second_subject": "Google Pixel",
                "relationship": "compared_with",
            }
        ],
        "context": None,
        "aspects": [],
        "time_period": None,
        "interpretation_version": "6.1",
    }


def configuration_payload(**overrides) -> dict:
    payload = {"interpretation": interpretation_payload()}
    payload.update(overrides)
    return payload


def test_analysis_draft_model_persists_owner_snapshots_revision_and_expiry(
    auth_context: dict,
) -> None:
    configuration = ConfirmedAnalysisConfiguration.model_validate(configuration_payload())
    interpretation = configuration.interpretation.model_dump(mode="json")
    config_snapshot = configuration.model_dump(mode="json")
    with auth_context["sessions"]() as session:
        user = User(
            name="Draft Owner",
            email="draft-owner@example.com",
            password_hash="test-only",
            is_verified=True,
        )
        session.add(user)
        session.flush()
        draft = AnalysisDraft(
            user_id=user.id,
            original_query=configuration.interpretation.original_query,
            confirmed_interpretation_snapshot=interpretation,
            configuration_snapshot=config_snapshot,
            interpretation_version=configuration.interpretation.interpretation_version,
        )
        session.add(draft)
        session.flush()
        draft_id = draft.id
        assert draft.user is user
        assert draft in user.analysis_drafts
        assert draft.draft_revision == 1
        assert draft.consumed_at is None
        assert 899.9 <= (draft.expires_at - draft.created_at).total_seconds() <= 900.1
        draft.consumed_at = draft.created_at + timedelta(seconds=1)
        session.commit()

    with auth_context["sessions"]() as session:
        stored = session.get(AnalysisDraft, draft_id)
        assert stored is not None
        assert stored.confirmed_interpretation_snapshot == interpretation
        assert stored.configuration_snapshot == config_snapshot
        assert stored.draft_revision == 1
        assert stored.consumed_at is not None


def test_confirmed_configuration_fixes_required_sources_and_allows_wikipedia_context() -> None:
    config = ConfirmedAnalysisConfiguration.model_validate(
        configuration_payload(
            sources={"wikipedia_background_context": True},
        )
    )
    assert config.sources.youtube_required is True
    assert config.sources.news_rss_required is True
    assert config.sources.wikipedia_background_context is True

    with pytest.raises(ValidationError):
        ConfirmedAnalysisConfiguration.model_validate(
            configuration_payload(sources={"youtube_required": False})
        )
    with pytest.raises(ValidationError):
        ConfirmedAnalysisConfiguration.model_validate(
            configuration_payload(
                sources={"selected_sources": ["youtube", "news_rss"]}
            )
        )


def test_confirmed_configuration_requires_compulsory_analyses_and_limits_options() -> None:
    disabled = ConfirmedAnalysisConfiguration.model_validate(
        configuration_payload(analyses={"sentiment_enabled": False, "engagement_enabled": False})
    )
    assert disabled.analyses.sentiment_enabled is False
    assert disabled.analyses.engagement_enabled is False

    config = ConfirmedAnalysisConfiguration.model_validate(
        configuration_payload(
            analyses={
                "optional_analyses": [
                    "topic_analysis",
                    "aspect_based_sentiment",
                    "trend_analysis",
                ]
            }
        )
    )
    assert [item.value for item in config.analyses.optional_analyses] == [
        "topic_analysis",
        "aspect_based_sentiment",
        "trend_analysis",
    ]
    for unsupported in ("keyword_extraction", "emotion_analysis", "text_similarity"):
        with pytest.raises(ValidationError):
            ConfirmedAnalysisConfiguration.model_validate(
                configuration_payload(
                    analyses={"optional_analyses": [unsupported]}
                )
            )
    with pytest.raises(ValidationError):
        ConfirmedAnalysisConfiguration.model_validate(
            configuration_payload(analyses={"unsupported_analysis": True})
        )


def test_confirmed_configuration_preserves_subject_context_and_checks_sampling_limits(
    auth_context: dict,
) -> None:
    config = ConfirmedAnalysisConfiguration.model_validate(configuration_payload())
    assert config.interpretation.subjects[0].context == "smartphones"
    assert config.interpretation.subjects[1].context == "camera quality"
    assert config.interpretation.subjects[1].aspects == ["camera quality"]

    over_limit = ConfirmedAnalysisConfiguration.model_validate(
        configuration_payload(
            youtube_sampling={
                "max_relevant_videos": 21,
                "comments_per_video": 100,
                "max_target_comments": 500,
            }
        )
    )
    with pytest.raises(ValueError, match="five subjects and five videos per subject"):
        over_limit.validate_application_limits(auth_context["settings"])

    with pytest.raises(ValidationError, match="cannot exceed"):
        ConfirmedAnalysisConfiguration.model_validate(
            configuration_payload(
                youtube_sampling={
                    "max_relevant_videos": 2,
                    "comments_per_video": 10,
                    "max_target_comments": 50,
                }
            )
        )


def test_awaiting_execution_is_a_valid_job_status_and_database_value(
    auth_context: dict,
) -> None:
    assert JobStatus("awaiting_execution") is JobStatus.AWAITING_EXECUTION
    with auth_context["sessions"]() as session:
        user = User(
            name="Status User",
            email="status-user@example.com",
            password_hash="test-only",
            is_verified=True,
        )
        session.add(user)
        session.flush()
        jobs = [
            AnalysisJob(
                user_id=user.id,
                query=f"status {status.value}",
                status=status.value,
                source_config={},
                technique_config={},
            )
            for status in JobStatus
        ]
        session.add_all(jobs)
        session.commit()
        assert {job.status for job in jobs} == {status.value for status in JobStatus}


def test_worker_claims_legacy_awaiting_execution_jobs(auth_context: dict) -> None:
    now = datetime.now(timezone.utc)
    with auth_context["sessions"]() as session:
        user = User(
            name="Deferred User",
            email="deferred-user@example.com",
            password_hash="test-only",
            is_verified=True,
        )
        session.add(user)
        session.flush()
        job = AnalysisJob(
            user_id=user.id,
            query="deferred query",
            status=JobStatus.AWAITING_EXECUTION.value,
            source_config={},
            technique_config={},
            started_at=now - timedelta(hours=1),
            heartbeat_at=now - timedelta(hours=1),
        )
        session.add(job)
        session.commit()
        job_id = job.id

    class LegacyProcessor:
        called = False

        def process(self, _job):
            self.called = True
            return {"simulated": True}

    processor = LegacyProcessor()
    worker = AnalysisWorker(
        auth_context["sessions"], auth_context["settings"], processor
    )
    assert worker.process_one() is True
    assert processor.called is True
    with auth_context["sessions"]() as session:
        job = session.get(AnalysisJob, job_id)
        assert job.status == JobStatus.COMPLETED.value
        assert session.scalar(select(AnalysisResult).where(AnalysisResult.job_id == job_id)) is not None
        assert AnalysisJobRepository(session).claim_next() is None
        assert AnalysisJobRepository(session).recover_stale(
            auth_context["settings"].analysis_job_max_attempts,
            1,
            now=now,
        ) == 0


def load_migration():
    migration_path = (
        Path(__file__).parents[1]
        / "app"
        / "migrations"
        / "versions"
        / "20261201_0004_analysis_confirmation.py"
    )
    spec = importlib.util.spec_from_file_location(
        "analysis_confirmation_migration_test", migration_path
    )
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def test_migration_0004_has_correct_parent_and_creates_draft_and_status_schema(
    monkeypatch,
) -> None:
    import sqlalchemy as sa

    migration = load_migration()
    assert migration.revision == "20261201_0004"
    assert migration.down_revision == "20261201_0003"
    operations = []
    bind = object()
    monkeypatch.setattr(migration.op, "get_bind", lambda: bind)
    monkeypatch.setattr(
        migration,
        "require_database_schema_ownership",
        lambda actual: operations.append(("ownership", actual)),
    )
    monkeypatch.setattr(
        sa,
        "inspect",
        lambda _bind: type(
            "Inspector", (), {"get_table_names": lambda self: ["analysis_jobs", "users"]}
        )(),
    )
    for operation in (
        "create_table",
        "create_index",
        "drop_constraint",
        "create_check_constraint",
    ):
        monkeypatch.setattr(
            migration.op,
            operation,
            lambda *args, _operation=operation, **kwargs: operations.append(
                (_operation, args, kwargs)
            ),
        )

    migration.upgrade()
    assert operations[0] == ("ownership", bind)
    create_table = next(item for item in operations if item[0] == "create_table")
    assert create_table[1][0] == "analysis_drafts"
    status_constraint = next(
        item for item in operations if item[0] == "create_check_constraint"
    )
    assert "awaiting_execution" in status_constraint[1][2]


@pytest.mark.parametrize(("draft_count", "deferred_count"), [(1, 0), (0, 1)])
def test_migration_downgrade_guard_refuses_existing_drafts_or_deferred_jobs(
    draft_count: int, deferred_count: int
) -> None:
    from app.migrations.safety import MigrationSafetyError

    class Result:
        def __init__(self, count):
            self.count = count

        def scalar_one(self):
            return self.count

    class Connection:
        def __init__(self):
            self.calls = 0

        def execute(self, _statement):
            self.calls += 1
            return Result(draft_count if self.calls == 1 else deferred_count)

    migration = load_migration()
    with pytest.raises(MigrationSafetyError, match="downgrade refused"):
        migration._refuse_downgrade_with_data(Connection())


def test_migration_downgrade_checks_ownership_and_data_before_schema_changes(
    monkeypatch,
) -> None:
    from app.migrations.safety import MigrationSafetyError

    migration = load_migration()
    operations = []

    class Connection:
        def execute(self, _statement):
            class Result:
                def scalar_one(self):
                    return 1

            return Result()

    bind = Connection()
    monkeypatch.setattr(migration.op, "get_bind", lambda: bind)
    monkeypatch.setattr(
        migration,
        "require_database_schema_ownership",
        lambda _bind: operations.append("ownership"),
    )
    for operation in (
        "drop_constraint",
        "create_check_constraint",
        "drop_index",
        "drop_table",
    ):
        monkeypatch.setattr(
            migration.op,
            operation,
            lambda *args, _operation=operation, **kwargs: operations.append(
                _operation
            ),
        )

    with pytest.raises(MigrationSafetyError, match="downgrade refused"):
        migration.downgrade()
    assert operations == ["ownership"]
