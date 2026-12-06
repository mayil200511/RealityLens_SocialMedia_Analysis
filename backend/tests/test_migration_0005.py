"""Mocked tests for revision 0005; never execute Alembic against a database."""

from importlib import import_module

import pytest

from app.migrations.safety import MigrationSafetyError


migration = import_module(
    "app.migrations.versions.20261201_0005_job_configuration_snapshot"
)


class ColumnsInspector:
    def __init__(self, names: list[str]) -> None:
        self.names = names

    def get_columns(self, table_name: str) -> list[dict[str, str]]:
        assert table_name == "analysis_jobs"
        return [{"name": name} for name in self.names]


class CountResult:
    def __init__(self, count: int) -> None:
        self.count = count

    def scalar_one(self) -> int:
        return self.count


class MockBind:
    def __init__(self, count: int = 0) -> None:
        self.count = count
        self.statements: list[str] = []

    def execute(self, statement):
        self.statements.append(str(statement))
        return CountResult(self.count)


def test_upgrade_checks_ownership_before_schema_modification(monkeypatch) -> None:
    events: list[str] = []
    bind = MockBind()
    monkeypatch.setattr(migration.op, "get_bind", lambda: bind)

    def reject_ownership(_bind):
        events.append("ownership")
        raise MigrationSafetyError("ownership rejected")

    monkeypatch.setattr(migration, "require_database_schema_ownership", reject_ownership)
    monkeypatch.setattr(
        migration.op,
        "add_column",
        lambda *args: events.append("schema_change"),
    )
    with pytest.raises(MigrationSafetyError, match="ownership rejected"):
        migration.upgrade()
    assert events == ["ownership"]


def test_upgrade_refuses_existing_configuration_snapshot(monkeypatch) -> None:
    bind = MockBind()
    calls: list[str] = []
    monkeypatch.setattr(migration.op, "get_bind", lambda: bind)
    monkeypatch.setattr(
        migration, "require_database_schema_ownership", lambda _bind: calls.append("ownership")
    )
    monkeypatch.setattr(
        migration.sa,
        "inspect",
        lambda _bind: ColumnsInspector(["id", "configuration_snapshot"]),
    )
    monkeypatch.setattr(
        migration.op,
        "add_column",
        lambda *args: pytest.fail("must not alter schema when the column exists"),
    )
    with pytest.raises(MigrationSafetyError, match="already exists"):
        migration.upgrade()
    assert calls == ["ownership"]


def test_downgrade_refuses_populated_snapshots(monkeypatch) -> None:
    bind = MockBind(count=1)
    events: list[str] = []
    monkeypatch.setattr(migration.op, "get_bind", lambda: bind)
    monkeypatch.setattr(
        migration,
        "require_database_schema_ownership",
        lambda _bind: events.append("ownership"),
    )
    monkeypatch.setattr(
        migration.op,
        "drop_column",
        lambda *args: events.append("drop"),
    )
    with pytest.raises(MigrationSafetyError, match="reviewed configuration snapshots"):
        migration.downgrade()
    assert events == ["ownership"]
    assert "configuration_snapshot IS NOT NULL" in bind.statements[0]


def test_downgrade_drops_only_after_ownership_and_empty_snapshot_check(monkeypatch) -> None:
    bind = MockBind(count=0)
    events: list[str] = []
    monkeypatch.setattr(migration.op, "get_bind", lambda: bind)

    def verify(_bind):
        events.append("ownership")

    monkeypatch.setattr(migration, "require_database_schema_ownership", verify)
    monkeypatch.setattr(
        migration.op,
        "drop_column",
        lambda table, column: events.append(f"drop:{table}.{column}"),
    )
    migration.downgrade()
    assert events == ["ownership", "drop:analysis_jobs.configuration_snapshot"]
    assert "configuration_snapshot IS NOT NULL" in bind.statements[0]

