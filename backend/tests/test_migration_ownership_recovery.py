from __future__ import annotations

import hashlib
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.engine import make_url

from app.migrations import ownership_recovery as recovery_module
from app.migrations.ownership_recovery import (
    BackupEvidence,
    Marker,
    OwnershipRecovery,
    RecoveryPendingError,
    RecoveryRepository,
    RecoveryError,
    RecoveryJournal,
    _read_environment,
)


def _token(seed: str) -> str:
    alphabet = "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789!@#$%^&*()-_=+[]{}"
    return (seed + alphabet)[:64]


class MemoryCredentials:
    def __init__(self):
        self.values: dict[str, bytes] = {}
        self.fail_target: str | None = None
        self.fail_put = False
        self.fail_get = False

    def put(self, target: str, value: bytes) -> None:
        if self.fail_put or target == self.fail_target:
            raise RecoveryError("credential write failed")
        self.values[target] = bytes(value)

    def get(self, target: str) -> bytes | None:
        if self.fail_get:
            raise RecoveryError("credential read failed")
        return self.values.get(target)

    def delete(self, target: str) -> None:
        self.values.pop(target, None)


class FakeRepository:
    def __init__(self, *, authorized: bool = True, database: str = "realitylens_main_db"):
        self.marker = Marker("schema_owner", str(uuid4()), database, "public", "a" * 64)
        self.database_name = database
        self.schema_name = "public"
        self.engine = SimpleNamespace(url=make_url(f"postgresql://local/{database}"))
        self.authorized = authorized
        self.fail_after_commit = False
        self._failed_after_commit = False
        self.apply_calls = 0

    def inspect_target_and_marker(self):
        if not self.authorized:
            raise RecoveryError("DBA authorization required")
        if self.marker.database_name != "realitylens_main_db" or self.marker.schema_name != "public":
            raise RecoveryError("Connected PostgreSQL database or schema does not match the approved target.")
        return self.marker, "test_dba", "20261204_0007"

    def apply_digest(self, expected: Marker, new_digest: str):
        if self.marker != expected:
            raise RecoveryError("compare-and-swap failed")
        self.marker = Marker(
            expected.marker_key, expected.ownership_id, expected.database_name,
            expected.schema_name, new_digest,
        )
        self.apply_calls += 1
        if self.fail_after_commit and not self._failed_after_commit:
            self._failed_after_commit = True
            raise RuntimeError("simulated lost acknowledgement")

    def verify_guard(self, token: str) -> str:
        if hashlib.sha256(token.encode()).hexdigest() != self.marker.token_digest:
            raise RecoveryError("normal guard rejected token")
        return self.marker.ownership_id


class FakeBackupVerifier:
    def verify(self, evidence, revision, database_url, expected_marker):
        assert evidence.backup_id == "backup-verified-001"
        assert expected_marker.database_name == "realitylens_main_db"
        return {
            "backup_id": evidence.backup_id,
            "backup_sha256": evidence.backup_sha256,
            "restore_database": evidence.restore_database,
        }


class LockFactory:
    def __init__(self):
        self.lock = threading.RLock()

    @contextmanager
    def __call__(self):
        with self.lock:
            yield


def _service(tmp_path: Path, *, authorized=True, fail_after_commit=False, token=None, credentials=None):
    repo = FakeRepository(authorized=authorized)
    repo.fail_after_commit = fail_after_commit
    store = credentials or MemoryCredentials()
    journal = RecoveryJournal(tmp_path / "audit.jsonl", secure_path=False)
    service = OwnershipRecovery(
        repo,
        store,
        journal,
        backup_verifier=FakeBackupVerifier(),
        mutex_factory=LockFactory(),
        actor="test-operator",
        approval_id="approved-ticket-123",
        token_factory=(lambda: token) if token else (lambda: _token("new-generated")),
    )
    evidence = BackupEvidence("backup-verified-001", tmp_path / "backup.dump", "b" * 64, "realitylens_restore_check", "2026-12-04T12:00:00+00:00")
    return service, repo, store, journal, evidence


def test_unauthorized_and_wrong_target_stop_before_mutation(tmp_path):
    service, repo, _store, _journal, evidence = _service(tmp_path, authorized=False)
    with pytest.raises(RecoveryError, match="DBA"):
        service.start(evidence, confirm=lambda _marker: True)
    assert repo.apply_calls == 0

    wrong = FakeRepository(database="realitylens")
    service.repository = wrong
    with pytest.raises(RecoveryError, match="target"):
        service.start(evidence, confirm=lambda _marker: True)
    assert wrong.marker.token_digest == "a" * 64


def test_environment_rejects_wrong_target_without_echoing_url(monkeypatch):
    monkeypatch.setattr(recovery_module, "_require_windows", lambda: None)
    monkeypatch.setenv(recovery_module.RECOVERY_APPROVAL_ENV, "true")
    monkeypatch.setenv(recovery_module.RECOVERY_APPROVAL_ID_ENV, "approved-ticket-123")
    monkeypatch.setenv(recovery_module.RECOVERY_DATABASE_URL_ENV, "postgresql://user:password@localhost/realitylens")
    with pytest.raises(RecoveryError, match="approved development database") as error:
        _read_environment()
    assert "password" not in str(error.value)


def test_digest_compare_and_swap_rolls_back_and_updates_only_digest():
    marker = Marker("schema_owner", str(uuid4()), "realitylens_main_db", "public", "a" * 64)

    class Result:
        def __init__(self, row=None, rowcount=None):
            self.row = row
            self.rowcount = rowcount

        def one_or_none(self):
            return self.row

        def mappings(self):
            return self

    class Connection:
        def __init__(self):
            self.statements = []

        def execute(self, statement, params=None):
            sql = str(statement)
            self.statements.append(sql)
            if "SELECT current_database()" in sql:
                return Result(("realitylens_main_db", "public", "test_dba"))
            if "SELECT r.rolsuper" in sql:
                return Result((False, True, True, True, True, True))
            if "FOR UPDATE" in sql:
                return Result({
                    "marker_key": marker.marker_key,
                    "ownership_id": marker.ownership_id,
                    "database_name": marker.database_name,
                    "schema_name": marker.schema_name,
                    "token_digest": marker.token_digest,
                })
            if sql.startswith("UPDATE"):
                return SimpleNamespace(rowcount=0)
            raise AssertionError("Unexpected SQL statement")

    class Engine:
        url = make_url("postgresql://local/realitylens_main_db")

        def __init__(self):
            self.connection = Connection()
            self.rolled_back = False

        @contextmanager
        def begin(self):
            try:
                yield self.connection
            except Exception:
                self.rolled_back = True
                raise

    engine = Engine()
    repository = RecoveryRepository(engine)
    with pytest.raises(RecoveryError, match="compare-and-swap"):
        repository.apply_digest(marker, "c" * 64)
    assert engine.rolled_back
    update = next(sql for sql in engine.connection.statements if sql.startswith("UPDATE"))
    assert "SET token_digest=:new_digest" in update
    assert "SET marker_key" not in update
    assert "ownership_id=:ownership_id" in update
    assert any("FOR UPDATE" in sql for sql in engine.connection.statements)


def test_completed_recovery_is_replay_protected(tmp_path):
    service, repo, store, _journal, evidence = _service(tmp_path)
    service.start(evidence, confirm=lambda _marker: True)
    with pytest.raises(RecoveryError, match="already been completed"):
        service.start(evidence, confirm=lambda _marker: True)
    assert repo.apply_calls == 1
    assert any(key.endswith("/completed") for key in store.values)


def test_interrupted_after_database_commit_can_resume_and_preserves_marker_fields(tmp_path):
    service, repo, _store, journal, evidence = _service(tmp_path, fail_after_commit=True)
    original = repo.marker
    with pytest.raises(RecoveryPendingError, match="resume with recovery ID") as pending:
        service.start(evidence, confirm=lambda _marker: True)
    recovery_id = pending.value.recovery_id
    assert recovery_id == next(row["recovery_id"] for row in journal.read() if row["event"] == "started")
    service.resume(recovery_id, evidence, confirm=lambda _marker: True)
    assert repo.marker.marker_key == original.marker_key
    assert repo.marker.ownership_id == original.ownership_id
    assert repo.marker.database_name == original.database_name
    assert repo.marker.schema_name == original.schema_name
    assert repo.apply_calls == 1
    assert [row["event"] for row in journal.read()][-1] == "completed"


def test_credential_failure_leaves_marker_unchanged_and_journals_abort(tmp_path):
    service, repo, store, journal, evidence = _service(tmp_path)
    original = repo.marker
    store.fail_put = True
    # Credential failure before staging never reaches the marker mutation.
    with pytest.raises(RecoveryError, match="could not be staged"):
        service.start(evidence, confirm=lambda _marker: True)
    assert repo.marker == original
    assert not any(row["event"] == "database_updated" for row in journal.read())
    assert journal.read()[-1]["event"] == "aborted"


def test_credential_read_failure_fails_closed_before_start(tmp_path):
    store = MemoryCredentials()
    store.fail_get = True
    service, repo, _store, _journal, evidence = _service(tmp_path, credentials=store)
    with pytest.raises(RecoveryError, match="credential read failed"):
        service.start(evidence, confirm=lambda _marker: True)
    assert repo.apply_calls == 0


def test_concurrent_start_allows_only_one_pending_recovery(tmp_path):
    service, repo, _store, journal, evidence = _service(tmp_path)
    service.mutex_factory = LockFactory()
    outcomes: list[str] = []
    barrier = threading.Barrier(3)

    def run():
        barrier.wait()
        try:
            service.start(evidence, confirm=lambda _marker: True)
            outcomes.append("complete")
        except RecoveryError:
            outcomes.append("rejected")

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["complete", "rejected"]
    assert repo.apply_calls == 1
    assert len([row for row in journal.read() if row["event"] == "completed"]) == 1


def test_confirmation_rejection_and_journal_tampering_fail_closed(tmp_path):
    service, repo, _store, journal, evidence = _service(tmp_path)
    with pytest.raises(RecoveryError, match="confirmation"):
        service.start(evidence, confirm=lambda _marker: False)
    assert repo.apply_calls == 0
    journal.append("probe", actor="test", database_name=repo.database_name, schema_name="public", ownership_id=repo.marker.ownership_id)
    journal.path.write_text(journal.path.read_text(encoding="utf-8").replace('"event":"probe"', '"event":"tampered"'), encoding="utf-8")
    with pytest.raises(RecoveryError, match="chain"):
        journal.read()

