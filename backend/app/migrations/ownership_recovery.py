"""Explicit Windows-local recovery for a lost migration ownership token.

This command never invokes Alembic. It changes only ``token_digest`` on the
existing ownership row, then verifies it through the ordinary ownership guard.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import hmac
import json
try:  # Windows-only; recovery remains importable in cross-platform test runs.
    import msvcrt
except ImportError:  # pragma: no cover - only exercised off Windows
    msvcrt = None
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Protocol
from uuid import UUID, uuid4

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.migrations.ownership import (
    OWNERSHIP_KEY,
    OWNERSHIP_SCHEMA_ENV,
    OWNERSHIP_TABLE,
    OWNERSHIP_TOKEN_ENV,
    _validate_ownership_token,
    load_ownership_configuration,
    require_database_schema_ownership,
)
from app.migrations.safety import (
    DEDICATED_DEV_DATABASE_NAME,
    MigrationSafetyError,
    verify_url_database_name,
)

RECOVERY_APPROVAL_ENV = "REALITYLENS_ALLOW_OWNERSHIP_RECOVERY"
RECOVERY_APPROVAL_ID_ENV = "REALITYLENS_OWNERSHIP_RECOVERY_APPROVAL_ID"
RECOVERY_DATABASE_URL_ENV = "REALITYLENS_OWNERSHIP_RECOVERY_DATABASE_URL"
EXPECTED_SCHEMA = "public"
AUDIT_DIR_NAME = "RealityLens\\OwnershipRecovery"
JOURNAL_NAME = "recovery.jsonl"
_ZERO_HASH = "0" * 64
_JOURNAL_LOCK = threading.RLock()


class _WinFileTime(ctypes.Structure):
    _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_uint32)]


class _WinCredential(ctypes.Structure):
    _fields_ = [
        ("Flags", ctypes.c_uint32),
        ("Type", ctypes.c_uint32),
        ("TargetName", ctypes.c_wchar_p),
        ("Comment", ctypes.c_wchar_p),
        ("LastWritten", _WinFileTime),
        ("CredentialBlobSize", ctypes.c_uint32),
        ("CredentialBlob", ctypes.c_void_p),
        ("Persist", ctypes.c_uint32),
        ("AttributeCount", ctypes.c_uint32),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", ctypes.c_wchar_p),
        ("UserName", ctypes.c_wchar_p),
    ]


class RecoveryError(RuntimeError):
    """Safe operator-facing error; never carries secret values or DB URLs."""


class RecoveryPendingError(RecoveryError):
    """Indicates a staged operation that must be resumed using its ID."""

    def __init__(self, recovery_id: str) -> None:
        self.recovery_id = recovery_id
        super().__init__(f"Recovery is pending; resume with recovery ID {recovery_id}.")


@dataclass(frozen=True)
class Marker:
    marker_key: str
    ownership_id: str
    database_name: str
    schema_name: str
    token_digest: str


@dataclass(frozen=True)
class BackupEvidence:
    backup_id: str
    backup_path: Path
    backup_sha256: str
    restore_database: str
    restore_verified_at: str

    @classmethod
    def load(cls, path: Path) -> "BackupEvidence":
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            raw_backup_path = Path(payload["backup_path"]).expanduser()
            if raw_backup_path.is_symlink():
                raise ValueError("backup path cannot be a symbolic link")
            evidence = cls(
                backup_id=payload["backup_id"],
                backup_path=raw_backup_path.resolve(strict=True),
                backup_sha256=payload["backup_sha256"],
                restore_database=payload["restore_database"],
                restore_verified_at=payload["restore_verified_at"],
            )
            verified_at = datetime.fromisoformat(evidence.restore_verified_at.replace("Z", "+00:00"))
            if verified_at.tzinfo is None:
                raise ValueError("restore evidence timestamp must include a timezone")
            if verified_at > datetime.now(timezone.utc):
                raise ValueError("restore evidence timestamp cannot be in the future")
        except Exception as exc:
            raise RecoveryError("Backup evidence is missing or malformed.") from None
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", evidence.backup_id):
            raise RecoveryError("Backup evidence identifier is invalid.")
        if not re.fullmatch(r"[0-9a-f]{64}", evidence.backup_sha256):
            raise RecoveryError("Backup checksum is invalid.")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", evidence.restore_database):
            raise RecoveryError("Restore database name is invalid.")
        if evidence.restore_database == DEDICATED_DEV_DATABASE_NAME:
            raise RecoveryError("Restore verification must use a separate database.")
        return evidence


def _canonical_json(value: dict[str, Any]) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


class RecoveryJournal:
    """Restricted local JSONL audit journal with a verifiable SHA-256 chain."""

    def __init__(self, path: Path, *, secure_path: bool = True) -> None:
        self.path = path
        self.secure_path = secure_path
        if secure_path:
            _secure_windows_path(path.parent)

    def read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        previous = _ZERO_HASH
        entries: list[dict[str, Any]] = []
        try:
            with self.path.open("rb") as stream:
                for index, line in enumerate(stream, start=1):
                    if not line.endswith(b"\n"):
                        raise RecoveryError("Recovery journal has an incomplete record; manual review is required.")
                    record = json.loads(line)
                    record_hash = record.pop("entry_hash")
                    if record.get("sequence") != index or record.get("previous_hash") != previous:
                        raise RecoveryError("Recovery journal chain verification failed.")
                    calculated = hashlib.sha256(bytes.fromhex(previous) + _canonical_json(record)).hexdigest()
                    if not hmac.compare_digest(record_hash, calculated):
                        raise RecoveryError("Recovery journal chain verification failed.")
                    record["entry_hash"] = record_hash
                    previous = record_hash
                    entries.append(record)
        except RecoveryError:
            raise
        except Exception:
            raise RecoveryError("Recovery journal is unreadable; manual review is required.") from None
        return entries

    def append(self, event: str, *, actor: str, **details: Any) -> dict[str, Any]:
        with _JOURNAL_LOCK:
            entries = self.read()
            previous = entries[-1]["entry_hash"] if entries else _ZERO_HASH
            record = {
                "sequence": len(entries) + 1,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "previous_hash": previous,
                "event": event,
                "actor": actor,
                **details,
            }
            record_hash = hashlib.sha256(bytes.fromhex(previous) + _canonical_json(record)).hexdigest()
            serialized = {**record, "entry_hash": record_hash}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
            fd = os.open(self.path, flags, 0o600)
            try:
                with os.fdopen(fd, "ab", closefd=False) as stream:
                    stream.write(_canonical_json(serialized) + b"\n")
                    stream.flush()
                    os.fsync(stream.fileno())
            finally:
                os.close(fd)
            if self.secure_path and os.name == "nt":
                _set_windows_acl(self.path, directory=False)
            return serialized

    def for_identity(self, database: str, schema: str, ownership_id: str) -> list[dict[str, Any]]:
        return [
            row for row in self.read()
            if row.get("database_name") == database
            and row.get("schema_name") == schema
            and row.get("ownership_id") == ownership_id
        ]


def _set_windows_acl(path: Path, *, directory: bool) -> None:
    if os.name != "nt":
        raise RecoveryError("Ownership recovery is supported only on Windows.")
    flags = ["/inheritance:r", "/grant:r"]
    principals = ["*S-1-5-18:(F)", "*S-1-5-32-544:(F)"]
    if directory:
        principals = ["*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F"]
    try:
        result = subprocess.run(
            ["icacls.exe", str(path), *flags, *principals],
            check=False,
            capture_output=True,
            text=True,
            shell=False,
        )
    except Exception:
        raise RecoveryError("Could not secure the local recovery journal ACL.") from None
    if result.returncode != 0:
        raise RecoveryError("Could not secure the local recovery journal ACL.")


def _secure_windows_path(path: Path) -> None:
    if os.name != "nt":
        raise RecoveryError("Ownership recovery is supported only on Windows.")
    try:
        path.mkdir(parents=True, exist_ok=True)
    except Exception:
        raise RecoveryError("Could not create the restricted recovery directory.") from None
    _set_windows_acl(path, directory=True)


class WindowsCredentialManager:
    """Generic Credential Manager storage implemented with Win32 APIs."""

    CRED_TYPE_GENERIC = 1
    CRED_PERSIST_LOCAL_MACHINE = 2
    ERROR_NOT_FOUND = 1168

    def __init__(self) -> None:
        if os.name != "nt":
            raise RecoveryError("Windows Credential Manager is unavailable on this platform.")
        try:
            self._api = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
            self._write = self._api.CredWriteW
            self._write.argtypes = [ctypes.POINTER(_WinCredential), ctypes.c_uint32]
            self._write.restype = ctypes.c_int
            self._read = self._api.CredReadW
            self._read.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.POINTER(_WinCredential))]
            self._read.restype = ctypes.c_int
            self._delete = self._api.CredDeleteW
            self._delete.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32]
            self._delete.restype = ctypes.c_int
            self._free = self._api.CredFree
            self._free.argtypes = [ctypes.c_void_p]
            self._free.restype = None
        except Exception:
            raise RecoveryError("Windows Credential Manager APIs could not be initialized.") from None

    def put(self, target: str, value: bytes) -> None:
        if not value or len(value) > 4096:
            raise RecoveryError("Credential payload is invalid.")
        mutable = bytearray(value)
        buffer = (ctypes.c_ubyte * len(mutable)).from_buffer(mutable)
        credential = _WinCredential()
        credential.Type = self.CRED_TYPE_GENERIC
        credential.TargetName = target
        credential.CredentialBlobSize = len(mutable)
        credential.CredentialBlob = ctypes.cast(buffer, ctypes.c_void_p)
        credential.Persist = self.CRED_PERSIST_LOCAL_MACHINE
        credential.UserName = "RealityLens ownership recovery"
        try:
            if not self._write(ctypes.byref(credential), 0):
                raise RecoveryError("Windows Credential Manager write failed.")
        finally:
            ctypes.memset(buffer, 0, len(mutable))

    def get(self, target: str) -> bytes | None:
        pointer = ctypes.POINTER(_WinCredential)()
        if not self._read(target, self.CRED_TYPE_GENERIC, 0, ctypes.byref(pointer)):
            error = ctypes.get_last_error()
            if error == self.ERROR_NOT_FOUND:
                return None
            raise RecoveryError("Windows Credential Manager read failed.")
        try:
            item = pointer.contents
            if item.CredentialBlobSize > 4096 or not item.CredentialBlob:
                raise RecoveryError("Stored recovery credential is malformed.")
            return ctypes.string_at(item.CredentialBlob, item.CredentialBlobSize)
        finally:
            self._free(pointer)

    def delete(self, target: str) -> None:
        if not self._delete(target, self.CRED_TYPE_GENERIC, 0):
            error = ctypes.get_last_error()
            if error != self.ERROR_NOT_FOUND:
                raise RecoveryError("Windows Credential Manager delete failed.")


class RecoveryCredentialStore(Protocol):
    def put(self, target: str, value: bytes) -> None: ...
    def get(self, target: str) -> bytes | None: ...
    def delete(self, target: str) -> None: ...


def _credential_prefix(database: str, schema: str, ownership_id: str) -> str:
    return f"RealityLens/OwnershipRecovery/{database}/{schema}/{ownership_id}"


def _credential_target(database: str, schema: str, ownership_id: str, recovery_id: str, phase: str) -> str:
    return f"{_credential_prefix(database, schema, ownership_id)}/{recovery_id}/{phase}"


def _consumed_target(database: str, schema: str, ownership_id: str) -> str:
    return f"{_credential_prefix(database, schema, ownership_id)}/completed"


def _safe_json_bytes(value: dict[str, Any]) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _read_json_credential(store: RecoveryCredentialStore, target: str) -> dict[str, Any] | None:
    payload = store.get(target)
    if payload is None:
        return None
    try:
        result = json.loads(payload.decode("utf-8"))
        if not isinstance(result, dict):
            raise ValueError
        return result
    except Exception:
        raise RecoveryError("Stored recovery state is malformed.") from None


class WindowsRecoveryMutex:
    """Cross-process lock for this local Windows recovery utility."""

    def __init__(self, path: Path):
        self.path = path
        self._stream = None

    def __enter__(self):
        if os.name != "nt":
            raise RecoveryError("Ownership recovery is supported only on Windows.")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _set_windows_acl(self.path.parent, directory=True)
        self._stream = self.path.open("a+b")
        self._stream.seek(0, os.SEEK_END)
        if self._stream.tell() == 0:
            self._stream.write(b"0")
            self._stream.flush()
        self._stream.seek(0)
        deadline = time.monotonic() + 30
        while True:
            try:
                msvcrt.locking(self._stream.fileno(), msvcrt.LK_NBLCK, 1)
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    self._stream.close()
                    self._stream = None
                    raise RecoveryError("Another ownership recovery process holds the local lock.") from None
                time.sleep(0.1)

    def __exit__(self, _type, _value, _traceback):
        if self._stream is not None:
            try:
                self._stream.seek(0)
                msvcrt.locking(self._stream.fileno(), msvcrt.LK_UNLCK, 1)
            finally:
                self._stream.close()
                self._stream = None


class RecoveryRepository:
    """PostgreSQL verification and the sole marker mutation operation."""

    def __init__(self, engine, *, database_name: str = DEDICATED_DEV_DATABASE_NAME, schema_name: str = EXPECTED_SCHEMA):
        if database_name != DEDICATED_DEV_DATABASE_NAME or schema_name != EXPECTED_SCHEMA:
            raise RecoveryError("Recovery repository is restricted to the approved database and schema.")
        self.engine = engine
        self.database_name = database_name
        self.schema_name = schema_name

    def inspect_target_and_marker(self) -> tuple[Marker, str, str]:
        with self.engine.connect() as connection:
            identity = connection.execute(text("SELECT current_database(), current_schema(), current_user")).one_or_none()
            if identity is None or identity[0] != self.database_name or identity[1] != self.schema_name:
                raise RecoveryError("Connected PostgreSQL database or schema does not match the approved target.")
            actor = str(identity[2])
            self._require_dba(connection, actor)
            rows = connection.execute(
                text(
                    f"SELECT marker_key, ownership_id, database_name, schema_name, token_digest "
                    f"FROM {self.schema_name}.{OWNERSHIP_TABLE} WHERE marker_key=:marker_key"
                ),
                {"marker_key": OWNERSHIP_KEY},
            ).mappings().all()
            if len(rows) != 1:
                raise RecoveryError("Expected exactly one ownership marker row.")
            row = rows[0]
            marker = Marker(**dict(row))
            self._validate_marker(marker)
            revision = connection.execute(text(f"SELECT version_num FROM {self.schema_name}.alembic_version")).scalar_one_or_none()
            if not revision:
                raise RecoveryError("Alembic revision could not be verified.")
            return marker, actor, str(revision)

    def _require_dba(self, connection, actor: str) -> None:
        row = connection.execute(
            text(
                "SELECT r.rolsuper, d.datdba = r.oid, n.nspowner = r.oid, "
                "c.relowner = r.oid, has_table_privilege(current_user, c.oid, 'SELECT'), "
                "has_table_privilege(current_user, c.oid, 'UPDATE') "
                "FROM pg_roles r JOIN pg_database d ON d.datname=current_database() "
                "JOIN pg_namespace n ON n.nspname=:schema "
                "JOIN pg_class c ON c.relnamespace=n.oid AND c.relname=:table "
                "WHERE r.rolname=current_user"
            ),
            {"schema": self.schema_name, "table": OWNERSHIP_TABLE},
        ).one_or_none()
        if row is None or not (bool(row[0]) or all(bool(value) for value in row[1:])):
            raise RecoveryError("Connected PostgreSQL role is not authorized as a database administrator.")

    @staticmethod
    def _validate_marker(marker: Marker) -> None:
        try:
            UUID(marker.ownership_id)
        except (ValueError, TypeError, AttributeError):
            raise RecoveryError("Existing ownership marker is malformed.") from None
        if marker.marker_key != OWNERSHIP_KEY:
            raise RecoveryError("Existing ownership marker key does not match.")
        if marker.database_name != DEDICATED_DEV_DATABASE_NAME or marker.schema_name != EXPECTED_SCHEMA:
            raise RecoveryError("Existing ownership marker database or schema does not match the target.")
        if not re.fullmatch(r"[0-9a-f]{64}", marker.token_digest):
            raise RecoveryError("Existing ownership marker digest is malformed.")

    def apply_digest(self, expected: Marker, new_digest: str) -> None:
        if not re.fullmatch(r"[0-9a-f]{64}", new_digest):
            raise RecoveryError("Generated token failed validation.")
        with self.engine.begin() as connection:
            identity = connection.execute(text("SELECT current_database(), current_schema(), current_user")).one_or_none()
            if identity is None or identity[0] != self.database_name or identity[1] != self.schema_name:
                raise RecoveryError("Connected PostgreSQL database or schema changed during recovery.")
            self._require_dba(connection, str(identity[2]))
            row = connection.execute(
                text(
                    f"SELECT marker_key, ownership_id, database_name, schema_name, token_digest "
                    f"FROM {self.schema_name}.{OWNERSHIP_TABLE} WHERE marker_key=:marker_key FOR UPDATE"
                ),
                {"marker_key": OWNERSHIP_KEY},
            ).mappings().one_or_none()
            if row is None or Marker(**dict(row)) != expected:
                raise RecoveryError("Ownership marker changed since preflight; recovery aborted.")
            updated = connection.execute(
                text(
                    f"UPDATE {self.schema_name}.{OWNERSHIP_TABLE} SET token_digest=:new_digest "
                    "WHERE marker_key=:marker_key AND ownership_id=:ownership_id "
                    "AND database_name=:database_name AND schema_name=:schema_name "
                    "AND token_digest=:old_digest"
                ),
                {
                    "new_digest": new_digest,
                    "marker_key": expected.marker_key,
                    "ownership_id": expected.ownership_id,
                    "database_name": expected.database_name,
                    "schema_name": expected.schema_name,
                    "old_digest": expected.token_digest,
                },
            )
            if updated.rowcount != 1:
                raise RecoveryError("Ownership digest compare-and-swap failed; transaction rolled back.")

    def verify_guard(self, token: str) -> str:
        mapping = {
            "REALITYLENS_ALLOW_SCHEMA_MIGRATIONS": "true",
            "REALITYLENS_MIGRATION_DATABASE_NAME": self.database_name,
            OWNERSHIP_SCHEMA_ENV: self.schema_name,
            OWNERSHIP_TOKEN_ENV: token,
        }
        config = load_ownership_configuration(mapping)
        with self.engine.connect() as connection:
            return require_database_schema_ownership(connection, config)


class BackupEvidenceVerifier:
    def __init__(self, engine, *, pg_restore: str | None = None):
        self.engine = engine
        self.pg_restore = pg_restore or shutil.which("pg_restore")

    def verify(
        self, evidence: BackupEvidence, expected_revision: str, database_url, expected_marker: Marker
    ) -> dict[str, str]:
        if not evidence.backup_path.is_file() or evidence.backup_path.is_symlink():
            raise RecoveryError("Backup archive is unavailable or is a symbolic link.")
        digest = hashlib.sha256()
        with evidence.backup_path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        if not hmac.compare_digest(digest.hexdigest(), evidence.backup_sha256):
            raise RecoveryError("Backup archive checksum does not match the evidence.")
        if not self.pg_restore:
            raise RecoveryError("pg_restore is required to verify the backup archive.")
        try:
            listed = subprocess.run(
                [self.pg_restore, "--list", str(evidence.backup_path)],
                capture_output=True,
                check=False,
                shell=False,
            )
        except Exception:
            raise RecoveryError("Backup archive could not be inspected.") from None
        if listed.returncode != 0 or not listed.stdout:
            raise RecoveryError("Backup archive verification failed.")

        base = make_url(database_url) if isinstance(database_url, str) else database_url
        if evidence.restore_database == base.database:
            raise RecoveryError("Restore verification database must not be the recovery target.")
        restore_engine = create_engine(base.set(database=evidence.restore_database), poolclass=NullPool, echo=False)
        try:
            with restore_engine.connect() as connection:
                name, schema = connection.execute(text("SELECT current_database(), current_schema()")).one()
                if name != evidence.restore_database or schema != EXPECTED_SCHEMA:
                    raise RecoveryError("Restore evidence database or schema is incorrect.")
                tables = set(inspect(connection).get_table_names(schema=EXPECTED_SCHEMA))
                if not {"alembic_version", "users", "analysis_jobs", "analysis_results", OWNERSHIP_TABLE}.issubset(tables):
                    raise RecoveryError("Restore check is missing required RealityLens tables.")
                revisions = [row[0] for row in connection.execute(text(f"SELECT version_num FROM {EXPECTED_SCHEMA}.alembic_version")).all()]
                if revisions != [expected_revision]:
                    raise RecoveryError("Restore check revision does not match the source database.")
                marker = connection.execute(
                    text(
                        f"SELECT marker_key, ownership_id, database_name, schema_name, token_digest "
                        f"FROM {EXPECTED_SCHEMA}.{OWNERSHIP_TABLE} WHERE marker_key=:marker_key"
                    ),
                    {"marker_key": OWNERSHIP_KEY},
                ).one_or_none()
                if marker is None or tuple(marker) != (
                    expected_marker.marker_key,
                    expected_marker.ownership_id,
                    expected_marker.database_name,
                    expected_marker.schema_name,
                    expected_marker.token_digest,
                ):
                    raise RecoveryError("Restore verification ownership marker is invalid.")
        except RecoveryError:
            raise
        except Exception:
            raise RecoveryError("Restore verification database could not be checked.") from None
        finally:
            restore_engine.dispose()
        return {"backup_id": evidence.backup_id, "backup_sha256": evidence.backup_sha256, "restore_database": evidence.restore_database}


class OwnershipRecovery:
    def __init__(
        self,
        repository: RecoveryRepository,
        credentials: RecoveryCredentialStore,
        journal: RecoveryJournal,
        *,
        backup_verifier: BackupEvidenceVerifier,
        mutex_factory: Callable[[], Any],
        actor: str,
        approval_id: str,
        token_factory: Callable[[], str] = lambda: secrets.token_urlsafe(48),
    ) -> None:
        self.repository = repository
        self.credentials = credentials
        self.journal = journal
        self.backup_verifier = backup_verifier
        self.mutex_factory = mutex_factory
        self.actor = actor
        self.approval_id = approval_id
        self.token_factory = token_factory

    def start(self, evidence: BackupEvidence, *, confirm: Callable[[Marker], bool]) -> str:
        with self.mutex_factory():
            marker, db_actor, revision = self.repository.inspect_target_and_marker()
            self._ensure_not_replayed(marker)
            backup = self.backup_verifier.verify(evidence, revision, self.repository.engine.url, marker)
            if not confirm(marker):
                raise RecoveryError("Interactive ownership recovery confirmation was not accepted.")
            recovery_id = str(uuid4())
            self.journal.append(
                "started", actor=self.actor, database_name=marker.database_name,
                schema_name=marker.schema_name, ownership_id=marker.ownership_id,
                recovery_id=recovery_id, approval_id=self.approval_id,
                dba_role=db_actor, backup=backup,
            )
            token = self.token_factory()
            try:
                new_digest = _validate_ownership_token(token)
            except Exception:
                self.journal.append("aborted", actor=self.actor, database_name=marker.database_name,
                                    schema_name=marker.schema_name, ownership_id=marker.ownership_id,
                                    recovery_id=recovery_id, reason="generated_token_invalid")
                raise RecoveryError("Generated recovery token did not pass the existing validator.") from None
            pending_target = _credential_target(marker.database_name, marker.schema_name, marker.ownership_id, recovery_id, "pending")
            try:
                self.credentials.put(pending_target, _safe_json_bytes({"token": token, "old_digest": marker.token_digest}))
            except Exception:
                self.journal.append("aborted", actor=self.actor, database_name=marker.database_name,
                                    schema_name=marker.schema_name, ownership_id=marker.ownership_id,
                                    recovery_id=recovery_id, reason="credential_stage_failed")
                raise RecoveryError("Recovery credential could not be staged; database marker is unchanged.") from None
            try:
                self.journal.append("credential_staged", actor=self.actor, database_name=marker.database_name,
                                    schema_name=marker.schema_name, ownership_id=marker.ownership_id,
                                    recovery_id=recovery_id)
                self._finish(recovery_id, marker, token, new_digest)
            except Exception:
                raise RecoveryPendingError(recovery_id) from None
            return recovery_id

    def resume(self, recovery_id: str, evidence: BackupEvidence, *, confirm: Callable[[Marker], bool]) -> None:
        UUID(recovery_id)
        with self.mutex_factory():
            marker, _db_actor, revision = self.repository.inspect_target_and_marker()
            entries = self.journal.for_identity(marker.database_name, marker.schema_name, marker.ownership_id)
            operation = [row for row in entries if row.get("recovery_id") == recovery_id]
            if not operation or operation[-1]["event"] in {"completed", "aborted"}:
                raise RecoveryError("Recovery operation is unknown or already finished.")
            started = next((row for row in operation if row["event"] == "started"), None)
            if started is None or started.get("approval_id") != self.approval_id:
                raise RecoveryError("Recovery approval does not match the pending operation.")
            if not any(row["event"] == "credential_staged" for row in operation):
                self.credentials.delete(
                    _credential_target(marker.database_name, marker.schema_name, marker.ownership_id, recovery_id, "pending")
                )
                self.journal.append("aborted", actor=self.actor, database_name=marker.database_name,
                                    schema_name=marker.schema_name, ownership_id=marker.ownership_id,
                                    recovery_id=recovery_id, reason="secret_not_staged")
                raise RecoveryError("No staged credential exists; operation aborted without changing the database.")
            backup = self.backup_verifier.verify(evidence, revision, self.repository.engine.url, marker)
            if started.get("backup") != backup:
                raise RecoveryError("Backup evidence differs from the started recovery operation.")
            if not confirm(marker):
                raise RecoveryError("Interactive ownership recovery confirmation was not accepted.")
            payload = _read_json_credential(self.credentials, _credential_target(marker.database_name, marker.schema_name, marker.ownership_id, recovery_id, "pending"))
            if payload is None:
                raise RecoveryError("Staged credential is missing; manual review is required.")
            token = payload.get("token")
            old_digest = payload.get("old_digest")
            if not isinstance(token, str) or not isinstance(old_digest, str):
                raise RecoveryError("Staged credential is malformed.")
            new_digest = _validate_ownership_token(token)
            original_marker = Marker(
                marker.marker_key, marker.ownership_id, marker.database_name,
                marker.schema_name, old_digest,
            )
            self._finish(recovery_id, original_marker, token, new_digest, old_digest=old_digest)

    def _ensure_not_replayed(self, marker: Marker) -> None:
        consumed = self.credentials.get(_consumed_target(marker.database_name, marker.schema_name, marker.ownership_id))
        if consumed is not None:
            raise RecoveryError("Ownership recovery has already been completed for this marker.")
        events = self.journal.for_identity(marker.database_name, marker.schema_name, marker.ownership_id)
        if any(row.get("event") == "completed" for row in events):
            raise RecoveryError("Ownership recovery has already been completed for this marker.")
        active = {}
        for row in events:
            if row.get("event") in {"started", "credential_staged", "database_updated", "credential_promoted", "guard_verified"}:
                active[row.get("recovery_id")] = row
            elif row.get("event") in {"completed", "aborted"}:
                active.pop(row.get("recovery_id"), None)
        if active:
            raise RecoveryError("A recovery is already pending; resume it instead of starting another.")

    def _finish(self, recovery_id: str, expected: Marker, token: str, new_digest: str, *, old_digest: str | None = None) -> None:
        target = _credential_target(expected.database_name, expected.schema_name, expected.ownership_id, recovery_id, "pending")
        current_target = _credential_target(expected.database_name, expected.schema_name, expected.ownership_id, recovery_id, "token")
        payload = _read_json_credential(self.credentials, target)
        if payload:
            old_digest = payload.get("old_digest")
        current, _actor, _revision = self.repository.inspect_target_and_marker()
        if current == expected:
            if not old_digest or not hmac.compare_digest(current.token_digest, old_digest):
                raise RecoveryError("Database marker is neither the staged-token state nor its original state.")
            self.repository.apply_digest(expected, new_digest)
        elif current.marker_key == expected.marker_key and current.ownership_id == expected.ownership_id and current.database_name == expected.database_name and current.schema_name == expected.schema_name and hmac.compare_digest(current.token_digest, new_digest):
            pass  # Commit completed before a prior process was interrupted.
        else:
            raise RecoveryError("Ownership marker changed unexpectedly; recovery stopped.")

        entries = self.journal.for_identity(expected.database_name, expected.schema_name, expected.ownership_id)
        op_events = [row["event"] for row in entries if row.get("recovery_id") == recovery_id]
        if "database_updated" not in op_events:
            self.journal.append("database_updated", actor=self.actor, database_name=expected.database_name,
                                schema_name=expected.schema_name, ownership_id=expected.ownership_id,
                                recovery_id=recovery_id)
        self.credentials.put(current_target, token.encode("utf-8"))
        self.journal.append("credential_promoted", actor=self.actor, database_name=expected.database_name,
                            schema_name=expected.schema_name, ownership_id=expected.ownership_id,
                            recovery_id=recovery_id)
        verified_id = self.repository.verify_guard(token)
        if verified_id != expected.ownership_id:
            raise RecoveryError("Normal ownership guard returned a different ownership marker.")
        self.journal.append("guard_verified", actor=self.actor, database_name=expected.database_name,
                            schema_name=expected.schema_name, ownership_id=expected.ownership_id,
                            recovery_id=recovery_id)
        self.credentials.put(
            _consumed_target(expected.database_name, expected.schema_name, expected.ownership_id),
            recovery_id.encode("ascii"),
        )
        self.journal.append("completed", actor=self.actor, database_name=expected.database_name,
                            schema_name=expected.schema_name, ownership_id=expected.ownership_id,
                            recovery_id=recovery_id)
        self.credentials.delete(target)


class _LocalFileMutex:
    def __init__(self, path: Path):
        self.path = path

    def __call__(self):
        return WindowsRecoveryMutex(self.path)


def _operator_identity() -> str:
    domain = os.environ.get("USERDOMAIN", "")
    user = os.environ.get("USERNAME", "")
    if not user:
        raise RecoveryError("Could not determine the Windows operator identity.")
    return f"{domain}\\{user}" if domain else user


def _require_windows() -> None:
    if os.name != "nt":
        raise RecoveryError("Ownership recovery is supported only on Windows.")


def _read_environment() -> tuple[str, str]:
    _require_windows()
    if os.environ.get(RECOVERY_APPROVAL_ENV, "").strip().lower() != "true":
        raise RecoveryError("Explicit ownership recovery opt-in is required.")
    approval_id = os.environ.get(RECOVERY_APPROVAL_ID_ENV, "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", approval_id):
        raise RecoveryError("A valid administrator approval ID is required.")
    database_url = os.environ.get(RECOVERY_DATABASE_URL_ENV, "")
    if not database_url:
        raise RecoveryError("A PostgreSQL administrator connection is required.")
    try:
        target = make_url(database_url)
    except Exception:
        raise RecoveryError("The recovery database URL is invalid.") from None
    try:
        verify_url_database_name(database_url, DEDICATED_DEV_DATABASE_NAME)
    except MigrationSafetyError:
        raise RecoveryError("Recovery database URL does not identify the approved development database.") from None
    if target.host not in {"localhost", "127.0.0.1", "::1"}:
        raise RecoveryError("Ownership recovery is restricted to the local PostgreSQL server.")
    return database_url, approval_id


def _get_journal_path() -> Path:
    program_data = os.environ.get("ProgramData")
    if not program_data:
        raise RecoveryError("Windows ProgramData path is unavailable.")
    return Path(program_data) / AUDIT_DIR_NAME / JOURNAL_NAME


def _interactive_confirmation(database: str, schema: str) -> bool:
    expected = f"RECOVER OWNERSHIP {database} {schema}"
    try:
        entered = input(f"Type {expected!r} to authorize the one-time ownership recovery: ")
    except (EOFError, KeyboardInterrupt):
        return False
    return hmac.compare_digest(entered, expected)


def _build_runtime() -> tuple[OwnershipRecovery, RecoveryRepository, RecoveryJournal]:
    database_url, approval_id = _read_environment()
    engine = create_engine(database_url, poolclass=NullPool, echo=False, hide_parameters=True)
    repo = RecoveryRepository(engine)
    journal = RecoveryJournal(_get_journal_path())
    credentials = WindowsCredentialManager()
    mutex = _LocalFileMutex(journal.path.parent / "recovery.lock")
    backup_verifier = BackupEvidenceVerifier(engine)
    recovery = OwnershipRecovery(
        repo, credentials, journal, backup_verifier=backup_verifier,
        mutex_factory=mutex, actor=_operator_identity(), approval_id=approval_id,
    )
    return recovery, repo, journal


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One-time local RealityLens migration ownership recovery.")
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", help="start the one-time ownership recovery")
    start.add_argument("--backup-evidence", required=True, type=Path)
    resume = commands.add_parser("resume", help="resume an interrupted recovery")
    resume.add_argument("--recovery-id", required=True)
    resume.add_argument("--backup-evidence", required=True, type=Path)
    args = parser.parse_args(argv)

    repository = None
    try:
        recovery, repository, _journal = _build_runtime()
        evidence = BackupEvidence.load(args.backup_evidence)
        if args.command == "start":
            recovery_id = recovery.start(
                evidence,
                confirm=lambda marker: _interactive_confirmation(marker.database_name, marker.schema_name),
            )
            print(f"Ownership recovery completed. Recovery ID: {recovery_id}")
        else:
            recovery.resume(
                args.recovery_id,
                evidence,
                confirm=lambda marker: _interactive_confirmation(marker.database_name, marker.schema_name),
            )
            print(f"Ownership recovery resumed and verified. Recovery ID: {args.recovery_id}")
        return 0
    except RecoveryError as exc:
        print(f"Ownership recovery stopped: {exc}", file=sys.stderr)
        return 2
    except Exception:
        print("Ownership recovery stopped due to an unexpected error; details were suppressed.", file=sys.stderr)
        return 2
    finally:
        if repository is not None:
            repository.engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
