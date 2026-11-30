#!/usr/bin/env python3
"""One-button managed Folderling entry point for the terminal control server."""

import argparse
import sqlite3
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

import decision_store
import folderling
import review_actions
from mutation_io import ensure_directory_nofollow, mutation_lock_for_roots
from project_paths import PROJECT_ROOT, STATE_DB
from state_repository import sqlite_file_uri


DEFAULT_STATE_DB = STATE_DB
FOLDERLING_BACKUP_RETENTION = decision_store.STATE_BACKUP_RETENTION


def build_parser():
    parser = argparse.ArgumentParser(
        description="backup, one-time approval, and Folderling actual run"
    )
    parser.add_argument("--src", default=folderling.DEFAULT_SRC_DIR)
    parser.add_argument("--dst", default=folderling.DEFAULT_DST_DIR)
    parser.add_argument("--state-db", default=str(DEFAULT_STATE_DB))
    return parser


def _unique_backup_path(directory, label):
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    return directory / f"{label}_{stamp}_{uuid.uuid4().hex[:8]}.sqlite3"


def _backup_unmigrated_db(db_path, output):
    ensure_directory_nofollow(output.parent)
    source = sqlite3.connect(str(db_path))
    destination = sqlite3.connect(str(output))
    try:
        source.backup(destination)
        integrity = destination.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"pre-migration backup integrity failed: {integrity}")
    finally:
        destination.close()
        source.close()
    return output


def _schema_version(db_path):
    connection = sqlite3.connect(sqlite_file_uri(Path(db_path).resolve(), "mode=ro"), uri=True)
    try:
        return connection.execute("PRAGMA user_version").fetchone()[0]
    finally:
        connection.close()


def _protected_backup_paths(conn):
    return decision_store.protected_state_backup_paths(conn)


def _prune_folderling_backups(state_db_path, backup_dir, keep_latest=FOLDERLING_BACKUP_RETENTION):
    """Compatibility wrapper for the global managed-backup retention policy."""
    conn = decision_store.connect_state_db(state_db_path)
    try:
        return decision_store.prune_state_backups(
            conn, backup_dir, keep_latest=keep_latest
        )
    finally:
        conn.close()


def _close_unfinished_approval(state_db_path, reason):
    conn = decision_store.connect_state_db(state_db_path)
    try:
        active = conn.execute(
            "SELECT run_id FROM actual_runs WHERE state = 'active' LIMIT 1"
        ).fetchone()
        if active is not None:
            decision_store.finish_actual_run(
                conn, active["run_id"], success=False, error=reason
            )
            return "failed"
        approved = conn.execute(
            "SELECT run_id FROM actual_runs WHERE state = 'approved' LIMIT 1"
        ).fetchone()
        if approved is not None:
            decision_store.disable_actual_run(conn)
            return "cancelled"
        return None
    finally:
        conn.close()


def run(
    src_dir,
    dst_dir,
    state_db_path,
    *,
    script_dir=None,
    event_callback=None,
):
    one_button_started_at = time.perf_counter()
    preflight_started_at = one_button_started_at
    state_db = Path(state_db_path)
    if not state_db.is_file():
        raise RuntimeError(f"managed state DB is missing: {state_db}")
    backup_dir = state_db.parent / "backups"
    script_dir = str(Path(script_dir or PROJECT_ROOT).resolve())
    folderling.emit_folderling_event(
        event_callback,
        "preflight_start",
        status="running",
        state_db=str(state_db.resolve()),
        source_root=str(Path(src_dir).resolve()),
        destination_root=str(Path(dst_dir).resolve()),
    )

    with mutation_lock_for_roots(dst_dir, src_dir, "folderling-one-button"):
        original_schema = _schema_version(state_db)
        pre_migration = None
        if original_schema != decision_store.SCHEMA_VERSION:
            if original_schema < 17:
                guidance = (
                    "first use a compatible staged upgrader to reach schema 17; "
                    "the payload migrator accepts only schema 17/18"
                )
            elif original_schema == 19:
                guidance = "run migrate_quarantine_pipeline.py --run first"
            else:
                guidance = "run migrate_fingerprint_payloads.py --run first"
            raise RuntimeError(
                "Folderling refuses automatic state DB migration: "
                f"current={original_schema}, expected={decision_store.SCHEMA_VERSION}; "
                + guidance
            )
        approval_started = False
        workflow_started = False
        try:
            # The verified backup below performs its own full integrity check,
            # followed by the preflight full Doctor before authorization. This
            # open only needs to prove the current/migrated schema structure.
            conn = decision_store.initialize_state_db(
                state_db,
                check_integrity=False,
            )
            try:
                ensure_directory_nofollow(backup_dir)
                # A user moves managed queue files into these inboxes outside the
                # program.  Back up first, then bind those renames to the stable
                # file IDs before doctor judges the old queue paths as missing.
                review_actions.ensure_action_directories(src_dir)
                run_backup = decision_store.backup_state_db(
                    conn, _unique_backup_path(backup_dir, "before_folderling")
                )
                claimed_actions = review_actions.claim_external_action_moves(
                    conn, src_dir
                )
                current_file_ids = tuple(
                    item["file_id"] for item in claimed_actions
                )
                ctime_refresh = (
                    decision_store.refresh_verified_managed_ctime_identities(
                        conn,
                        backup_path=run_backup,
                        house_dir=dst_dir,
                        temp_dir=src_dir,
                        current_file_ids=current_file_ids,
                    )
                )
                device_rebind = decision_store.rebind_mount_device_identities(
                    conn,
                    backup_path=run_backup,
                    house_dir=dst_dir,
                    temp_dir=src_dir,
                    current_file_ids=current_file_ids,
                )
                run_id, preflight_receipt = (
                    decision_store.issue_prevalidated_actual_run_token(
                        conn,
                        str(run_backup),
                        house_dir=dst_dir,
                        temp_dir=src_dir,
                    )
                )
                approval_started = True
            finally:
                conn.close()
            schema_message = str(pre_migration) if pre_migration else "불필요(schema current)"
            print(f"🔐 schema/doctor 준비 완료, migration 백업: {schema_message}")
            if claimed_actions:
                print(f"📥 검토 처리함 입력 {len(claimed_actions)}개 확인")
            if ctime_refresh["applied"]:
                print(
                    "🔁 SHA 검증된 metadata ctime 자동 재결합: "
                    f"파일 {ctime_refresh['file_count']}개"
                )
            if device_rebind["applied"]:
                print(
                    "🔁 재마운트 device identity 자동 재결합: "
                    f"파일 {device_rebind['file_count']}개, "
                    f"관리 폴더 {device_rebind['folder_count']}개"
                )
            print(f"🔐 일회성 actual 승인 발급: {run_id}")
            preflight_seconds = time.perf_counter() - preflight_started_at
            folderling.emit_folderling_event(
                event_callback,
                "preflight_result",
                status="succeeded",
                schema_version=decision_store.SCHEMA_VERSION,
                schema_backup=str(pre_migration) if pre_migration else None,
                run_backup=str(run_backup),
                doctor_issue_count=0,
                claimed_review_actions=len(claimed_actions),
                verified_ctime_refresh=ctime_refresh,
                device_identity_rebind=device_rebind,
                approved_run_id=run_id,
                preflight_seconds=round(preflight_seconds, 6),
            )
            process_kwargs = {"state_db_path": str(state_db)}
            if event_callback is not None:
                process_kwargs["event_callback"] = event_callback
            workflow_started = True
            result = folderling._process_items_with_lock_held(
                src_dir,
                dst_dir,
                script_dir,
                **process_kwargs,
            )
            performance_metrics = result.setdefault("performance_metrics", {})
            performance_metrics["one_button_preflight_seconds"] = round(
                preflight_seconds, 6
            )
            performance_metrics["one_button_total_seconds"] = round(
                time.perf_counter() - one_button_started_at, 6
            )
            return result
        except BaseException as exc:
            # A failure inside the workflow reports its own stage; labelling
            # it preflight_failed would move the progress back to validation.
            if not workflow_started:
                folderling.emit_folderling_event(
                    event_callback,
                    "preflight_failed",
                    status="failed",
                    error=str(exc),
                    error_type=type(exc).__name__,
                )
            if approval_started:
                if isinstance(exc, KeyboardInterrupt):
                    reason = "Folderling interrupted by SIGINT/KeyboardInterrupt"
                else:
                    reason = f"Folderling startup failed: {exc}"
                _close_unfinished_approval(state_db, reason)
            raise
        finally:
            try:
                _prune_folderling_backups(state_db, backup_dir)
            except Exception as exc:
                sys.stderr.write(f"⚠️ Folderling backup retention failed: {exc}\n")


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        result = run(args.src, args.dst, args.state_db)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"❌ Folderling 원버튼 실행 실패: {exc}", file=sys.stderr)
        return 2
    return 2 if (
        result.get("failure_count", 0)
        or result.get("unpack_cleanup_issue_count", 0)
    ) else 0


if __name__ == "__main__":
    sys.exit(main())
