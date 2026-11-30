#!/usr/bin/env python3
"""Plan, apply, and resume the guarded schema 19 -> 20 quarantine pipeline migration.

Without ``--run`` this only reports the plan and blockers (read-only). With
``--run`` it follows the payload migrator's contract: root lock, one writer
epoch (``BEGIN IMMEDIATE``) from preflight through commit, a verified SQLite
backup before any change, a journal that survives crashes, post-commit
Doctor, and a report whose checksum is recorded in the DB. The migration only
adds tables, triggers and indexes and appends backfill rows; it never
rewrites operations, fingerprints, decisions or files.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

import decision_store
import migrate_fingerprint_payloads as payload_migration
from migrate_fingerprint_payloads import (
    _atomic_write_json,
    _fsync_directory,
    _read_json,
    _sha256,
    _storage_extent,
    _upsert_setting,
)
from mutation_io import mutation_lock_for_roots
from project_paths import HOUSE_DIR, STATE_DB, TEMP_DIR
import quarantine_pipeline
from fingerprint_payloads import validate_anchor_payload_storage
from state_repository import QUARANTINE_PIPELINE_MIGRATION_GATE, _migrate_quarantine_pipeline_schema_connection
from state_schema import QUARANTINE_OPERATION_ACTIONS
from state_repository import sqlite_file_uri

SOURCE_SCHEMA = 19
TARGET_SCHEMA = 20
JOURNAL_PREFIX = "quarantine_pipeline_migration_v20"
SETTING_PREFIX = "quarantine_pipeline_migration_"
_PHASES = {"preparing": 0, "prepared": 1, "logical_committed": 2, "verified": 3, "reported": 4}


def _migration_failpoint(_name: str) -> None:
    """Monkeypatchable crash/failure boundary used by migration fault tests."""


def _journal_path(state_db: Path) -> Path:
    identity = hashlib.sha256(str(state_db).encode("utf-8")).hexdigest()[:12]
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", state_db.stem)[:48] or "state"
    return state_db.parent / "reports" / f"{JOURNAL_PREFIX}_{stem}_{identity}_journal.json"


def _artifact_paths(state_db: Path, migration_id: str, epoch: int = 1) -> tuple[Path, Path]:
    # One backup per writer epoch: a later epoch never reuses or deletes an
    # earlier one (the DB may have been restored from it).
    suffix = "" if epoch == 1 else f"_e{epoch}"
    backup = state_db.parent / "backups" / f"before_quarantine_pipeline_v20_{migration_id}{suffix}.sqlite3"
    report = state_db.parent / "reports" / f"quarantine_pipeline_migration_v20_{migration_id}.json"
    return backup, report


def _phase_at_least(journal: dict, phase: str) -> bool:
    return _PHASES[journal["phase"]] >= _PHASES[phase]


def _write_journal(path: Path, journal: dict, phase: str, **updates) -> dict:
    updated = dict(journal)
    updated.update(updates)
    updated["phase"] = phase
    updated["updated_at"] = datetime.now(timezone.utc).isoformat()
    _atomic_write_json(path, updated)
    return updated


def _validate_journal_identity(journal: dict, state_db: Path) -> None:
    if journal.get("kind") != "quarantine_pipeline_migration_journal":
        raise RuntimeError("migration journal kind is invalid")
    if journal.get("state_db") != str(state_db):
        raise RuntimeError("migration journal belongs to another state DB")
    if journal.get("target_schema") != TARGET_SCHEMA or journal.get("phase") not in _PHASES:
        raise RuntimeError("migration journal target or phase is invalid")
    migration_id = journal.get("migration_id")
    if not isinstance(migration_id, str) or not re.fullmatch(r"[0-9a-f]{32}", migration_id):
        raise RuntimeError("migration journal ID is invalid")
    backup, report = _artifact_paths(state_db, migration_id, int(journal.get("writer_epoch", 1)))
    if (journal.get("backup_path") != str(backup)
            or journal.get("backup_partial_path") != str(backup) + ".partial"
            or journal.get("report_path") != str(report)):
        raise RuntimeError("migration journal artifact paths are invalid")


def _archive_stale_journal(path: Path, journal: dict) -> Path:
    suffix = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archived = path.with_name(f"{path.stem}.stale-{suffix}-{journal['migration_id'][:8]}{path.suffix}")
    os.replace(path, archived)
    _fsync_directory(path.parent)
    return archived


def _source_provenance(*, allow_dirty: bool) -> dict:
    provenance = payload_migration._source_provenance(allow_dirty=allow_dirty)
    here = Path(__file__).resolve()
    provenance["migration_script_sha256"] = _sha256(here)
    provenance["pipeline_module_sha256"] = _sha256(here.with_name("quarantine_pipeline.py"))
    return provenance


def _counts(conn) -> dict:
    marks = ",".join("?" * len(QUARANTINE_OPERATION_ACTIONS))
    quarantine = int(conn.execute(
        f"SELECT COUNT(*) FROM operations WHERE state = 'committed' AND action IN ({marks})",
        QUARANTINE_OPERATION_ACTIONS,
    ).fetchone()[0])
    disposed = int(conn.execute(
        f"SELECT COUNT(DISTINCT q.operation_id) FROM operations q JOIN operations c "
        f"ON c.parent_operation_id = q.operation_id WHERE q.state = 'committed' "
        f"AND q.action IN ({marks}) AND c.state = 'committed' "
        "AND c.action IN ('quarantine_purge', 'user_quarantine_restore')",
        QUARANTINE_OPERATION_ACTIONS,
    ).fetchone()[0])
    return {
        "operation_count": int(conn.execute("SELECT COUNT(*) FROM operations").fetchone()[0]),
        "max_operation_id": conn.execute("SELECT MAX(operation_id) FROM operations").fetchone()[0],
        "fingerprint_count": int(conn.execute("SELECT COUNT(*) FROM fingerprints").fetchone()[0]),
        "decision_count": int(conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]),
        "review_item_count": int(conn.execute("SELECT COUNT(*) FROM review_items").fetchone()[0]),
        "quarantine_operation_count": quarantine,
        "undisposed_quarantine_count": quarantine - disposed,
    }


def _plan_from_connection(conn, state_db: Path, *, allow_dirty: bool) -> dict:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    blockers = []
    if version != SOURCE_SCHEMA:
        blockers.append(f"schema:{version}")
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        blockers.append(f"integrity_check:{integrity}")
    foreign_keys = conn.execute("PRAGMA foreign_key_check").fetchall()
    if foreign_keys:
        blockers.append(f"foreign_key_check:{len(foreign_keys)}")
    if version == SOURCE_SCHEMA and integrity == "ok" and not foreign_keys:
        blockers.extend(
            f"doctor:{issue.get('kind', 'unknown')}"
            + (f":{issue['detail']}" if issue.get("kind") == "schema" and issue.get("detail") else "")
            for issue in decision_store.doctor_issues(
                conn, verify_files=True, check_integrity=False, _allow_previous_schema=True,
            )
        )
    blockers.extend(
        f"actual_run:{row[0]}:{row[1]}" for row in conn.execute(
            "SELECT run_id, state FROM actual_runs WHERE state IN ('approved', 'active')"
        )
    )
    blockers.extend(
        f"operation:{row[0]}:{row[1]}" for row in conn.execute(
            "SELECT operation_id, state FROM operations WHERE state IN ('planned', 'fs_done', 'db_done')"
        )
    )
    blockers.extend(
        f"operation_group:{row[0]}:{row[1]}" for row in conn.execute(
            "SELECT group_id, state FROM operation_groups WHERE state IN ('planned', 'fs_done', 'db_done')"
        )
    )
    try:
        provenance = _source_provenance(allow_dirty=allow_dirty)
    except RuntimeError as exc:
        provenance = {"error": str(exc), "allow_dirty": bool(allow_dirty)}
        blockers.append(f"build_provenance:{exc}")
    extent = _storage_extent(conn, state_db)
    # Backup copy plus WAL growth for the additive DDL/backfill.
    required = extent["source_extent_bytes"] * 2 + extent["safety_margin_bytes"]
    free_bytes = shutil.disk_usage(state_db.parent).free
    if free_bytes < required:
        blockers.append("insufficient_free_space")
    return {
        "kind": "quarantine_pipeline_migration_plan",
        "state_db": str(state_db),
        "current_schema": version,
        "target_schema": TARGET_SCHEMA,
        **_counts(conn),
        "database_bytes": extent["database_bytes"],
        "required_free_bytes": required,
        "free_bytes": free_bytes,
        "source_integrity": integrity,
        "source_foreign_key_issues": len(foreign_keys),
        "source_provenance": provenance,
        "blockers": list(dict.fromkeys(blockers)),
        "apply_available": version == SOURCE_SCHEMA and not blockers,
    }


def build_plan(state_db: Path, *, allow_dirty: bool = False) -> dict:
    state_db = Path(state_db).expanduser().resolve()
    if not state_db.is_file():
        raise FileNotFoundError(state_db)
    # mode=ro: a planning read never checkpoints or rewrites the WAL.
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        return _plan_from_connection(conn, state_db, allow_dirty=allow_dirty)
    finally:
        conn.close()


def _validate_backup(path: Path, plan: dict) -> None:
    conn = sqlite3.connect(sqlite_file_uri(path.resolve(), "mode=ro"), uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"migration backup integrity failed: {integrity}")
        if conn.execute("PRAGMA foreign_key_check").fetchall():
            raise RuntimeError("migration backup foreign_key_check failed")
        if int(conn.execute("PRAGMA user_version").fetchone()[0]) != SOURCE_SCHEMA:
            raise RuntimeError("migration backup schema differs from source")
        counts = _counts(conn)
        mismatched = [k for k, v in counts.items() if plan.get(k) != v]
        if mismatched:
            raise RuntimeError("migration backup differs from plan: " + ", ".join(mismatched))
    finally:
        conn.close()


def _create_verified_backup(state_db: Path, partial: Path, final: Path, plan: dict) -> tuple[Path, str]:
    final.parent.mkdir(parents=True, exist_ok=True)
    if final.exists() or partial.exists():
        raise RuntimeError("pre-commit migration backup already exists")
    source = sqlite3.connect(sqlite_file_uri(state_db, "mode=ro"), uri=True, timeout=5)
    destination = sqlite3.connect(str(partial))
    try:
        source.backup(destination)
        destination.commit()
        # The copied header keeps WAL mode; a standalone backup must not grow
        # -wal/-shm sidecars that would be orphaned by the final rename.
        destination.execute("PRAGMA journal_mode = DELETE")
    finally:
        destination.close()
        source.close()
    # Leaving WAL mode can keep an empty -shm on macOS. All pages are in the
    # main file now; refuse a non-empty -wal, then drop the stale sidecars.
    wal, shm = Path(f"{partial}-wal"), Path(f"{partial}-shm")
    if wal.exists() and wal.stat().st_size:
        raise RuntimeError("migration backup still has WAL content")
    for sidecar in (wal, shm):
        try:
            sidecar.unlink()
        except FileNotFoundError:
            pass
    with partial.open("rb") as stream:
        os.fsync(stream.fileno())
    _validate_backup(partial, plan)
    _migration_failpoint("backup_fsynced")
    os.replace(partial, final)
    _fsync_directory(final.parent)
    return final, _sha256(final)


def _discard_partial_backup(journal: dict) -> None:
    """Remove only an unfinished ``.partial`` copy; finished backups are kept."""
    parent = Path(journal["backup_path"]).parent
    parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            Path(journal["backup_partial_path"] + suffix).unlink()
        except FileNotFoundError:
            continue
    _fsync_directory(parent)


def _settings(conn) -> dict:
    return {
        str(r[0]): str(r[1]) for r in conn.execute(
            "SELECT key, value FROM settings WHERE key LIKE ?", (SETTING_PREFIX + "%",)
        )
    }


def _record_marker(conn, journal: dict) -> None:
    provenance = journal["plan"]["source_provenance"]
    # Writers stay out from commit until the report is recorded, so the
    # post-commit verification sees exactly what the migration wrote.
    _upsert_setting(conn, QUARANTINE_PIPELINE_MIGRATION_GATE, "active")
    for key, value in {
        "id": journal["migration_id"],
        "status": "logical_committed",
        "source_schema": SOURCE_SCHEMA,
        "rollback_backup": journal["backup_path"],
        "rollback_sha256": journal["backup_sha256"],
        "build_commit": provenance.get("build_commit"),
        "build_dirty": provenance.get("build_dirty"),
        "script_sha256": provenance.get("migration_script_sha256"),
    }.items():
        _upsert_setting(conn, SETTING_PREFIX + key, value)
    conn.execute(
        "DELETE FROM settings WHERE key IN (?, ?)",
        (SETTING_PREFIX + "report_path", SETTING_PREFIX + "report_sha256"),
    )


def _assert_marker(conn, journal: dict, *, report_sha256: str | None = None) -> None:
    settings = _settings(conn)
    expected = {
        "id": journal["migration_id"],
        "source_schema": str(SOURCE_SCHEMA),
        "rollback_backup": journal["backup_path"],
        "rollback_sha256": journal["backup_sha256"],
    }
    mismatches = [k for k, v in expected.items() if settings.get(SETTING_PREFIX + k) != v]
    if mismatches:
        raise RuntimeError("migration journal does not match the DB marker: " + ", ".join(mismatches))
    status = settings.get(SETTING_PREFIX + "status")
    if report_sha256 is None:
        if status not in ("logical_committed", "reported"):
            raise RuntimeError("DB has no matching logical migration marker")
        return
    if (status != "reported"
            or settings.get(SETTING_PREFIX + "report_path") != journal["report_path"]
            or settings.get(SETTING_PREFIX + "report_sha256") != report_sha256):
        raise RuntimeError("DB migration report marker differs from journal")


def _mark_reported(state_db: Path, journal: dict, report_sha256: str) -> None:
    conn = decision_store.connect_state_db(state_db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        _assert_marker(conn, journal)
        _upsert_setting(conn, SETTING_PREFIX + "report_path", journal["report_path"])
        _upsert_setting(conn, SETTING_PREFIX + "report_sha256", report_sha256)
        _upsert_setting(conn, SETTING_PREFIX + "status", "reported")
        conn.execute("DELETE FROM settings WHERE key = ?", (QUARANTINE_PIPELINE_MIGRATION_GATE,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _verify_current(state_db: Path, plan: dict, backfill: dict | None) -> dict:
    conn = decision_store.connect_state_db(state_db)
    try:
        doctor = decision_store.doctor_issues(
            conn, verify_files=True, check_integrity=True, _allow_active_migration_gate=True,
        )
        if doctor:
            raise RuntimeError(f"post-migration Doctor failed: {doctor[0].get('kind', 'unknown')}")
        if conn.execute("PRAGMA foreign_key_check").fetchall():
            raise RuntimeError("post-migration foreign_key_check failed")
        counts = _counts(conn)
        changed = [
            key for key in ("operation_count", "max_operation_id", "fingerprint_count",
                            "decision_count", "review_item_count", "quarantine_operation_count")
            if counts[key] != plan[key]
        ]
        if changed:
            raise RuntimeError("existing journal rows changed during migration: " + ", ".join(changed))
        quarantine_pipeline.verify_projection(conn)
        items = int(conn.execute("SELECT COUNT(*) FROM quarantine_items").fetchone()[0])
        evidence = int(conn.execute("SELECT COUNT(*) FROM quarantine_evidence").fetchone()[0])
        if items != counts["quarantine_operation_count"]:
            raise RuntimeError("quarantine item count differs from committed quarantine operations")
        if evidence != plan["undisposed_quarantine_count"]:
            raise RuntimeError("quarantine evidence count differs from undisposed operations")
        if backfill is not None and backfill.get("item_count") != items:
            raise RuntimeError("backfill result differs from current DB")
        return {
            **counts,
            "quarantine_item_count": items,
            "quarantine_evidence_count": evidence,
            "ai_assessment_count": int(conn.execute("SELECT COUNT(*) FROM ai_assessments").fetchone()[0]),
            "doctor_issue_count": 0,
            "foreign_key_issues": 0,
        }
    finally:
        conn.close()


def _schema_version(state_db: Path) -> int:
    probe = decision_store.connect_state_db_readonly(state_db)
    try:
        return int(probe.execute("PRAGMA user_version").fetchone()[0])
    finally:
        probe.close()


def _load_report(journal: dict) -> tuple[dict, str]:
    path = Path(journal["report_path"])
    report = _read_json(path)
    if report is None:
        raise RuntimeError("reported migration result is missing")
    digest = _sha256(path)
    if journal.get("report_sha256") not in (None, digest):
        raise RuntimeError("reported migration result checksum mismatch")
    if report.get("migration_id") != journal["migration_id"] or report.get("backup_sha256") != journal["backup_sha256"]:
        raise RuntimeError("existing migration report differs from journal")
    return report, digest


def apply_migration(state_db: Path, *, house_dir: Path = HOUSE_DIR, temp_dir: Path = TEMP_DIR,
                    allow_dirty: bool = False, reapply: bool = False) -> dict:
    state_db = Path(state_db).expanduser().resolve()
    if not state_db.is_file():
        raise FileNotFoundError(state_db)
    journal_path = _journal_path(state_db)
    with mutation_lock_for_roots(house_dir, temp_dir, "quarantine-pipeline-schema-v20"):
        journal = _read_json(journal_path)
        if journal is not None:
            _validate_journal_identity(journal, state_db)
        version = _schema_version(state_db)

        if journal is not None and journal["phase"] == "reported":
            if version == TARGET_SCHEMA:
                report, digest = _load_report(journal)
                conn = decision_store.connect_state_db(state_db)
                try:
                    _assert_marker(conn, journal, report_sha256=digest)
                finally:
                    conn.close()
                return report
            if not reapply:
                raise RuntimeError(
                    "reported migration journal does not match the DB (rolled back?); "
                    "re-run with --reapply after confirming the rollback"
                )
            _archive_stale_journal(journal_path, journal)
            journal = None
        if journal is not None and version == SOURCE_SCHEMA and _phase_at_least(journal, "logical_committed"):
            if not reapply:
                raise RuntimeError(
                    "migration journal records a commit but the DB is schema 19; "
                    "pass --reapply only after confirming the rollback"
                )
            _archive_stale_journal(journal_path, journal)
            journal = None
        if journal is None and version == TARGET_SCHEMA:
            conn = decision_store.connect_state_db(state_db)
            try:
                decision_store.validate_schema(conn)
            finally:
                conn.close()
            return {"kind": "quarantine_pipeline_migration_result", "status": "already_current",
                    "state_db": str(state_db), "schema": TARGET_SCHEMA}
        if version not in (SOURCE_SCHEMA, TARGET_SCHEMA):
            raise RuntimeError(
                f"quarantine pipeline migration requires schema {SOURCE_SCHEMA}, got {version}"
            )

        if version == SOURCE_SCHEMA:
            conn = decision_store.connect_state_db(state_db)
            try:
                conn.execute("BEGIN IMMEDIATE")
                plan = _plan_from_connection(conn, state_db, allow_dirty=allow_dirty)
                if not plan["apply_available"]:
                    raise RuntimeError(
                        "quarantine pipeline migration is blocked: " + ", ".join(plan["blockers"])
                    )
                if journal is None:
                    migration_id = uuid.uuid4().hex
                    backup, report = _artifact_paths(state_db, migration_id)
                    journal = _write_journal(journal_path, {
                        "kind": "quarantine_pipeline_migration_journal",
                        "migration_id": migration_id,
                        "target_schema": TARGET_SCHEMA,
                        "state_db": str(state_db),
                        "plan": plan,
                        "backup_path": str(backup),
                        "backup_partial_path": str(backup) + ".partial",
                        "report_path": str(report),
                        "writer_epoch": 1,
                        "created_at": datetime.now(timezone.utc).isoformat(),
                    }, "preparing")
                else:
                    # The previous writer epoch ended before its journal saw a
                    # commit. The DB may still have committed and since been
                    # restored from that backup, so keep every finished
                    # backup and take a fresh one under a new epoch name.
                    _discard_partial_backup(journal)
                    journal = dict(journal)
                    previous = list(journal.get("previous_backups") or [])
                    if Path(journal["backup_path"]).is_file():
                        previous.append({"path": journal["backup_path"],
                                         "sha256": journal.get("backup_sha256"),
                                         "epoch": int(journal.get("writer_epoch", 1))})
                    for key in ("backup_sha256", "backfill", "verified"):
                        journal.pop(key, None)
                    epoch = int(journal.get("writer_epoch", 1)) + 1
                    backup, _report = _artifact_paths(state_db, journal["migration_id"], epoch)
                    journal.update(plan=plan, writer_epoch=epoch, previous_backups=previous,
                                   backup_path=str(backup), backup_partial_path=str(backup) + ".partial")
                    journal = _write_journal(journal_path, journal, "preparing", resumed_precommit=True)
                backup, backup_sha = _create_verified_backup(
                    state_db, Path(journal["backup_partial_path"]), Path(journal["backup_path"]), plan,
                )
                journal = _write_journal(journal_path, journal, "prepared", backup_sha256=backup_sha)
                if _source_provenance(allow_dirty=allow_dirty) != plan["source_provenance"]:
                    raise RuntimeError("migration source changed during the locked writer epoch")
                _migration_failpoint("before_logical_migration")
                backfill = _migrate_quarantine_pipeline_schema_connection(
                    conn, migration_id=journal["migration_id"],
                )
                if backfill["item_count"] != plan["quarantine_operation_count"] or \
                        backfill["evidence_count"] != plan["undisposed_quarantine_count"]:
                    raise RuntimeError("backfill counts differ from the plan")
                # Full schema-20 structure (including every pre-existing
                # schema-19 object) and payload storage, before commit: a
                # defect rolls back and leaves the DB at 19 without a gate.
                decision_store.validate_schema(conn, check_integrity=False, allow_active_migration_gate=True)
                validate_anchor_payload_storage(conn, verify_payloads=True)
                _record_marker(conn, journal)
                _migration_failpoint("before_commit")
                conn.commit()
                _migration_failpoint("after_commit")
                journal = _write_journal(journal_path, journal, "logical_committed", backfill=backfill)
                _migration_failpoint("logical_committed")
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()
        else:
            if journal is None:  # pragma: no cover - handled above
                raise RuntimeError("schema 20 DB without a migration journal")
            conn = decision_store.connect_state_db(state_db)
            try:
                _assert_marker(conn, journal)
            finally:
                conn.close()
            if not _phase_at_least(journal, "logical_committed"):
                journal = _write_journal(journal_path, journal, "logical_committed", recovered_after_commit=True)

        plan = journal["plan"]
        if not _phase_at_least(journal, "verified"):
            verified = _verify_current(state_db, plan, journal.get("backfill"))
            journal = _write_journal(journal_path, journal, "verified", verified=verified)
        result = {
            "kind": "quarantine_pipeline_migration_result",
            "status": "succeeded",
            "migration_id": journal["migration_id"],
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "state_db": str(state_db),
            "schema_before": SOURCE_SCHEMA,
            "schema_after": TARGET_SCHEMA,
            "backfill": journal.get("backfill"),
            "verified": journal["verified"],
            "backup_path": journal["backup_path"],
            "backup_sha256": journal["backup_sha256"],
            "source_provenance": plan["source_provenance"],
            "journal_path": str(journal_path),
            "report_path": journal["report_path"],
        }
        report_path = Path(journal["report_path"])
        if report_path.is_file():
            result, _ = _load_report(journal)
        else:
            _migration_failpoint("before_report")
            _atomic_write_json(report_path, result)
        digest = _sha256(report_path)
        _mark_reported(state_db, journal, digest)
        _write_journal(journal_path, journal, "reported", report_sha256=digest)
        return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-db", default=str(STATE_DB))
    parser.add_argument("--house", default=str(HOUSE_DIR))
    parser.add_argument("--temp", default=str(TEMP_DIR))
    parser.add_argument("--run", action="store_true", help="apply after reviewing the plan")
    parser.add_argument("--allow-dirty", action="store_true",
                        help="allow a dirty build and record its full source diff checksum")
    parser.add_argument("--reapply", action="store_true",
                        help="archive a stale journal after an explicitly confirmed rollback")
    args = parser.parse_args(argv)
    if args.run:
        result = apply_migration(Path(args.state_db), house_dir=Path(args.house),
                                 temp_dir=Path(args.temp), allow_dirty=args.allow_dirty,
                                 reapply=args.reapply)
    else:
        result = build_plan(Path(args.state_db), allow_dirty=args.allow_dirty)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
