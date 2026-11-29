"""Schema 19 -> 20 quarantine pipeline migration: gate, backup, journal, backfill."""
import hashlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

import decision_store
import migrate_quarantine_pipeline as migration
import quarantine_pipeline
from state_schema import ANCHOR_PAYLOAD_STRICT_SCHEMA_SQL, QUARANTINE_PIPELINE_TABLES, SCHEMA_VERSION
from test_quarantine_review import _quarantine_fixture


def _downgrade_to_schema_19(state_db):
    """Strip schema-20 objects so the DB matches the shipped schema 19."""
    conn = sqlite3.connect(str(state_db))
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        for table in QUARANTINE_PIPELINE_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        for index in ("operations_parent", "operations_file_action", "operations_keep_file", "review_items_pair"):
            conn.execute(f"DROP INDEX IF EXISTS {index}")
        conn.execute("DROP TRIGGER IF EXISTS fingerprints_insert_storage_guard")
        conn.execute("DROP TRIGGER IF EXISTS fingerprint_anchor_refs_expected_hash")
        conn.executescript(ANCHOR_PAYLOAD_STRICT_SCHEMA_SQL.replace(
            f"!= {SCHEMA_VERSION}", "!= 19"))
        conn.execute("DELETE FROM settings WHERE key = 'quarantine_pipeline_cutoff'")
        conn.execute("PRAGMA user_version = 19")
        conn.commit()
    finally:
        conn.close()


def _legacy_opinion(state_db, ids):
    conn = sqlite3.connect(str(state_db))
    try:
        rows = {
            fid: conn.execute(
                "SELECT f.current_fingerprint_id, fp.raw_sha256 FROM files f JOIN fingerprints fp "
                "ON fp.fingerprint_id = f.current_fingerprint_id WHERE f.file_id = ?", (fid,)
            ).fetchone()
            for fid in (ids["body"], ids["keep"])
        }
        assessment = {
            "version": 1, "actor": "ai", "disposition": "ai_followup", "classification": "merge",
            "reason": "합본 후보", "evidence_path": "/private/example.json", "evidence_sha256": "0" * 64,
            "run_id": "actual-x", "raw_sha256_by_file_id": {fid: r[1] for fid, r in rows.items()},
        }
        conn.execute(
            "INSERT INTO review_items(candidate_file_id, reference_file_id, left_fingerprint_id, "
            "right_fingerprint_id, classification, state, evidence_json) VALUES (?,?,?,?,?,?,?)",
            (ids["body"], ids["keep"], rows[ids["body"]][0], rows[ids["keep"]][0], "ordered_body_review",
             "superseded", json.dumps({"ai_review_assessment": assessment})),
        )
        conn.commit()
    finally:
        conn.close()


def _schema19_fixture(tmp_path):
    state_db, ids, ops, paths, _ = _quarantine_fixture(tmp_path)
    _legacy_opinion(state_db, ids)
    _downgrade_to_schema_19(state_db)
    return state_db, ids, ops, tmp_path / "house", tmp_path / "temp"


def _journal_rows_digest(state_db):
    conn = sqlite3.connect(str(state_db))
    try:
        digest = hashlib.sha256()
        for table in ("operations", "fingerprints", "files", "decisions", "review_items"):
            for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid"):
                digest.update(repr(tuple(row)).encode())
        return digest.hexdigest()
    finally:
        conn.close()


def _version(state_db):
    conn = sqlite3.connect(str(state_db))
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def _run(state_db, house, temp):
    return migration.apply_migration(state_db, house_dir=house, temp_dir=temp, allow_dirty=True)


def test_plan_is_read_only_and_routine_open_refuses_schema_19(tmp_path):
    state_db, ids, ops, house, temp = _schema19_fixture(tmp_path)
    before = (state_db.read_bytes(), _journal_rows_digest(state_db))

    plan = migration.build_plan(state_db, allow_dirty=True)

    assert plan["apply_available"], plan["blockers"]
    assert plan["quarantine_operation_count"] == 4
    assert plan["undisposed_quarantine_count"] == 4
    assert (state_db.read_bytes(), _journal_rows_digest(state_db)) == before
    with pytest.raises(RuntimeError, match="migrate_quarantine_pipeline.py"):
        decision_store.initialize_state_db(state_db, migrate=True)


def test_apply_backfills_every_operation_without_touching_journal_rows(tmp_path):
    state_db, ids, ops, house, temp = _schema19_fixture(tmp_path)
    journal_rows = _journal_rows_digest(state_db)

    result = _run(state_db, house, temp)

    assert result["status"] == "succeeded"
    assert _version(state_db) == SCHEMA_VERSION == 20
    assert _journal_rows_digest(state_db) == journal_rows
    backfill = result["backfill"]
    assert backfill["item_count"] == backfill["quarantine_operation_count"] == 4
    assert backfill["evidence_count"] == 4
    assert backfill["legacy_assessments_copied"] == 1
    conn = decision_store.connect_state_db(state_db)
    try:
        decision_store.validate_schema(conn)
        states = dict(conn.execute("SELECT operation_id, state FROM quarantine_items"))
        assert set(states) == set(ops.values())
        assert states[ops["old_keep"]] == "pending_ai"
        events = conn.execute(
            "SELECT COUNT(*) FROM quarantine_item_events WHERE from_state IS NULL AND actor = 'migration'"
        ).fetchone()[0]
        assert events == 4
        exact = conn.execute(
            "SELECT * FROM quarantine_evidence WHERE operation_id = ?", (ops["exact"],)
        ).fetchone()
        assert exact["classification"] == "exact_raw_sha256"
        assert exact["completeness"] == "backfilled"
        body = conn.execute(
            "SELECT * FROM quarantine_evidence WHERE operation_id = ?", (ops["body"],)
        ).fetchone()
        assert body["completeness"] == "missing" and body["evidence_source"] == "none"
        opinion = conn.execute("SELECT * FROM ai_assessments").fetchone()
        assert opinion["verdict"] == "legacy_route" and opinion["legacy_route"] == "ai_followup"
        assert opinion["subject_kind"] == "quarantine_op" and opinion["operation_id"] == ops["body"]
        item = conn.execute(
            "SELECT last_assessment_id FROM quarantine_items WHERE operation_id = ?", (ops["body"],)
        ).fetchone()
        assert item[0] == opinion["assessment_id"]
        settings = dict(conn.execute(
            "SELECT key, value FROM settings WHERE key LIKE 'quarantine_pipeline_migration_%'"
        ))
        assert settings["quarantine_pipeline_migration_status"] == "reported"
    finally:
        conn.close()
    backup = Path(result["backup_path"])
    assert backup.is_file()
    assert not [p for p in backup.parent.iterdir() if ".partial" in p.name or p.name.startswith(backup.name + "-")]
    assert hashlib.sha256(backup.read_bytes()).hexdigest() == result["backup_sha256"]
    assert _version(backup) == 19
    # Re-running is idempotent and returns the recorded report.
    assert _run(state_db, house, temp)["migration_id"] == result["migration_id"]


def test_schema_20_records_are_append_only(tmp_path):
    state_db, ids, ops, house, temp = _schema19_fixture(tmp_path)
    _run(state_db, house, temp)
    conn = decision_store.connect_state_db(state_db)
    try:
        evidence = dict(conn.execute(
            "SELECT * FROM quarantine_evidence WHERE operation_id = ?", (ops["body"],)).fetchone())
        columns = ", ".join(evidence)
        marks = ", ".join("?" * len(evidence))
        for sql, params in (
            ("UPDATE quarantine_evidence SET classification = 'x'", ()),
            ("DELETE FROM quarantine_evidence", ()),
            # INSERT OR REPLACE deletes without firing DELETE triggers.
            (f"INSERT OR REPLACE INTO quarantine_evidence({columns}) VALUES ({marks})",
             tuple(evidence.values())),
            ("UPDATE ai_assessments SET reason = 'x'", ()),
            ("DELETE FROM quarantine_item_events", ()),
            ("DELETE FROM quarantine_items", ()),
            (f"UPDATE quarantine_items SET state = 'cleared' WHERE operation_id = {ops['body']}", ()),
            # An event must start from the item's current state.
            ("INSERT INTO quarantine_item_events(operation_id, from_state, to_state, reason, actor) "
             f"VALUES ({ops['body']}, 'hold_merge', 'cleared', 'x', 'system')", ()),
            ("INSERT INTO quarantine_item_events(operation_id, from_state, to_state, reason, actor) "
             f"VALUES ({ops['body']}, NULL, 'cleared', 'x', 'system')", ()),
        ):
            with pytest.raises(sqlite3.DatabaseError):
                conn.execute(sql, params)
            conn.rollback()
        conn.execute("BEGIN")
        assert quarantine_pipeline.transition_item(
            conn, ops["body"], "cleared", reason="test", actor="system") == "pending_ai"
        quarantine_pipeline.transition_item(conn, ops["body"], "purged", reason="test", actor="writer")
        # Terminal items are frozen entirely.
        for sql in (
            f"UPDATE quarantine_items SET state_reason = 'tampered' WHERE operation_id = {ops['body']}",
            "INSERT INTO quarantine_item_events(operation_id, from_state, to_state, reason, actor) "
            f"VALUES ({ops['body']}, 'purged', 'pending_ai', 'x', 'system')",
        ):
            with pytest.raises(sqlite3.DatabaseError):
                conn.execute(sql)
        with pytest.raises(RuntimeError, match="already purged"):
            quarantine_pipeline.transition_item(
                conn, ops["body"], "purged", reason="again", actor="system", batch_id=None,
                related_operation_id=ops["exact"])
        conn.rollback()
        # Watermarks move forward only and are never replaced or deleted.
        conn.execute("BEGIN")
        conn.execute("INSERT INTO recall_watermarks(scope, detection_policy_version, covered_ingest_operation_id) "
                     f"VALUES ('full_sweep', 'v1', {ops['old_keep']})")
        for sql in (
            f"UPDATE recall_watermarks SET covered_ingest_operation_id = {ops['exact']} WHERE scope = 'full_sweep'",
            "INSERT OR REPLACE INTO recall_watermarks(scope, detection_policy_version, covered_ingest_operation_id) "
            f"VALUES ('full_sweep', 'v1', {ops['exact']})",
            "DELETE FROM recall_watermarks",
        ):
            with pytest.raises(sqlite3.DatabaseError):
                conn.execute(sql)
        conn.rollback()
    finally:
        conn.close()


def test_writers_are_gated_from_commit_until_report(tmp_path, monkeypatch):
    import library_server

    state_db, ids, ops, house, temp = _schema19_fixture(tmp_path)

    def crash(name):
        if name == "logical_committed":
            raise RuntimeError("crash")
    monkeypatch.setattr(migration, "_migration_failpoint", crash)
    with pytest.raises(RuntimeError, match="crash"):
        _run(state_db, house, temp)
    conn = decision_store.connect_state_db(state_db)
    try:
        with pytest.raises(RuntimeError, match="quarantine pipeline migration is incomplete"):
            with decision_store.transaction(conn):
                pass
        assert decision_store.pending_migration_gate(conn)[0] == "quarantine pipeline"
    finally:
        conn.close()
    with pytest.raises(RuntimeError, match="migrate_quarantine_pipeline.py --run"):
        library_server._ensure_server_schema(SimpleNamespace(state_db=state_db))

    monkeypatch.setattr(migration, "_migration_failpoint", lambda name: None)
    assert _run(state_db, house, temp)["status"] == "succeeded"
    conn = decision_store.connect_state_db(state_db)
    try:
        assert decision_store.pending_migration_gate(conn) is None
        with decision_store.transaction(conn):
            pass
    finally:
        conn.close()


def test_rollback_backup_is_protected_from_retention(tmp_path):
    state_db, ids, ops, house, temp = _schema19_fixture(tmp_path)
    result = _run(state_db, house, temp)
    conn = decision_store.connect_state_db(state_db)
    try:
        protected = decision_store.protected_state_backup_paths(conn)
    finally:
        conn.close()
    assert str(Path(result["backup_path"]).resolve()) in protected


def test_plan_does_not_checkpoint_an_open_wal(tmp_path):
    state_db, ids, ops, house, temp = _schema19_fixture(tmp_path)
    writer = sqlite3.connect(str(state_db))
    try:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("INSERT INTO settings(key, value) VALUES ('wal_probe', '1')")
        writer.commit()
        wal = Path(f"{state_db}-wal")
        before = (state_db.read_bytes(), wal.read_bytes())
        assert before[1]
        migration.build_plan(state_db, allow_dirty=True)
        assert (state_db.read_bytes(), wal.read_bytes()) == before
    finally:
        writer.close()


def test_failure_before_commit_leaves_schema_19_and_resume_takes_fresh_backup(tmp_path, monkeypatch):
    state_db, ids, ops, house, temp = _schema19_fixture(tmp_path)
    journal_rows = _journal_rows_digest(state_db)

    def fail(name):
        if name == "before_commit":
            raise RuntimeError("injected")
    monkeypatch.setattr(migration, "_migration_failpoint", fail)
    with pytest.raises(RuntimeError, match="injected"):
        _run(state_db, house, temp)
    assert _version(state_db) == 19
    assert _journal_rows_digest(state_db) == journal_rows
    journal = json.loads(migration._journal_path(state_db).read_text())
    assert journal["phase"] == "prepared"

    monkeypatch.setattr(migration, "_migration_failpoint", lambda name: None)
    result = _run(state_db, house, temp)
    assert result["status"] == "succeeded"
    journal = json.loads(migration._journal_path(state_db).read_text())
    assert journal["writer_epoch"] == 2 and journal["phase"] == "reported"


def test_crash_after_commit_resumes_to_report(tmp_path, monkeypatch):
    state_db, ids, ops, house, temp = _schema19_fixture(tmp_path)

    def crash(name):
        if name == "logical_committed":
            raise RuntimeError("crash")
    monkeypatch.setattr(migration, "_migration_failpoint", crash)
    with pytest.raises(RuntimeError, match="crash"):
        _run(state_db, house, temp)
    assert _version(state_db) == 20
    monkeypatch.setattr(migration, "_migration_failpoint", lambda name: None)
    result = _run(state_db, house, temp)
    assert result["status"] == "succeeded"
    assert result["verified"]["quarantine_item_count"] == 4


def test_active_authorization_blocks_without_changes(tmp_path):
    state_db, ids, ops, house, temp = _schema19_fixture(tmp_path)
    conn = sqlite3.connect(str(state_db))
    try:
        conn.execute(
            "INSERT INTO actual_runs(run_id, state, house_root, temp_root, backup_path, backup_sha256) "
            "VALUES ('actual-blocker', 'approved', ?, ?, '/x', ?)", (str(house), str(temp), "0" * 64))
        conn.commit()
    finally:
        conn.close()
    before = _journal_rows_digest(state_db)
    with pytest.raises(RuntimeError, match="actual_run:actual-blocker"):
        _run(state_db, house, temp)
    assert _version(state_db) == 19
    assert _journal_rows_digest(state_db) == before
    assert not list((state_db.parent / "backups").glob("before_quarantine_pipeline_v20_*"))


def test_schema_19_defects_are_refused_before_commit(tmp_path):
    state_db, ids, ops, house, temp = _schema19_fixture(tmp_path)
    conn = sqlite3.connect(str(state_db))
    try:
        conn.execute("DROP TRIGGER fingerprints_no_delete")
        conn.commit()
    finally:
        conn.close()
    # The read-only plan already reports it, before any backup is taken.
    plan = migration.build_plan(state_db, allow_dirty=True)
    assert not plan["apply_available"]
    assert any("fingerprints_no_delete" in b for b in plan["blockers"])
    with pytest.raises(RuntimeError, match="fingerprints_no_delete"):
        _run(state_db, house, temp)
    assert _version(state_db) == 19
    assert not list((state_db.parent / "backups").glob("before_quarantine_pipeline_v20_*"))
    conn = sqlite3.connect(str(state_db))
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM settings WHERE key LIKE 'quarantine_pipeline_migration_%'").fetchone()[0] == 0
    finally:
        conn.close()


def test_commit_lost_before_its_journal_never_deletes_a_backup(tmp_path, monkeypatch):
    import shutil

    state_db, ids, ops, house, temp = _schema19_fixture(tmp_path)

    def crash(name):
        if name == "after_commit":
            raise RuntimeError("crash")
    monkeypatch.setattr(migration, "_migration_failpoint", crash)
    with pytest.raises(RuntimeError, match="crash"):
        _run(state_db, house, temp)
    journal = json.loads(migration._journal_path(state_db).read_text())
    assert journal["phase"] == "prepared" and _version(state_db) == 20
    first_backup = Path(journal["backup_path"])
    first_sha = hashlib.sha256(first_backup.read_bytes()).hexdigest()
    # The operator rolls back to schema 19 from that backup.
    for suffix in ("-wal", "-shm"):
        Path(f"{state_db}{suffix}").unlink(missing_ok=True)
    shutil.copyfile(first_backup, state_db)
    assert _version(state_db) == 19

    monkeypatch.setattr(migration, "_migration_failpoint", lambda name: None)
    result = _run(state_db, house, temp)
    assert result["status"] == "succeeded"
    assert first_backup.is_file() and hashlib.sha256(first_backup.read_bytes()).hexdigest() == first_sha
    assert Path(result["backup_path"]) != first_backup
    journal = json.loads(migration._journal_path(state_db).read_text())
    assert journal["previous_backups"][0]["path"] == str(first_backup)


def test_gate_blocks_fingerprint_writes_and_cutoff_is_required(tmp_path):
    import quarantine_pipeline

    state_db, ids, ops, house, temp = _schema19_fixture(tmp_path)
    _run(state_db, house, temp)
    conn = decision_store.connect_state_db(state_db)
    try:
        conn.execute("INSERT INTO settings(key, value) VALUES ('quarantine_pipeline_migration_gate', 'active')")
        with pytest.raises(sqlite3.DatabaseError, match="state migration is active"):
            conn.execute(
                "INSERT INTO fingerprints(file_id, canonical_path, size, mtime_ns, normalizer_version, "
                "fingerprint_version, status) VALUES (?, '/x', 1, 1, 'n', 'f', 'ok')", (ids["keep"],))
        conn.rollback()
        conn.execute("BEGIN")
        conn.execute("DELETE FROM settings WHERE key = 'quarantine_pipeline_cutoff'")
        with pytest.raises(RuntimeError, match="cutoff is not recorded"):
            quarantine_pipeline.verify_projection(conn)
        conn.rollback()
    finally:
        conn.close()


def test_fresh_schema_20_database_has_a_zero_cutoff(tmp_path):
    import quarantine_pipeline

    conn = decision_store.initialize_state_db(tmp_path / "fresh.sqlite3")
    try:
        quarantine_pipeline.verify_projection(conn)
        assert quarantine_pipeline.pipeline_cutoff(conn) == {"decision_id": 0, "operation_id": 0}
    finally:
        conn.close()
