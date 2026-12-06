"""Fail-closed configuration and identity checks for Alembic operations.

These settings are intentionally read only by the migration environment and are
not part of normal application startup.
"""

from dataclasses import dataclass
import os
from collections.abc import Mapping
from typing import Any

from sqlalchemy.engine import Connection, make_url


LEGACY_DATABASE_NAMES = frozenset({"realitylens"})
DEDICATED_DEV_DATABASE_NAME = "realitylens_main_db"


class MigrationSafetyError(RuntimeError):
    """Raised when migration intent or database identity cannot be verified."""


@dataclass(frozen=True)
class MigrationTarget:
    database_name: str


def require_migration_target(environ: Mapping[str, str] | None = None) -> MigrationTarget:
    """Require explicit opt-in and a dedicated RealityLens development DB name."""
    values = os.environ if environ is None else environ
    enabled = values.get("REALITYLENS_ALLOW_SCHEMA_MIGRATIONS", "").strip().lower()
    if enabled != "true":
        raise MigrationSafetyError(
            "Schema migrations are disabled. Set REALITYLENS_ALLOW_SCHEMA_MIGRATIONS=true "
            "for an explicitly approved migration operation."
        )

    database_name = values.get("REALITYLENS_MIGRATION_DATABASE_NAME", "").strip()
    if not database_name:
        raise MigrationSafetyError(
            "REALITYLENS_MIGRATION_DATABASE_NAME must name the dedicated development database."
        )

    normalized_name = database_name.casefold()
    if normalized_name in LEGACY_DATABASE_NAMES:
        raise MigrationSafetyError("The known legacy database is never a migration target.")
    if database_name != DEDICATED_DEV_DATABASE_NAME:
        raise MigrationSafetyError(
            "The only approved dedicated RealityLens development database is "
            f"{DEDICATED_DEV_DATABASE_NAME}."
        )
    return MigrationTarget(database_name=database_name)


def verify_url_database_name(url: str, expected_name: str) -> None:
    """Reject URLs aimed at a database other than the explicitly approved target."""
    try:
        parsed = make_url(url)
        actual_name = parsed.database
    except Exception as exc:
        raise MigrationSafetyError("Could not verify database name from the connection URL.") from exc
    if not actual_name or actual_name.casefold() in LEGACY_DATABASE_NAMES:
        raise MigrationSafetyError("The connection URL does not identify an allowed database.")
    if actual_name != expected_name:
        raise MigrationSafetyError(
            "The connection URL database name does not match "
            "REALITYLENS_MIGRATION_DATABASE_NAME."
        )


def verify_connected_database(connection: Connection, expected_name: str) -> None:
    """Verify PostgreSQL's actual database identity; fail closed on any query error."""
    try:
        result: Any = connection.exec_driver_sql("SELECT current_database()")
        actual_name = result.scalar_one_or_none()
    except Exception as exc:
        raise MigrationSafetyError("Could not verify connected PostgreSQL database identity.") from exc

    if not isinstance(actual_name, str) or not actual_name:
        raise MigrationSafetyError("Connected database identity was empty or unavailable.")
    if actual_name.casefold() in LEGACY_DATABASE_NAMES:
        raise MigrationSafetyError("The known legacy database is never a migration target.")
    if actual_name != expected_name:
        raise MigrationSafetyError(
            "Connected PostgreSQL database does not match "
            "REALITYLENS_MIGRATION_DATABASE_NAME."
        )
