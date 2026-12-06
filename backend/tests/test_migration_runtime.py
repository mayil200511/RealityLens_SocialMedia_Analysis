"""Offline tests for migration postconditions and transactional rollback."""

from contextlib import contextmanager
from argparse import Namespace
from pathlib import Path

import pytest
from alembic.config import CommandLine, Config
from alembic.util import CommandError

from app.migrations.runtime import (
    is_upgrade_command,
    run_guarded_migration,
    run_migrations_transactionally,
    verify_migration_result,
)
from app.migrations.safety import MigrationSafetyError


def test_migration_success_requires_expected_revision_and_core_tables() -> None:
    verify_migration_result(
        ["20261204_0007"],
        "20261204_0007",
        {"alembic_version", "users", "analysis_jobs", "analysis_results", "auth_sessions", "login_challenges"},
    )


def test_upgrade_detection_is_exact_and_inspection_commands_are_not_upgrades() -> None:
    def upgrade(_config):
        pass

    def current(_config):
        pass

    assert is_upgrade_command(Namespace(cmd=(upgrade, [], {})))
    assert not is_upgrade_command(Namespace(cmd=(current, [], {})))
    assert not is_upgrade_command(Namespace())


@pytest.mark.parametrize(
    ("heads", "tables", "message"),
    [
        ([], {"alembic_version", "users", "analysis_jobs", "analysis_results"}, "revision"),
        (["other"], {"alembic_version", "users", "analysis_jobs", "analysis_results"}, "revision"),
        (["20261204_0007"], {"alembic_version", "users", "analysis_jobs"}, "table"),
    ],
)
def test_migration_postconditions_fail_closed(heads, tables, message) -> None:
    with pytest.raises(MigrationSafetyError, match=message):
        verify_migration_result(heads, "20261204_0007", tables)


def test_migration_cli_errors_exit_nonzero_without_details(capsys) -> None:
    def fail() -> None:
        raise RuntimeError("sensitive driver payload")

    with pytest.raises(CommandError, match="sensitive connection details were suppressed"):
        run_guarded_migration(fail)

    def cli_fail(_config) -> None:
        raise CommandError("safe migration failure")

    options = Namespace(cmd=(cli_fail, [], {}), raiseerr=False)
    with pytest.raises(SystemExit) as exit_info:
        CommandLine().run_cmd(Config(), options)
    assert exit_info.value.code != 0
    assert "sensitive driver payload" not in capsys.readouterr().out


def test_alembic_ini_does_not_contain_a_database_url() -> None:
    ini = Path(__file__).parents[1] / "alembic.ini"
    assert "sqlalchemy.url" not in ini.read_text(encoding="utf-8").casefold()


class FakeMigrationContext:
    def __init__(self, state: dict[str, object], fail: bool = False) -> None:
        self.state = state
        self.fail = fail

    @contextmanager
    def begin_transaction(self):
        previous = dict(self.state)
        try:
            yield
        except Exception:
            self.state.clear()
            self.state.update(previous)
            self.state["rolled_back"] = True
            raise
        else:
            self.state["committed"] = True

    def run_migrations(self) -> None:
        self.state["revision"] = "20261204_0007"
        if self.fail:
            raise RuntimeError("synthetic migration failure")


def test_transactional_runner_verifies_inside_and_after_commit() -> None:
    state: dict[str, object] = {"revision": None}
    context = FakeMigrationContext(state)
    calls = []

    run_migrations_transactionally(context, lambda: calls.append(dict(state)))

    assert state["committed"] is True
    assert len(calls) == 2
    assert all(call["revision"] == "20261204_0007" for call in calls)


def test_migration_exception_rolls_back_and_does_not_verify_committed_state() -> None:
    state: dict[str, object] = {"revision": None}
    context = FakeMigrationContext(state, fail=True)
    calls = []

    with pytest.raises(RuntimeError, match="synthetic"):
        run_migrations_transactionally(context, lambda: calls.append(True))

    assert state["revision"] is None
    assert state["rolled_back"] is True
    assert "committed" not in state
    assert calls == []


def test_postcondition_failure_rolls_back_transaction() -> None:
    state: dict[str, object] = {"revision": None}
    context = FakeMigrationContext(state)
    calls = 0

    def verify() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise MigrationSafetyError("synthetic postcondition failure")

    with pytest.raises(MigrationSafetyError, match="postcondition"):
        run_migrations_transactionally(context, verify)

    assert state["revision"] is None
    assert state["rolled_back"] is True
    assert calls == 1
