"""Safety checks for the session-storage migration; no application DB is touched."""

from importlib import import_module

import pytest

from app.migrations.safety import MigrationSafetyError


migration = import_module("app.migrations.versions.20261204_0007_auth_sessions")


class Inspector:
    def __init__(self, names):
        self.names = names

    def get_table_names(self):
        return self.names


class Result:
    def __init__(self, count):
        self.count = count

    def scalar_one(self):
        return self.count


class Bind:
    def __init__(self, count=0):
        self.count = count
        self.statements = []

    def execute(self, statement):
        self.statements.append(str(statement))
        return Result(self.count)


def test_revision_links_to_quota_migration_and_adds_two_new_tables():
    assert migration.revision == "20261204_0007"
    assert migration.down_revision == "20261202_0006"


def test_upgrade_checks_ownership_and_refuses_conflicting_tables(monkeypatch):
    bind = Bind()
    events = []
    monkeypatch.setattr(migration.op, "get_bind", lambda: bind)
    monkeypatch.setattr(migration, "require_database_schema_ownership", lambda _bind: events.append("ownership"))
    monkeypatch.setattr(migration.sa, "inspect", lambda _bind: Inspector(["users", "auth_sessions"]))
    monkeypatch.setattr(migration.op, "create_table", lambda *args, **kwargs: pytest.fail("must not overwrite an existing table"))
    with pytest.raises(MigrationSafetyError, match="already exists"):
        migration.upgrade()
    assert events == ["ownership"]


def test_downgrade_refuses_to_drop_authentication_rows(monkeypatch):
    bind = Bind(count=1)
    monkeypatch.setattr(migration.op, "get_bind", lambda: bind)
    monkeypatch.setattr(migration, "require_database_schema_ownership", lambda _bind: None)
    monkeypatch.setattr(migration.op, "drop_table", lambda *args, **kwargs: pytest.fail("must preserve session data"))
    with pytest.raises(MigrationSafetyError, match="session data exists"):
        migration.downgrade()
    assert len(bind.statements) == 1
