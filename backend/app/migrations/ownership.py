"""Fail-closed database, schema, and secret ownership verification."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
import hashlib
import hmac
import math
import os
import re
import uuid

import sqlalchemy as sa

from app.migrations.safety import (
    MigrationSafetyError,
    require_migration_target,
)


OWNERSHIP_TABLE = "realitylens_schema_ownership"
OWNERSHIP_KEY = "schema_owner"
APPLICATION_TABLES = frozenset(
    {"users", "email_verifications", "user_settings", "analysis_jobs", "analysis_results"}
)
CONFLICTING_TABLES = APPLICATION_TABLES | {OWNERSHIP_TABLE}
OWNERSHIP_TOKEN_ENV = "REALITYLENS_MIGRATION_OWNERSHIP_TOKEN"
OWNERSHIP_SCHEMA_ENV = "REALITYLENS_MIGRATION_SCHEMA_NAME"


@dataclass(frozen=True)
class OwnershipConfiguration:
    database_name: str
    schema_name: str
    token_digest: str


def _validate_ownership_token(token: str) -> str:
    """Accept only high-diversity, long migration secrets; never echo their value."""
    if len(token) < 43:
        raise MigrationSafetyError(
            f"{OWNERSHIP_TOKEN_ENV} must be a high-entropy token of at least 43 characters."
        )
    counts = {character: token.count(character) for character in set(token)}
    entropy = -sum((count / len(token)) * math.log2(count / len(token)) for count in counts.values())
    if len(counts) < 24 or entropy < 4.0:
        raise MigrationSafetyError(f"{OWNERSHIP_TOKEN_ENV} is weak or invalid.")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def load_ownership_configuration(
    environ: Mapping[str, str] | None = None,
) -> OwnershipConfiguration:
    values = os.environ if environ is None else environ
    target = require_migration_target(values)
    schema_name = values.get(OWNERSHIP_SCHEMA_ENV, "").strip()
    if not schema_name or len(schema_name) > 63 or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", schema_name):
        raise MigrationSafetyError(
            f"{OWNERSHIP_SCHEMA_ENV} must identify the expected PostgreSQL schema."
        )
    token = values.get(OWNERSHIP_TOKEN_ENV, "")
    if not token:
        raise MigrationSafetyError(f"{OWNERSHIP_TOKEN_ENV} must be configured explicitly.")
    return OwnershipConfiguration(
        database_name=target.database_name,
        schema_name=schema_name,
        token_digest=_validate_ownership_token(token),
    )


def reject_conflicting_application_tables(existing_table_names: Iterable[str]) -> None:
    conflicts = sorted(set(existing_table_names) & CONFLICTING_TABLES)
    if conflicts:
        raise MigrationSafetyError(
            "Initial schema migration refused because application tables already exist: "
            + ", ".join(conflicts)
        )


def verify_connected_database_schema(
    connection: sa.Connection, configuration: OwnershipConfiguration
) -> None:
    try:
        row = connection.exec_driver_sql(
            "SELECT current_database(), current_schema()"
        ).one_or_none()
    except Exception as exc:
        raise MigrationSafetyError(
            "Could not verify connected database and schema identity."
        ) from exc
    if (
        row is None
        or row[0] != configuration.database_name
        or row[1] != configuration.schema_name
    ):
        raise MigrationSafetyError(
            "Connected database or schema does not match the configured migration target."
        )


def create_ownership_record(
    connection: sa.Connection, configuration: OwnershipConfiguration
) -> str:
    ownership_id = str(uuid.uuid4())
    connection.execute(
        sa.text(
            f"INSERT INTO {OWNERSHIP_TABLE} "
            "(marker_key, ownership_id, database_name, schema_name, token_digest) "
            "VALUES (:marker_key, :ownership_id, :database_name, :schema_name, :token_digest)"
        ),
        {
            "marker_key": OWNERSHIP_KEY,
            "ownership_id": ownership_id,
            "database_name": configuration.database_name,
            "schema_name": configuration.schema_name,
            "token_digest": configuration.token_digest,
        },
    )
    return ownership_id


def require_schema_ownership(
    existing_table_names: Iterable[str],
    read_marker: Callable[[], tuple[str, str, str, str] | None],
    configuration: OwnershipConfiguration,
) -> str:
    if OWNERSHIP_TABLE not in set(existing_table_names):
        raise MigrationSafetyError("RealityLens schema ownership marker is missing.")
    try:
        marker = read_marker()
    except Exception as exc:
        raise MigrationSafetyError("RealityLens schema ownership marker could not be read.") from exc
    if marker is None:
        raise MigrationSafetyError("RealityLens schema ownership marker is missing.")
    ownership_id, database_name, schema_name, token_digest = marker
    if not all(isinstance(value, str) for value in marker):
        raise MigrationSafetyError("RealityLens schema ownership marker is invalid.")
    try:
        uuid.UUID(ownership_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise MigrationSafetyError("RealityLens schema ownership marker is invalid.") from exc
    if database_name != configuration.database_name or schema_name != configuration.schema_name:
        raise MigrationSafetyError("RealityLens schema ownership identity does not match.")
    if len(token_digest) != 64 or any(character not in "0123456789abcdef" for character in token_digest):
        raise MigrationSafetyError("RealityLens schema ownership marker is invalid.")
    if not hmac.compare_digest(token_digest, configuration.token_digest):
        raise MigrationSafetyError("RealityLens schema ownership token does not match.")
    return ownership_id


def require_database_schema_ownership(
    connection: sa.Connection,
    configuration: OwnershipConfiguration | None = None,
) -> str:
    config = configuration or load_ownership_configuration()
    verify_connected_database_schema(connection, config)

    def read_marker() -> tuple[str, str, str, str] | None:
        row = connection.execute(
            sa.text(
                f"SELECT ownership_id, database_name, schema_name, token_digest "
                f"FROM {OWNERSHIP_TABLE} WHERE marker_key = :marker_key"
            ),
            {"marker_key": OWNERSHIP_KEY},
        ).one_or_none()
        return tuple(row) if row is not None else None

    return require_schema_ownership(
        sa.inspect(connection).get_table_names(), read_marker, config
    )
