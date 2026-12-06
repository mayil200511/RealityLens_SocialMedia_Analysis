"""Transactional execution and postcondition checks for online migrations."""

from collections.abc import Callable, Iterable
from typing import Any

from alembic.util import CommandError

from app.migrations.safety import MigrationSafetyError


CORE_REQUIRED_TABLES = frozenset({"users", "analysis_jobs", "analysis_results"})


def is_upgrade_command(command_options: Any) -> bool:
    """Identify Alembic's CLI upgrade command without interpreting user input."""
    command = getattr(command_options, "cmd", None)
    if not isinstance(command, tuple) or not command:
        return False
    return getattr(command[0], "__name__", None) == "upgrade"


def run_guarded_migration(operation: Callable[[], None]) -> None:
    """Map every migration failure to a safe Alembic CLI error (nonzero exit)."""
    try:
        operation()
    except CommandError:
        raise
    except MigrationSafetyError as exc:
        raise CommandError(str(exc)) from None
    except Exception:
        raise CommandError(
            "Migration execution failed; sensitive connection details were suppressed."
        ) from None


def verify_migration_result(
    current_heads: Iterable[str], expected_head: str, table_names: Iterable[str]
) -> None:
    """Fail unless the expected revision and core application tables are present."""
    actual_heads = tuple(sorted(current_heads))
    if actual_heads != (expected_head,):
        raise MigrationSafetyError("Post-migration revision verification failed.")

    existing_tables = set(table_names)
    required_tables = CORE_REQUIRED_TABLES | {"alembic_version"}
    if not required_tables.issubset(existing_tables):
        raise MigrationSafetyError("Post-migration core table verification failed.")


def run_migrations_transactionally(
    migration_context: Any, verify: Callable[[], None]
) -> None:
    """Run migrations, verify before commit, then verify committed state again."""
    with migration_context.begin_transaction():
        migration_context.run_migrations()
        verify()
    verify()
