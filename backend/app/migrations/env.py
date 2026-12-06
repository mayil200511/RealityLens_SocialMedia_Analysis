"""Alembic environment for the new RealityLens schema only."""

from logging.config import fileConfig
from pathlib import Path
from dotenv import load_dotenv
from alembic import context
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.db.base import Base
from app.db import models  # noqa: F401 - registers model metadata
from app.migrations.safety import (
    MigrationSafetyError,
    require_migration_target,
    verify_connected_database,
    verify_url_database_name,
)
from app.migrations.ownership import (
    load_ownership_configuration,
    require_database_schema_ownership,
    verify_connected_database_schema,
)
from app.migrations.runtime import (
    is_upgrade_command,
    run_guarded_migration,
    run_migrations_transactionally,
    verify_migration_result,
)

config = context.config
# Load the project-root .env for migration safety configuration.
PROJECT_ROOT = Path(__file__).resolve().parents[3]
load_dotenv(PROJECT_ROOT / ".env", override=False)
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Refuse offline migration output because a live DB identity cannot be checked."""
    run_guarded_migration(_refuse_offline_migration)


def _refuse_offline_migration() -> None:
    require_migration_target()
    raise MigrationSafetyError(
        "Offline migrations are disabled because the target database identity "
        "cannot be verified without a connection."
    )


def run_migrations_online() -> None:
    """Run only after explicit opt-in and verification of URL and live DB identity."""
    run_guarded_migration(_run_migrations_online)


def _run_migrations_online() -> None:
    target = require_migration_target()
    ownership_configuration = load_ownership_configuration()
    settings = get_settings()
    database_url = settings.database_url.get_secret_value()
    verify_url_database_name(database_url, target.database_name)

    connectable = create_engine(database_url, poolclass=NullPool, echo=False)
    try:
        with connectable.connect() as connection:
            verify_connected_database(connection, target.database_name)
            verify_connected_database_schema(connection, ownership_configuration)
            # The identity SELECTs above autobegin on SQLAlchemy 2.x. End that
            # read transaction so Alembic owns a fresh, explicit DDL transaction.
            connection.commit()

            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                version_table="alembic_version",
                version_table_schema=ownership_configuration.schema_name,
                transactional_ddl=True,
            )
            script = ScriptDirectory.from_config(config)
            expected_head = script.get_current_head()
            if expected_head is None:
                raise MigrationSafetyError("The migration chain has no head revision.")

            def verify_result() -> None:
                migration_context = context.get_context()
                tables = set(
                    inspect(connection).get_table_names(
                        schema=ownership_configuration.schema_name
                    )
                )
                verify_migration_result(
                    migration_context.get_current_heads(), expected_head, tables
                )
                require_database_schema_ownership(connection, ownership_configuration)

            if is_upgrade_command(config.cmd_opts):
                # Check inside the transaction so a failed postcondition rolls
                # the whole upgrade back, then check again after commit.
                run_migrations_transactionally(context, verify_result)
            else:
                # `current` and other inspection commands remain read-only and
                # do not require the database to already be at the script head.
                with context.begin_transaction():
                    context.run_migrations()
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
