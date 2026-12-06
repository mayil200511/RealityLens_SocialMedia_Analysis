# Database migrations

Alembic requires explicit process environment variables and always targets the
dedicated `realitylens_stage3_dev` database. These variables are read only by
`app.migrations.env`; normal application startup does not use them.

Before invoking Alembic, set:

```powershell
$env:REALITYLENS_ALLOW_SCHEMA_MIGRATIONS = 'true'
$env:REALITYLENS_MIGRATION_DATABASE_NAME = 'realitylens_stage3_dev'
$env:REALITYLENS_MIGRATION_SCHEMA_NAME = 'public'
$env:REALITYLENS_MIGRATION_OWNERSHIP_TOKEN = '<unique high-entropy secret>'
```

Generate a token with `python -c "import secrets; print(secrets.token_urlsafe(48))"`
and keep it in a secret manager. Migration configuration requires at least 43
characters with high character diversity. Only the SHA-256 digest is stored in
`realitylens_schema_ownership`; plaintext is not stored or included in errors.
Normal application startup does not read these migration-only settings.

The migration environment compares the configured name with the connection URL
and PostgreSQL's live `current_database()` result. Missing settings, an
unapproved name, a mismatch, or an identity query failure stops migration
execution. The live schema must also match
`REALITYLENS_MIGRATION_SCHEMA_NAME`. Offline migration output is disabled
because it cannot verify the connected database.

A complete database clone that includes its ownership record and is operated
with the same token cannot be distinguished from the original solely through
data stored inside that clone. Use external controls for clone handling.

Revision `20261201_0004` follows `20261201_0003`. It adds the
`analysis_drafts` table and permits the `awaiting_execution` analysis-job
status. It retains the ownership check. Downgrade refuses to change schema while
any draft or deferred job remains, so it cannot discard a draft or make a
deferred job claimable by converting it to `pending`.

Revision `20261201_0005` follows `20261201_0004` and adds nullable
`analysis_jobs.configuration_snapshot` for the complete reviewed configuration.
Downgrade checks schema ownership first and refuses to drop the column if any
snapshot has been stored. Existing jobs remain compatible with a null snapshot.
Neither revision has been executed as part of the Stage 6.2.4 implementation.

## One-time local ownership-token recovery

`app.migrations.ownership_recovery` is an optional Windows-only administrator
utility for replacing a lost ownership token on the existing marker. It never
runs Alembic. It is deliberately limited to the local
`realitylens_stage3_dev` database and `public` schema. The only database field
it updates is `realitylens_schema_ownership.token_digest`; the marker key,
ownership ID, database name, and schema name are checked and preserved.

Recovery requires an administrator-provided PostgreSQL connection, an approved
ticket/reference, and a backup-evidence JSON file. The PostgreSQL role must be a
superuser or own the target database, schema, and ownership table and have
`SELECT`/`UPDATE` privileges. The utility checks the backup SHA-256, inspects
the archive with `pg_restore --list`, and connects to the separately restored
verification database to check its schema, required tables, Alembic revision,
and ownership-marker identity. The evidence file format is:

```json
{
  "backup_id": "<administrator backup identifier>",
  "backup_path": "<absolute path to backup archive>",
  "backup_sha256": "<64 lowercase hexadecimal characters>",
  "restore_database": "<separate restored verification database>",
  "restore_verified_at": "<timezone-qualified ISO-8601 timestamp>"
}
```

The timestamp is an operator assertion; the utility independently verifies the
archive and the current state of the restored database, but cannot prove who
performed the restore. Keep this evidence and the approval reference in the
administrator's change record.

Run from `backend` in an elevated, local PowerShell session after the backup
and restore have been independently verified. Do not place the connection URL
in a command-line argument. Set these process-only values from the approved
secret/configuration source:

```powershell
$env:REALITYLENS_ALLOW_OWNERSHIP_RECOVERY = 'true'
$env:REALITYLENS_OWNERSHIP_RECOVERY_APPROVAL_ID = '<approved change/ticket ID>'
$env:REALITYLENS_OWNERSHIP_RECOVERY_DATABASE_URL = '<local PostgreSQL DBA URL for realitylens_stage3_dev>'
```

Then run `python -m app.migrations.ownership_recovery start --backup-evidence <evidence.json>`.
It displays the verified target and requires typing
`RECOVER OWNERSHIP realitylens_stage3_dev public`. If the process is interrupted
after credential staging, it reports a recovery ID; resume with
`python -m app.migrations.ownership_recovery resume --recovery-id <id> --backup-evidence <evidence.json>`.
`resume` repeats target,
DBA, backup and interactive-confirmation checks before continuing. Never delete
or edit a pending journal/credential to recover from an error; stop and have
the DBA review the journal and database marker. The utility stores the newly
generated token only in Windows Credential Manager and verifies it through the
unchanged normal ownership guard. It does not print the token or start a
migration.

The recovery journal is under `%ProgramData%\RealityLens\OwnershipRecovery`,
with ACLs restricted to Local System and local Administrators. Entries are
fsynced and SHA-256 hash chained. The chain is tamper evident, not tamper proof
against a local administrator who can rewrite both the log and its chain.
Credential Manager storage is scoped to the local Windows machine and user
profile. Python cannot guarantee zeroization of every in-memory token copy.
This utility does not create backups, restore databases, apply migrations, or
change migration ownership guards. Treat failure after a pending operation as
a stop-and-review condition; the `resume` command exists only for a staged
operation with a matching journal and stored credential.
