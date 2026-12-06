"""Unit tests for Alembic safeguards; no database or migration is executed."""

from collections.abc import Mapping
from typing import Any

import pytest

from app.migrations.safety import (
    MigrationSafetyError,
    require_migration_target,
    verify_connected_database,
    verify_url_database_name,
)
from app.migrations.ownership import (
    OWNERSHIP_KEY,
    OWNERSHIP_SCHEMA_ENV,
    OWNERSHIP_TABLE,
    OWNERSHIP_TOKEN_ENV,
    OwnershipConfiguration,
    create_ownership_record,
    load_ownership_configuration,
    reject_conflicting_application_tables,
    require_database_schema_ownership,
)


def env(**values: str) -> Mapping[str, str]:
    return {
        "REALITYLENS_ALLOW_SCHEMA_MIGRATIONS": "true",
        "REALITYLENS_MIGRATION_DATABASE_NAME": "realitylens_main_db",
        **values,
    }


def test_migrations_require_explicit_enable_setting() -> None:
    with pytest.raises(MigrationSafetyError, match="migrations are disabled"):
        require_migration_target(
            {"REALITYLENS_MIGRATION_DATABASE_NAME": "realitylens_main_db"}
        )


def test_legacy_database_name_is_rejected() -> None:
    with pytest.raises(MigrationSafetyError, match="legacy database"):
        require_migration_target(env(REALITYLENS_MIGRATION_DATABASE_NAME="realitylens"))


def test_unsupported_database_target_is_rejected() -> None:
    with pytest.raises(MigrationSafetyError, match="only approved dedicated"):
        require_migration_target(
            env(REALITYLENS_MIGRATION_DATABASE_NAME="realitylens_stage3_test")
        )


def test_mismatched_url_database_name_is_rejected() -> None:
    with pytest.raises(MigrationSafetyError, match="does not match"):
        verify_url_database_name(
            "postgresql+psycopg://unused:unused@localhost/realitylens_other_dev",
            "realitylens_main_db",
        )


def test_correct_dedicated_database_is_accepted_when_enabled() -> None:
    target = require_migration_target(env())
    assert target.database_name == "realitylens_main_db"
    verify_url_database_name(
        "postgresql+psycopg://unused:unused@localhost/realitylens_main_db",
        target.database_name,
    )
    verify_connected_database(MockConnection(target.database_name), target.database_name)


class MockResult:
    def __init__(self, value: Any) -> None:
        self.value = value

    def scalar_one_or_none(self) -> Any:
        return self.value


class MockConnection:
    def __init__(self, value: Any = None, error: Exception | None = None) -> None:
        self.value = value
        self.error = error

    def exec_driver_sql(self, statement: str) -> MockResult:
        assert statement == "SELECT current_database()"
        if self.error is not None:
            raise self.error
        return MockResult(self.value)


def test_connected_legacy_database_is_rejected() -> None:
    with pytest.raises(MigrationSafetyError, match="legacy database"):
        verify_connected_database(MockConnection("realitylens"), "realitylens_main_db")


def test_connected_database_mismatch_is_rejected() -> None:
    with pytest.raises(MigrationSafetyError, match="does not match"):
        verify_connected_database(
            MockConnection("realitylens_other_dev"), "realitylens_main_db"
        )


def test_database_identity_query_failure_is_rejected() -> None:
    with pytest.raises(MigrationSafetyError, match="Could not verify connected"):
        verify_connected_database(
            MockConnection(error=RuntimeError("identity unavailable")),
            "realitylens_main_db",
        )


def test_missing_connected_database_identity_is_rejected() -> None:
    with pytest.raises(MigrationSafetyError, match="empty or unavailable"):
        verify_connected_database(MockConnection(None), "realitylens_main_db")


@pytest.mark.parametrize("table", ["users", "analysis_jobs", OWNERSHIP_TABLE])
def test_initial_schema_refuses_conflicting_preexisting_tables(table: str) -> None:
    with pytest.raises(MigrationSafetyError, match="already exist"):
        reject_conflicting_application_tables({table})


class ValueResult:
    def __init__(self, value) -> None:
        self.value = value

    def one_or_none(self):
        return self.value


class OwnershipConnection:
    def __init__(self, database="realitylens_main_db", schema="public", marker=None):
        self.database = database
        self.schema = schema
        self.marker = marker
        self.inserted = None

    def exec_driver_sql(self, statement):
        assert statement == "SELECT current_database(), current_schema()"
        return ValueResult((self.database, self.schema))

    def execute(self, statement, parameters):
        if str(statement).startswith("INSERT INTO"):
            self.inserted = parameters
            return ValueResult(None)
        assert OWNERSHIP_TABLE in str(statement)
        assert parameters == {"marker_key": OWNERSHIP_KEY}
        return ValueResult(self.marker)


def ownership_env(token: str) -> dict[str, str]:
    return {
        "REALITYLENS_ALLOW_SCHEMA_MIGRATIONS": "true",
        "REALITYLENS_MIGRATION_DATABASE_NAME": "realitylens_main_db",
        OWNERSHIP_SCHEMA_ENV: "public",
        OWNERSHIP_TOKEN_ENV: token,
    }


def test_ownership_token_is_required(monkeypatch) -> None:
    monkeypatch.delenv(OWNERSHIP_TOKEN_ENV, raising=False)
    monkeypatch.setenv("REALITYLENS_ALLOW_SCHEMA_MIGRATIONS", "true")
    monkeypatch.setenv("REALITYLENS_MIGRATION_DATABASE_NAME", "realitylens_main_db")
    monkeypatch.setenv(OWNERSHIP_SCHEMA_ENV, "public")
    with pytest.raises(MigrationSafetyError, match="configured explicitly"):
        load_ownership_configuration()


@pytest.mark.parametrize("token", ["weak", "x" * 64, "REPLACE_WITH_A_MIGRATION_TOKEN"])
def test_ownership_token_rejects_weak_or_invalid_values(token: str) -> None:
    with pytest.raises(MigrationSafetyError, match="token|weak or invalid"):
        load_ownership_configuration(ownership_env(token))


def test_correct_token_and_database_schema_identity_are_accepted(monkeypatch) -> None:
    import secrets
    import sqlalchemy as sa

    token = secrets.token_urlsafe(32)
    monkeypatch.setattr(sa, "inspect", lambda _connection: type(
        "Inspector", (), {"get_table_names": lambda self: [OWNERSHIP_TABLE]}
    )())
    config = load_ownership_configuration(ownership_env(token))
    marker = (
        "d2912d2a-cf55-4a8d-8abc-8a18815dbf39",
        config.database_name,
        config.schema_name,
        config.token_digest,
    )
    connection = OwnershipConnection(marker=marker)
    assert require_database_schema_ownership(connection, config) == marker[0]  # type: ignore[arg-type]


def test_ownership_rejects_a_different_configured_token(monkeypatch) -> None:
    import secrets
    import sqlalchemy as sa

    original_token = secrets.token_urlsafe(32)
    supplied_token = secrets.token_urlsafe(32)
    config = load_ownership_configuration(ownership_env(supplied_token))
    marker = (
        "d2912d2a-cf55-4a8d-8abc-8a18815dbf39",
        config.database_name,
        config.schema_name,
        load_ownership_configuration(ownership_env(original_token)).token_digest,
    )
    monkeypatch.setattr(sa, "inspect", lambda _connection: type(
        "Inspector", (), {"get_table_names": lambda self: [OWNERSHIP_TABLE]}
    )())
    with pytest.raises(MigrationSafetyError, match="token does not match"):
        require_database_schema_ownership(
            OwnershipConnection(marker=marker), config  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    ("database", "schema"),
    [("realitylens", "public"), ("realitylens_main_db", "other_schema")],
)
def test_ownership_rejects_database_or_schema_mismatch(monkeypatch, database, schema) -> None:
    import secrets
    import sqlalchemy as sa

    token = secrets.token_urlsafe(32)
    config = load_ownership_configuration(ownership_env(token))
    monkeypatch.setattr(sa, "inspect", lambda _connection: type(
        "Inspector", (), {"get_table_names": lambda self: [OWNERSHIP_TABLE]}
    )())
    with pytest.raises(MigrationSafetyError, match="database or schema"):
        require_database_schema_ownership(
            OwnershipConnection(database=database, schema=schema), config  # type: ignore[arg-type]
        )


def test_initial_schema_stores_digest_and_unique_ownership_id() -> None:
    import secrets

    token = secrets.token_urlsafe(32)
    config = load_ownership_configuration(ownership_env(token))
    connection = OwnershipConnection()
    ownership_id = create_ownership_record(connection, config)  # type: ignore[arg-type]
    assert connection.inserted["ownership_id"] == ownership_id
    assert connection.inserted["marker_key"] == OWNERSHIP_KEY
    assert connection.inserted["token_digest"] == config.token_digest
    assert token not in connection.inserted.values()


def test_downgrade_checks_ownership_before_any_drop(monkeypatch) -> None:
    import importlib.util
    from pathlib import Path

    migration_path = Path(__file__).parents[1] / "app" / "migrations" / "versions" / "20261201_0001_initial_schema.py"
    spec = importlib.util.spec_from_file_location("initial_schema_migration_test", migration_path)
    migration = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(migration)

    operations = []
    monkeypatch.setattr(migration.op, "get_bind", lambda: object())
    monkeypatch.setattr(
        migration,
        "_require_ownership",
        lambda _bind: (_ for _ in ()).throw(MigrationSafetyError("ownership refused")),
    )
    monkeypatch.setattr(migration.op, "drop_table", lambda *args, **kwargs: operations.append(args))
    monkeypatch.setattr(migration.op, "drop_index", lambda *args, **kwargs: operations.append(args))
    with pytest.raises(MigrationSafetyError, match="ownership refused"):
        migration.downgrade()
    assert operations == []
