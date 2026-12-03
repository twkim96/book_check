"""Independent local web server for file_check library operations."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import signal
import sqlite3
import sys
import threading
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Optional, Sequence
from urllib.parse import urlsplit

from flask import Flask, jsonify, request, send_file, send_from_directory

import decision_store
import general_book_metadata
from build_info import resolve_build_info
from library_catalog import catalog_listing, review_queue_listing
from library_appearance import (
    create_appearance_preset,
    delete_appearance_preset,
    read_appearance,
    read_appearance_presets,
    reset_appearance,
    write_appearance,
)
from library_explorer import (
    compare_files,
    file_detail,
    file_destination_candidates,
    file_listing,
    folder_detail,
    folder_listing,
    quarantine_listing,
)
from library_jobs import JobActiveError, JobNeedsReview, JobRunner, JobStore, job_summary
from library_organize import (
    apply_confirmed_title_corrections,
    apply_folder_quarantine,
    apply_file_relocate,
    apply_managed_folder_create,
    apply_managed_folder_adopt,
    apply_managed_folder_relocate,
    confirmed_title_corrections_preview,
    file_relocate_preview,
    folder_quarantine_preview,
    managed_folder_preview,
    managed_folder_adopt_preview,
    managed_folder_relocate_preview,
)
from library_management import (
    apply_purge,
    apply_quarantine,
    apply_relationship,
    apply_restore,
    cancel_relationship,
    purge_preview,
    quarantine_preview,
    relationship_preview,
    restore_preview,
)
from library_reports import (
    dedup_report_listing,
    dedup_report_path,
    export_dedup_report_text,
    read_dedup_report,
)
from library_review import (
    ReviewProviderRegistry,
    TitleCorrectionProvider,
    VolumeGroupProvider,
)
from library_services import (
    LibraryServiceRegistry,
    ServiceBlocked,
    light_doctor_state,
    memo_state_read,
)
from library_wal_recovery import WalRecovery
from library_work_management import (
    alias_preview,
    alias_retire_preview,
    apply_alias,
    apply_alias_retire,
    apply_representative,
    apply_work_merge,
    apply_work_split,
    representative_preview,
    work_detail,
    work_search,
    work_merge_preview,
    work_split_preview,
)
from mutation_io import mutation_lock_for_roots
from normalizer import should_exclude_dir, should_exclude_file
from policy_manifest import RELEASE_VERSION
from project_paths import FILE_INDEX, HOUSE_DIR, PROJECT_ROOT, STATE_DB, TEMP_DIR


SERVER_VERSION = RELEASE_VERSION


def _is_loopback_host(value: str | None) -> bool:
    host = str(value or "").strip().rstrip(".").casefold()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _request_host_name(value: str) -> str | None:
    if "@" in str(value or ""):
        return None   # ``evil@127.0.0.1`` is not a loopback Host
    try:
        return urlsplit(f"//{value}").hostname
    except ValueError:
        return None
DEFAULT_FRONTEND_DIST = PROJECT_ROOT / "library_frontend" / "dist"
DEFAULT_RUNTIME_DIR = STATE_DB.parent / "library-server"
SUPPORTED_EXTENSIONS = frozenset({".txt", ".epub", ".pdf"})

_JOB_LOG_VIEW_BYTES = 2 * 1024 * 1024

_RECONFIRMATION_MARKERS = (
    "confirmation is stale",
    "confirmation count mismatch",
    "confirmation is stale or incomplete",
    "plan sha-256 mismatch",
    "plan is not runnable",
    # "<x> plan is blocked:", "work merge is blocked:", "folder quarantine is
    # blocked:" ... all re-check a confirmed plan before any file moves.
    " is blocked",
    "changed after confirmation",
    "changed after approval",
    "changed after preview",
    "fingerprint changed",
    "source revision",
)


def _queued_mutation_handler(handler):
    """Turn queue-time state drift into a safe, visible review outcome."""
    def run(payload, progress):
        try:
            return handler(payload, progress)
        except JobNeedsReview:
            raise
        except (KeyError, FileNotFoundError) as exc:
            raise JobNeedsReview(
                "대기 중 대상 파일이나 관계 상태가 변경되었습니다. "
                "화면을 새로고침하고 계획을 다시 확인해 주세요.",
                cause=str(exc),
            ) from exc
        except ValueError as exc:
            message = str(exc)
            if "active decision not found" in message.casefold():
                raise JobNeedsReview(
                    "대기 중 기존 사람 판정 상태가 변경되었습니다. "
                    "현재 관계를 다시 확인해 주세요.",
                    cause=message,
                ) from exc
            raise
        except RuntimeError as exc:
            message = str(exc)
            lowered = message.casefold()
            if any(marker in lowered for marker in _RECONFIRMATION_MARKERS):
                raise JobNeedsReview(
                    "대기 중 승인한 계획과 현재 상태가 달라졌습니다. "
                    "파일을 변경하지 않았으며 계획 재확인이 필요합니다.",
                    cause=message,
                ) from exc
            raise
    return run


@dataclass(frozen=True)
class LibraryServerConfig:
    state_db: Path
    house_dir: Path
    temp_dir: Path
    index_path: Path
    runtime_dir: Path
    frontend_dist: Path
    project_root: Path


def _interrupted_folderling_run_id(store: JobStore, record) -> str | None:
    if record.get("job_type") != "service_folderling":
        return None
    events = store.events(str(record["job_id"]), limit=None)
    explicit_ids = set()
    if record.get("actual_run_id"):
        explicit_ids.add(str(record["actual_run_id"]))
    for event in events:
        if (
            event.get("phase") == "actual_run_started"
            and event.get("status") == "running"
            and event.get("run_id")
        ):
            explicit_ids.add(str(event["run_id"]))
        if (
            event.get("phase") == "preflight_result"
            and event.get("status") == "succeeded"
            and event.get("approved_run_id")
        ):
            explicit_ids.add(str(event["approved_run_id"]))
    if len(explicit_ids) > 1:
        if not any(
            event.get("error_code") == "ambiguous_job_evidence"
            for event in events
        ):
            store.append_event(str(record["job_id"]), {
                "phase": "interrupted_run_recovery_required",
                "status": "blocked",
                "run_ids": sorted(explicit_ids),
                "error_code": "ambiguous_job_evidence",
                "error_message": (
                    "interrupted Folderling job 내부의 explicit actual-run evidence가 "
                    "서로 달라 자동 reconciliation을 중단했습니다."
                ),
            })
        return None
    return next(iter(explicit_ids), None)


def _recover_interrupted_platform_jobs(
    store: JobStore, records
) -> int:
    """Make interrupted platform work explicitly reviewable instead of silently resumable."""
    recovered = 0
    for record in records:
        if not str(record.get("job_type") or "").startswith("service_platform_"):
            continue
        job_id = str(record["job_id"])
        resumable = record.get("job_type") in {
            "service_platform_update", "service_platform_retry"
        }
        message = (
            "플랫폼 작업이 프로세스 중단으로 종료되었습니다. "
            "다음 플랫폼 DB 업데이트가 남은 durable metadata completion pair를 재개합니다."
            if resumable else
            "플랫폼 작업이 프로세스 중단으로 종료되어 현재 결과 검토가 필요합니다."
        )
        store.update(
            job_id,
            state="needs_review",
            stage="needs_review",
            message=message,
            recovery_complete=True,
        )
        store.append_event(job_id, {
            "phase": "interrupted_platform_recovery_required",
            "status": "needs_review",
            "error_code": "platform_job_interrupted",
        })
        recovered += 1
    return recovered


def _recover_interrupted_folderling_jobs(
    config: LibraryServerConfig,
    store: JobStore,
    records,
) -> int:
    """Auto-close only interrupted Folderling runs with zero journal entries."""
    recovered = 0
    bindings = {
        str(record["job_id"]): _interrupted_folderling_run_id(store, record)
        for record in records
        if record.get("job_type") == "service_folderling"
    }
    jobs_by_run = {}
    for job_id, run_id in bindings.items():
        if run_id is not None:
            jobs_by_run.setdefault(run_id, []).append(job_id)
    duplicate_run_ids = {
        run_id for run_id, job_ids in jobs_by_run.items() if len(job_ids) > 1
    }
    for run_id in duplicate_run_ids:
        for job_id in jobs_by_run[run_id]:
            bindings[job_id] = None
            store.append_event(job_id, {
                "phase": "interrupted_run_recovery_required",
                "status": "blocked",
                "run_id": run_id,
                "error_code": "ambiguous_job_binding",
                "error_message": (
                    "둘 이상의 interrupted Folderling job이 같은 actual run을 "
                    "가리켜 자동 job reconciliation을 중단했습니다."
                ),
            })
    for record in records:
        run_id = bindings.get(str(record["job_id"]))
        if run_id is None:
            continue
        conn = decision_store.connect_state_db(config.state_db)
        try:
            run = conn.execute(
                "SELECT state, error, activation_claim FROM actual_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        finally:
            conn.close()
        if run is None:
            continue
        if run["state"] in {"finished", "failed", "cancelled"}:
            events = store.events(str(record["job_id"]), limit=None)
            summary = next(
                (
                    event for event in reversed(events)
                    if event.get("phase") == "folderling_summary"
                ),
                None,
            )
            if run["state"] == "finished":
                needs_review = summary is None or summary.get("status") != "succeeded"
                state = "needs_review" if needs_review else "succeeded"
                message = (
                    "Folderling 완료 · 검토할 결과 있음"
                    if needs_review else "Folderling 작업 완료"
                )
                error = None
            elif run["state"] == "failed":
                if summary is not None:
                    # Folderling reports partial failures and final-Doctor
                    # findings as a completed result that needs review. Match
                    # the normal JobRunner outcome instead of inventing a hard
                    # job failure after a restart.
                    state = "needs_review"
                    message = "Folderling 완료 · 검토할 결과 있음"
                    error = None
                else:
                    state = "failed"
                    message = "Folderling actual run 실패"
                    error = {
                        "code": "actual_run_failed",
                        "message": str(run["error"] or "actual run failed"),
                    }
            else:
                state = "cancelled"
                message = "Folderling actual run 취소됨"
                error = None
            result = None
            if summary is not None:
                result = {
                    key: value for key, value in summary.items()
                    if key not in {"recorded_at", "phase", "status"}
                }
            store.update(
                record["job_id"],
                state=state,
                stage=state,
                message=message,
                result=result,
                error=error,
            )
            store.append_event(record["job_id"], {
                "phase": "interrupted_run_terminal_reconciled",
                "status": state,
                "run_id": run_id,
                "actual_run_state": run["state"],
            })
            recovered += 1
            continue
        try:
            with mutation_lock_for_roots(
                config.house_dir,
                config.temp_dir,
                "library-server-interrupted-folderling-cleanup",
            ):
                conn = decision_store.connect_state_db(config.state_db)
                try:
                    if run["state"] == "approved":
                        closer = (
                            decision_store.close_interrupted_claimed_approved_run
                            if run["activation_claim"] is not None
                            else decision_store.close_interrupted_approved_run
                        )
                        result = closer(
                            conn,
                            run_id,
                            house_dir=config.house_dir,
                            temp_dir=config.temp_dir,
                        )
                    else:
                        result = decision_store.close_interrupted_pre_mutation_run(
                            conn,
                            run_id,
                            house_dir=config.house_dir,
                            temp_dir=config.temp_dir,
                        )
                finally:
                    conn.close()
        except Exception as exc:  # keep mutation-time interruptions manual
            store.append_log(
                record["job_id"],
                f"automatic interrupted-run cleanup deferred: {exc}",
            )
            store.append_event(record["job_id"], {
                "phase": "interrupted_run_recovery_required",
                "status": "blocked",
                "run_id": run_id,
                "error_code": type(exc).__name__,
                "error_message": str(exc),
            })
            continue
        approved_cleanup = result.get("state") == "cancelled"
        store.update(
            record["job_id"],
            recovery_complete=True,
            message=(
                "서버 재시작으로 중단 · 승인 상태 자동 정리 완료"
                if approved_cleanup
                else "서버 재시작으로 중단 · 파일 이동 전 상태 자동 정리 완료"
            ),
            error={
                "code": (
                    "server_restarted_before_activation"
                    if approved_cleanup else "server_restarted_before_mutation"
                ),
                "message": (
                    "실행 활성화 전 승인 상태를 자동 정리했습니다. 다시 실행할 수 있습니다."
                    if approved_cleanup
                    else "파일 이동 전 중단 상태를 자동 정리했습니다. 다시 실행할 수 있습니다."
                ),
            },
        )
        store.append_log(
            record["job_id"],
            f"interrupted pre-mutation actual run closed: {run_id}",
        )
        store.append_event(record["job_id"], {
            "phase": "interrupted_run_recovered",
            "status": "succeeded",
            **result,
        })
        recovered += 1

    bound_run_ids = {run_id for run_id in bindings.values() if run_id is not None}
    if not config.state_db.is_file():
        return recovered
    conn = decision_store.connect_state_db_readonly(config.state_db)
    try:
        orphan_rows = conn.execute(
            """
            SELECT run_id, state, activation_claim FROM actual_runs
            WHERE state IN ('approved', 'active')
              AND house_root = ? AND temp_root = ?
            ORDER BY approved_at
            """,
            (
                decision_store.canonicalize_real_path(config.house_dir),
                decision_store.canonicalize_real_path(config.temp_dir),
            ),
        ).fetchall()
    finally:
        conn.close()
    orphan_rows = [
        row for row in orphan_rows if str(row["run_id"]) not in bound_run_ids
    ]
    if len(orphan_rows) == 1:
        orphan = orphan_rows[0]
        try:
            with mutation_lock_for_roots(
                config.house_dir,
                config.temp_dir,
                "library-server-orphan-folderling-cleanup",
            ):
                conn = decision_store.connect_state_db(config.state_db)
                try:
                    if orphan["state"] == "approved":
                        closer = (
                            decision_store.close_interrupted_claimed_approved_run
                            if orphan["activation_claim"] is not None
                            else decision_store.close_interrupted_approved_run
                        )
                        closer(
                            conn,
                            str(orphan["run_id"]),
                            house_dir=config.house_dir,
                            temp_dir=config.temp_dir,
                        )
                    else:
                        decision_store.close_interrupted_pre_mutation_run(
                            conn,
                            str(orphan["run_id"]),
                            house_dir=config.house_dir,
                            temp_dir=config.temp_dir,
                        )
                finally:
                    conn.close()
        except Exception:
            # A busy root lock or mutation evidence deliberately leaves the run
            # non-terminal so the next server startup can retry/review it.
            pass
        else:
            recovered += 1
    return recovered


def _ensure_server_schema(config: LibraryServerConfig) -> Path | None:
    """Refuse one-time payload migrations from routine server startup."""
    if not config.state_db.is_file():
        return None
    probe = sqlite3.connect(str(config.state_db))
    try:
        probe.execute("PRAGMA query_only = ON")
        version = int(probe.execute("PRAGMA user_version").fetchone()[0])
        pending = None
        if version == decision_store.SCHEMA_VERSION:
            pending = decision_store.pending_migration_gate(probe)
    finally:
        probe.close()
    if version == decision_store.SCHEMA_VERSION:
        if pending is not None:
            name, state, command = pending
            raise RuntimeError(
                f"{name} migration is incomplete "
                f"(gate={state!r}); resume "
                f"{command} before starting the server"
            )
        return None
    if version < 17:
        guidance = (
            "first use a compatible staged upgrader to reach schema 17; "
            "migrate_fingerprint_payloads.py accepts only schema 17/18"
        )
    elif version == 19:
        guidance = "stop writers and run migrate_quarantine_pipeline.py --run"
    else:
        guidance = "stop writers and run migrate_fingerprint_payloads.py --run"
    raise RuntimeError(
        "state DB schema migration required: "
        f"current={version}, expected={decision_store.SCHEMA_VERSION}; "
        + guidance
    )


def _open_state_db_readonly_keeper(state_db: Path):
    """Keep one query-only normal connection alive to own WAL sidecars.

    Some macOS Python SQLite builds cannot be the first ``mode=ro`` opener of a
    WAL database after the last normal connection removed ``-wal``/``-shm``.
    A read-only keeper does not reliably retain those files on macOS.  Keep the
    normal opener itself alive with ``PRAGMA query_only`` so request-scoped
    ``mode=ro`` connections remain reliable without granting this keeper writes.
    """
    keeper = decision_store.connect_state_db(state_db, check_same_thread=False)
    keeper.execute("PRAGMA query_only = ON")
    keeper.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
    return keeper


def _count_supported(root: Path, *, intake_only: bool = False) -> int:
    if not root.is_dir():
        return 0
    count = 0
    for current, directories, filenames in os.walk(root, followlinks=False):
        if intake_only:
            directories[:] = [
                name
                for name in directories
                if not should_exclude_dir(name)
                and not (Path(current) / name).is_symlink()
            ]
        for filename in filenames:
            path = Path(current) / filename
            if intake_only and should_exclude_file(filename):
                continue
            if (
                path.is_file()
                and not path.is_symlink()
                and path.suffix.lower() in SUPPORTED_EXTENSIONS
            ):
                count += 1
    return count


# index path -> ((inode, size, mtime_ns), counts): the index is several MB
# and only changes when a scan rewrites it.
_INDEX_COUNTS_CACHE: dict[str, tuple[tuple[int, int, int], dict]] = {}


def _index_counts(index_path: Path) -> dict:
    try:
        stat = index_path.stat()
    except OSError:
        stat = None
    if stat is None or not index_path.is_file():
        return {"exists": False, "files": 0, "directories": 0, "generated_at": None}
    key = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
    cached = _INDEX_COUNTS_CACHE.get(str(index_path))
    if cached and cached[0] == key:
        return dict(cached[1])
    counts = _read_index_counts(index_path)
    if not counts.get("invalid"):
        _INDEX_COUNTS_CACHE[str(index_path)] = (key, counts)
    return dict(counts)


def _read_index_counts(index_path: Path) -> dict:
    try:
        payload = json.loads(index_path.read_text(encoding="utf-8"))
        entries = payload.get("entries") or []
        return {
            "exists": True,
            "files": sum(item.get("type") == "file" for item in entries),
            "directories": sum(item.get("type") == "dir" for item in entries),
            "generated_at": payload.get("generated_at"),
            "normalizer_version": payload.get("normalizer_version"),
        }
    except (OSError, ValueError, TypeError):
        return {"exists": True, "files": 0, "directories": 0, "invalid": True}


def _dashboard_counts(state_db: Path) -> dict:
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        active_by_source = {
            row["source"]: row["count"]
            for row in conn.execute(
                "SELECT source, COUNT(*) AS count FROM files "
                "WHERE active = 1 GROUP BY source"
            )
        }
        catalog_titles = conn.execute("SELECT COUNT(*) FROM catalog_titles").fetchone()[0]
        from review_routing import assessed_review_route
        # An open relation nobody settled waits for the AI (stage 2); only one
        # the AI itself sent to a person is a human check.
        ai_pending_reviews = human_check_reviews = 0
        for row in conn.execute(
            "SELECT * FROM review_items WHERE state IN ('pending', 'deferred')"
        ).fetchall():
            route = assessed_review_route(conn, row)
            if route is None:
                ai_pending_reviews += 1
            elif route == "human":
                human_check_reviews += 1
        pending_reviews = ai_pending_reviews + human_check_reviews
        # Schema 20 quarantine items waiting for a person live outside
        # review_items; count them so the dashboard does not read zero.
        quarantine_human_review = 0
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'quarantine_items'"
        ).fetchone():
            quarantine_human_review = conn.execute(
                "SELECT COUNT(*) FROM quarantine_items WHERE state IN ('human_review', 'blocked')"
            ).fetchone()[0]
        no_ok_titles = conn.execute(
            """
            SELECT COUNT(DISTINCT fa.core_title)
            FROM files AS f JOIN file_analysis AS fa ON fa.file_id = f.file_id
            WHERE f.active = 1 AND f.source = 'house'
              AND NOT EXISTS (
                SELECT 1 FROM catalog_platform_stats AS cps
                WHERE cps.title_key = fa.core_title AND cps.status = 'ok'
              )
            """
        ).fetchone()[0]
    finally:
        conn.close()
    return {
        "active_by_source": active_by_source,
        "catalog_titles": catalog_titles,
        "pending_reviews": pending_reviews,
        "ai_pending_reviews": ai_pending_reviews,
        "human_check_reviews": human_check_reviews,
        "quarantine_human_review": quarantine_human_review,
        "no_ok_titles": no_ok_titles,
    }


def dashboard_snapshot(config: LibraryServerConfig, runner: JobRunner) -> dict:
    counts = memo_state_read(
        "dashboard_counts", config.state_db, lambda: _dashboard_counts(config.state_db)
    )
    active_by_source = counts["active_by_source"]
    catalog_titles = counts["catalog_titles"]
    pending_reviews = counts["pending_reviews"]
    ai_pending_reviews = counts["ai_pending_reviews"]
    human_check_reviews = counts["human_check_reviews"]
    quarantine_human_review = counts["quarantine_human_review"]
    no_ok_titles = counts["no_ok_titles"]
    # The dashboard is informational.  Keep its status check DB-only and
    # leave the expensive full integrity + 16k-file identity Doctor to the
    # actual mutation preflight, where it remains fail-closed.  The services
    # page shares this light Doctor (they load together).
    doctor = light_doctor_state(config.state_db)
    issues = doctor["issues"]
    supported_house = doctor["supported_house_files"]
    integrity = "deferred"
    warning_dir = config.temp_dir / "trash_bin" / "warning"
    folderling_pending = _count_supported(config.temp_dir, intake_only=True)
    warning_files = _count_supported(warning_dir)
    jobs = runner.list(limit=10)
    next_actions = []
    if issues:
        next_actions.append({
            "code": "doctor",
            "label": f"Doctor 문제 {len(issues)}건 확인",
            "detail": str(issues[0]),
            "href": "/services/folderling",
            "severity": "error",
        })
    if folderling_pending:
        next_actions.append({
            "code": "folderling",
            "label": f"입고 대기 {folderling_pending:,}개",
            "detail": "Folderling 사전 검사 후 실제 입고할 수 있습니다.",
            "href": "/services/folderling",
            "severity": "action",
        })
    if ai_pending_reviews:
        next_actions.append({
            "code": "review_queue",
            "label": f"AI 검토 대기 {ai_pending_reviews:,}건",
            "detail": "입고 보류·warning·서재 관계입니다. AI에게 2단계 정리를 요청하면 판정 목록을 한 번 승인받아 처리합니다.",
            "href": "/review/queue?audience=ai_followup",
            "severity": "action",
        })
    if human_check_reviews:
        next_actions.append({
            "code": "review_human_check",
            "label": f"검토 사람 확인 {human_check_reviews:,}건",
            "detail": "AI가 판정할 수 없어 사람에게 넘긴 관계입니다.",
            "href": "/review/queue?audience=human",
            "severity": "warning",
        })
    if quarantine_human_review:
        next_actions.append({
            "code": "quarantine_human_review",
            "label": f"격리 정리 사람 확인 {quarantine_human_review:,}건",
            "detail": "격리 정리 파이프라인이 사람 확인(human_review·blocked)으로 남긴 항목입니다. 격리 보관함에서 파일을 확인하고 운영 가이드의 격리 정리 절차로 처리합니다.",
            "href": "/catalog?tab=quarantine",
            "severity": "warning",
        })
    if no_ok_titles:
        next_actions.append({
            "code": "metadata",
            "label": f"메타데이터 미확인 작품 {no_ok_titles:,}개",
            "detail": "카탈로그에서 원본 제목과 플랫폼 상태를 확인할 수 있습니다.",
            "href": "/catalog?status=missing",
            "severity": "info",
        })
    latest_failed = next(
        (job for job in jobs if job.get("state") in {"failed", "interrupted"}),
        None,
    )
    if latest_failed is not None:
        next_actions.append({
            "code": "failed_job",
            "label": "최근 실패 작업 확인",
            "detail": str(latest_failed.get("message") or latest_failed["job_id"]),
            "href": f"/jobs/{latest_failed['job_id']}",
            "severity": "error",
        })
    return {
        "version": SERVER_VERSION,
        **resolve_build_info(str(config.project_root)),
        "database": {
            "path": str(config.state_db),
            "integrity": integrity,
            "doctor_scope": "operational",
            "doctor_ok": not issues,
            "doctor_issue_count": len(issues),
            "doctor_first_issue": issues[0] if issues else None,
            "active_by_source": active_by_source,
            "supported_house_files": supported_house,
            "catalog_titles": catalog_titles,
            "titles_without_ok_metadata": no_ok_titles,
            "pending_reviews": pending_reviews,
            "ai_pending_reviews": ai_pending_reviews,
            "human_check_reviews": human_check_reviews,
            "quarantine_human_review": quarantine_human_review,
        },
        "filesystem": {
            "folderling_pending": folderling_pending,
            "warning_files": warning_files,
            "index": _index_counts(config.index_path),
        },
        "next_actions": next_actions,
        "jobs": [job_summary(job) for job in jobs],
    }


def _json_body() -> dict:
    if not request.is_json:
        raise ValueError("application/json 요청만 허용됩니다")
    value = request.get_json(silent=False)
    if not isinstance(value, dict):
        raise ValueError("JSON object가 필요합니다")
    return value


def create_app(
    *,
    state_db: Path = STATE_DB,
    house_dir: Path = HOUSE_DIR,
    temp_dir: Path = TEMP_DIR,
    index_path: Path = FILE_INDEX,
    runtime_dir: Path = DEFAULT_RUNTIME_DIR,
    frontend_dist: Path = DEFAULT_FRONTEND_DIST,
    project_root: Path = PROJECT_ROOT,
) -> Flask:
    config = LibraryServerConfig(
        state_db=Path(state_db).expanduser().resolve(),
        house_dir=Path(house_dir).expanduser().resolve(),
        temp_dir=Path(temp_dir).expanduser().resolve(),
        index_path=Path(index_path).expanduser().resolve(),
        runtime_dir=Path(runtime_dir).expanduser().resolve(),
        frontend_dist=Path(frontend_dist).expanduser().resolve(),
        project_root=Path(project_root).expanduser().resolve(),
    )
    build_info = resolve_build_info(str(config.project_root))
    _ensure_server_schema(config)
    store = JobStore(config.runtime_dir)
    store.mark_interrupted_records()
    _recover_interrupted_folderling_jobs(
        config,
        store,
        store.interrupted_records(job_type="service_folderling"),
    )
    _recover_interrupted_platform_jobs(store, store.interrupted_records())
    readonly_keeper = (
        _open_state_db_readonly_keeper(config.state_db)
        if config.state_db.is_file() else None
    )
    wal_recovery = WalRecovery(config.state_db, readonly_keeper, store, config.house_dir, config.temp_dir)
    runner = JobRunner(store)
    registry = ReviewProviderRegistry()
    title_provider = TitleCorrectionProvider(
        state_db=config.state_db,
        house_dir=config.house_dir,
        temp_dir=config.temp_dir,
        index_path=config.index_path,
    )
    volume_provider = VolumeGroupProvider(
        state_db=config.state_db,
        house_dir=config.house_dir,
        temp_dir=config.temp_dir,
        index_path=config.index_path,
    )
    registry.register(title_provider)
    registry.register(volume_provider)

    def apply_title_job(payload, progress):
        return title_provider.apply_plan(
            payload["changes"],
            confirm_count=payload["confirm_count"],
            confirm_plan_sha256=payload["confirm_plan_sha256"],
            progress=lambda current, total, name: progress(
                current, total, f"제목 교정 {current:,}/{total:,}: {name}"
            ),
        )

    runner.register("title_requeue", _queued_mutation_handler(apply_title_job))

    def apply_volume_job(payload, progress):
        return volume_provider.apply_plan(
            payload,
            confirm_count=payload["confirm_count"],
            confirm_plan_sha256=payload["confirm_plan_sha256"],
            progress=lambda current, total, name: progress(
                current, total, f"분권 묶기 {current:,}/{total:,}: {name}"
            ),
        )

    runner.register("volume_group_merge", _queued_mutation_handler(apply_volume_job))

    def apply_relationship_job(payload, progress):
        progress(0, 1, "두 파일 관계 재확인")
        result = apply_relationship(
            config.state_db,
            house_dir=config.house_dir,
            temp_dir=config.temp_dir,
            left_file_id=payload["left_file_id"],
            right_file_id=payload["right_file_id"],
            verdict=payload["verdict"],
            variant_kind=payload["variant_kind"],
            note=payload.get("note", ""),
            confirm_count=payload["confirm_count"],
            confirm_plan_sha256=payload["confirm_plan_sha256"],
        )
        progress(1, 1, "두 파일 관계 저장 완료")
        return result

    def cancel_relationship_job(payload, progress):
        progress(0, 1, "기존 사람 판정 재확인")
        result = cancel_relationship(
            config.state_db,
            house_dir=config.house_dir,
            temp_dir=config.temp_dir,
            decision_id=payload["decision_id"],
        )
        progress(1, 1, "사람 판정 취소 완료")
        return result

    def apply_quarantine_job(payload, progress):
        return apply_quarantine(
            config.state_db, house_dir=config.house_dir, temp_dir=config.temp_dir,
            index_path=config.index_path, source_file_id=payload["source_file_id"],
            keep_file_id=payload.get("keep_file_id"),
            confirm_count=payload["confirm_count"],
            confirm_plan_sha256=payload["confirm_plan_sha256"],
            progress=lambda current, total, name: progress(
                current, total, f"사용자 승인 격리 {current:,}/{total:,}: {name}"
            ),
        )

    def apply_restore_job(payload, progress):
        return apply_restore(
            config.state_db, house_dir=config.house_dir, temp_dir=config.temp_dir,
            index_path=config.index_path, operation_id=payload["operation_id"],
            reference_file_id=payload.get("reference_file_id"), verdict=payload["verdict"],
            note=payload.get("note", ""), destination_rel=payload.get("destination_rel"),
            confirm_count=payload["confirm_count"],
            confirm_plan_sha256=payload["confirm_plan_sha256"],
            progress=lambda current, total, name: progress(
                current, total, f"격리 복원 {current:,}/{total:,}: {name}"
            ),
        )

    def apply_purge_job(payload, progress):
        return apply_purge(
            config.state_db, house_dir=config.house_dir, temp_dir=config.temp_dir,
            operation_ids=payload["operation_ids"], confirm_count=payload["confirm_count"],
            confirm_plan_sha256=payload["confirm_plan_sha256"],
            progress=lambda current, total, name: progress(
                current, total, f"격리 영구 삭제 {current:,}/{total:,}: {name}"
            ),
        )

    def apply_file_relocate_job(payload, progress):
        return apply_file_relocate(
            config.state_db,
            house_dir=config.house_dir,
            temp_dir=config.temp_dir,
            index_path=config.index_path,
            file_id=payload["file_id"],
            target_directory=payload["target_directory"],
            new_name=payload.get("new_name"),
            confirmed_title=payload.get("confirmed_title"),
            confirmed_author=payload.get("confirmed_author"),
            confirm_count=payload["confirm_count"],
            confirm_plan_sha256=payload["confirm_plan_sha256"],
            progress=lambda current, total, name: progress(
                current, total, f"파일 정리 {current:,}/{total:,}: {name}"
            ),
        )

    def apply_confirmed_title_corrections_job(payload, progress):
        return apply_confirmed_title_corrections(
            config.state_db, house_dir=config.house_dir, temp_dir=config.temp_dir,
            index_path=config.index_path, changes=payload["changes"],
            confirm_count=payload["confirm_count"],
            confirm_plan_sha256=payload["confirm_plan_sha256"],
            progress=lambda current, total, name: progress(
                current, total, f"제목 교정 {current:,}/{total:,}: {name}"
            ),
        )

    def apply_managed_folder_create_job(payload, progress):
        return apply_managed_folder_create(
            config.state_db,
            house_dir=config.house_dir,
            temp_dir=config.temp_dir,
            work_bucket_id=payload["work_bucket_id"],
            parent_directory=payload["parent_directory"],
            folder_name=payload["folder_name"],
            role=payload["role"],
            confirm_count=payload["confirm_count"],
            confirm_plan_sha256=payload["confirm_plan_sha256"],
            progress=lambda current, total, name: progress(
                current, total, f"관리 폴더 생성 {current:,}/{total:,}: {name}"
            ),
        )

    def apply_managed_folder_relocate_job(payload, progress):
        return apply_managed_folder_relocate(
            config.state_db,
            house_dir=config.house_dir,
            temp_dir=config.temp_dir,
            index_path=config.index_path,
            folder_id=payload["folder_id"],
            target_parent=payload["target_parent"],
            new_name=payload.get("new_name"),
            confirm_count=payload["confirm_count"],
            confirm_plan_sha256=payload["confirm_plan_sha256"],
            progress=lambda current, total, name: progress(
                current, total, f"관리 폴더 정리 {current:,}/{total:,}: {name}"
            ),
        )

    def apply_managed_folder_adopt_job(payload, progress):
        return apply_managed_folder_adopt(
            config.state_db,
            house_dir=config.house_dir,
            temp_dir=config.temp_dir,
            folder_path=payload["folder_path"],
            work_bucket_id=payload["work_bucket_id"],
            role=payload["role"],
            confirm_count=payload["confirm_count"],
            confirm_plan_sha256=payload["confirm_plan_sha256"],
            progress=lambda current, total, name: progress(
                current, total, f"기존 폴더 관리 등록 {current:,}/{total:,}: {name}"
            ),
        )

    def apply_folder_quarantine_job(payload, progress):
        return apply_folder_quarantine(
            config.state_db, house_dir=config.house_dir, temp_dir=config.temp_dir,
            index_path=config.index_path, folder_path=payload["folder_path"],
            confirm_count=payload["confirm_count"],
            confirm_plan_sha256=payload["confirm_plan_sha256"],
            progress=lambda current, total, name: progress(
                current, total, f"폴더 전체 격리 {current:,}/{total:,}: {name}"
            ),
        )

    def apply_work_merge_job(payload, progress):
        progress(0, 1, "작품 병합 관계 확인")
        result = apply_work_merge(
            config.state_db,
            house_dir=config.house_dir,
            temp_dir=config.temp_dir,
            source_work_id=payload["source_work_id"],
            target_work_id=payload["target_work_id"],
            confirm_count=payload["confirm_count"],
            confirm_plan_sha256=payload["confirm_plan_sha256"],
        )
        progress(1, 1, "작품 병합 완료")
        return result

    def apply_work_split_job(payload, progress):
        progress(0, 1, "작품 분리 관계 확인")
        result = apply_work_split(
            config.state_db,
            house_dir=config.house_dir,
            temp_dir=config.temp_dir,
            source_work_id=payload["source_work_id"],
            variant_ids=payload["variant_ids"],
            display_title=payload["display_title"],
            folder_ids=payload.get("folder_ids", []),
            alias_ids=payload.get("alias_ids", []),
            confirm_count=payload["confirm_count"],
            confirm_plan_sha256=payload["confirm_plan_sha256"],
        )
        progress(1, 1, "작품 분리 완료")
        return result

    def apply_work_alias_job(payload, progress):
        progress(0, 1, "작품 별칭 확인")
        result = apply_alias(
            config.state_db,
            house_dir=config.house_dir,
            temp_dir=config.temp_dir,
            alias_kind=payload["alias_kind"],
            alias_value=payload["alias_value"],
            work_bucket_id=payload["work_bucket_id"],
            preferred_folder_id=payload.get("preferred_folder_id"),
            replace_alias_id=payload.get("replace_alias_id"),
            confirm_count=payload["confirm_count"],
            confirm_plan_sha256=payload["confirm_plan_sha256"],
        )
        progress(1, 1, "작품 별칭 저장 완료")
        return result

    def apply_work_alias_retire_job(payload, progress):
        progress(0, 1, "작품 별칭 해제 확인")
        result = apply_alias_retire(
            config.state_db,
            house_dir=config.house_dir,
            temp_dir=config.temp_dir,
            alias_id=payload["alias_id"],
            confirm_count=payload["confirm_count"],
            confirm_plan_sha256=payload["confirm_plan_sha256"],
        )
        progress(1, 1, "작품 별칭 해제 완료")
        return result

    def apply_representative_job(payload, progress):
        progress(0, 1, "대표 파일 확인")
        result = apply_representative(
            config.state_db,
            house_dir=config.house_dir,
            temp_dir=config.temp_dir,
            variant_id=payload["variant_id"],
            file_id=payload["file_id"],
            confirm_count=payload["confirm_count"],
            confirm_plan_sha256=payload["confirm_plan_sha256"],
        )
        progress(1, 1, "대표 파일 변경 완료")
        return result

    mutation_handlers = {
        "management_relationship": apply_relationship_job,
        "management_relationship_cancel": cancel_relationship_job,
        "management_quarantine": apply_quarantine_job,
        "management_restore": apply_restore_job,
        "management_purge": apply_purge_job,
        "management_file_relocate": apply_file_relocate_job,
        "management_confirmed_title_corrections": apply_confirmed_title_corrections_job,
        "management_folder_create": apply_managed_folder_create_job,
        "management_folder_relocate": apply_managed_folder_relocate_job,
        "management_folder_adopt": apply_managed_folder_adopt_job,
        "management_folder_quarantine": apply_folder_quarantine_job,
        "management_work_merge": apply_work_merge_job,
        "management_work_split": apply_work_split_job,
        "management_work_alias": apply_work_alias_job,
        "management_work_alias_retire": apply_work_alias_retire_job,
        "management_representative": apply_representative_job,
    }
    for job_type, handler in mutation_handlers.items():
        runner.register(job_type, _queued_mutation_handler(handler))

    services = LibraryServiceRegistry(
        state_db=config.state_db,
        house_dir=config.house_dir,
        temp_dir=config.temp_dir,
        index_path=config.index_path,
        project_root=config.project_root,
        runner=runner,
    )

    app = Flask(__name__)
    app.config["library_server_config"] = config
    app.extensions["library_state_db_readonly_keeper"] = readonly_keeper
    app.extensions["library_wal_recovery"] = wal_recovery
    app.extensions["library_review_registry"] = registry
    app.extensions["library_volume_provider"] = volume_provider
    app.extensions["library_job_runner"] = runner
    app.extensions["library_service_registry"] = services
    appearance_path = config.runtime_dir / "appearance.json"
    appearance_presets_path = config.runtime_dir / "appearance-presets.json"

    @app.before_request
    def local_api_guard():
        is_api = request.path.startswith("/api/")
        # /health reports local paths and DB errors: same loopback boundary.
        if not is_api and request.path != "/health":
            return None
        host_name = _request_host_name(request.host)
        if not _is_loopback_host(host_name):
            return jsonify({
                "ok": False,
                "error": {
                    "code": "local_access_required",
                    "message": "도서 관리 API는 로컬 주소에서만 사용할 수 있습니다.",
                },
            }), 403
        origin = request.headers.get("Origin")
        if origin:
            parsed = urlsplit(origin)
            if (
                parsed.scheme not in {"http", "https"}
                or not _is_loopback_host(parsed.hostname)
                or parsed.netloc.casefold() != request.host.casefold()
            ):
                return jsonify({
                    "ok": False,
                    "error": {
                        "code": "origin_rejected",
                        "message": "다른 Origin에서는 도서 관리 API를 호출할 수 없습니다.",
                    },
                }), 403
        elif request.method not in {"GET", "HEAD", "OPTIONS"} and request.headers.get(
            "Sec-Fetch-Site", "same-origin"
        ) not in {"same-origin", "none"}:
            # A browser request without Origin is still refused when the
            # browser says it came from another site.
            return jsonify({
                "ok": False,
                "error": {
                    "code": "origin_rejected",
                    "message": "다른 Origin에서는 도서 관리 API를 호출할 수 없습니다.",
                },
            }), 403
        if not is_api:
            return None
        # The job store is separate from SQLite and remains available to drain
        # or inspect work while requests against the database are suspended.
        if request.path != "/api/jobs" and not request.path.startswith("/api/jobs/"):
            incident = wal_recovery.status()
            if incident:
                return jsonify({"ok": False, "error": {
                    "code": incident["code"],
                    "message": "DB 연결 장애가 발생했습니다. 화면 상단에서 복구 상태를 확인하세요.",
                }}), 503
        return None

    @app.after_request
    def response_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if request.path.startswith("/api/") or request.path == "/health":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(KeyError)
    def handle_missing(exc):
        return jsonify({"ok": False, "error": {"code": "not_found", "message": str(exc)}}), 404

    @app.errorhandler(FileNotFoundError)
    def handle_missing_file(exc):
        return jsonify(
            {"ok": False, "error": {"code": "missing_resource", "message": str(exc)}}
        ), 503

    @app.errorhandler(ValueError)
    def handle_value(exc):
        return jsonify({"ok": False, "error": {"code": "invalid_request", "message": str(exc)}}), 400

    @app.errorhandler(RuntimeError)
    def handle_runtime(exc):
        return jsonify({"ok": False, "error": {"code": "operation_blocked", "message": str(exc)}}), 409

    @app.errorhandler(sqlite3.Error)
    def handle_sqlite(exc):
        return jsonify({"ok": False, "error": {"code": "database_error", "message": str(exc)}}), 500

    @app.errorhandler(JobActiveError)
    def handle_active_job(exc):
        return jsonify({
            "ok": False,
            "error": {
                "code": "job_active",
                "message": "다른 변경 작업이 실행 중입니다.",
            },
            "data": {"active_job_id": exc.job_id},
        }), 409

    @app.get("/health")
    def health():
        incident = wal_recovery.status()
        if incident:
            return jsonify({
                "ok": False, "version": SERVER_VERSION, **build_info,
                "state_db": str(config.state_db), "database": "unavailable",
                "recovery": incident,
            }), 503
        if not config.state_db.is_file():
            return jsonify({
                "ok": False,
                "version": SERVER_VERSION,
                **build_info,
                "state_db": str(config.state_db),
                "database": "missing",
            }), 503
        try:
            conn = decision_store.connect_state_db_readonly(config.state_db)
            try:
                conn.execute("SELECT 1").fetchone()
                schema_version = int(
                    conn.execute("PRAGMA user_version").fetchone()[0]
                )
                pending = decision_store.pending_migration_gate(conn)
                migration_state = pending[1] if pending else None
            finally:
                conn.close()
        except sqlite3.Error as exc:
            return jsonify({
                "ok": False,
                "version": SERVER_VERSION,
                **build_info,
                "state_db": str(config.state_db),
                "database": "unavailable",
                "error": str(exc),
            }), 503
        if migration_state is not None:
            return jsonify(
                {
                    "ok": False,
                    "version": SERVER_VERSION,
                    **build_info,
                    "state_db": str(config.state_db),
                    "database": "maintenance",
                    "schema": schema_version,
                    "migration_state": migration_state,
                }
            ), 503
        return jsonify(
            {
                "ok": True,
                "version": SERVER_VERSION,
                **build_info,
                "state_db": str(config.state_db),
                "database": "ok",
                "schema": schema_version,
                "migration_state": "complete",
            }
        )

    @app.get("/api/dashboard")
    def dashboard():
        return jsonify({"ok": True, "data": dashboard_snapshot(config, runner)})

    @app.get("/api/explorer/files")
    def explorer_files():
        return jsonify({"ok": True, "data": file_listing(
            config.state_db,
            search=request.args.get("search", ""),
            source=request.args.get("source", "active"),
            extension=request.args.get("extension", "all"),
            sort=request.args.get("sort", "name"),
            direction=request.args.get("direction", "asc"),
            limit=request.args.get("limit", 50, type=int),
            cursor=request.args.get("cursor") or None,
        )})

    @app.get("/api/explorer/files/<file_id>")
    def explorer_file(file_id):
        return jsonify({"ok": True, "data": file_detail(config.state_db, file_id)})

    @app.get("/api/explorer/files/<file_id>/destinations")
    def explorer_file_destinations(file_id):
        return jsonify({"ok": True, "data": file_destination_candidates(
            config.state_db, config.house_dir, file_id,
            search=request.args.get("search", ""),
            limit=request.args.get("limit", 24, type=int),
        )})

    @app.get("/api/explorer/compare")
    def explorer_compare():
        return jsonify({"ok": True, "data": compare_files(
            config.state_db,
            request.args.get("left", ""),
            request.args.get("right", ""),
        )})

    @app.get("/api/explorer/folders")
    def explorer_folders():
        return jsonify({"ok": True, "data": folder_listing(
            config.state_db,
            config.house_dir,
            search=request.args.get("search", ""),
            state=request.args.get("state", "all"),
            sort=request.args.get("sort", "name"),
            direction=request.args.get("direction", "asc"),
            limit=request.args.get("limit", 50, type=int),
            cursor=request.args.get("cursor") or None,
            refresh=request.args.get("refresh") == "1",
        )})

    @app.get("/api/explorer/folders/detail")
    def explorer_folder_detail():
        folder_path = request.args.get("path", "")
        if not folder_path:
            raise ValueError("path is required")
        return jsonify({"ok": True, "data": folder_detail(
            config.state_db, config.house_dir, folder_path
        )})

    @app.get("/api/explorer/quarantine")
    def explorer_quarantine():
        return jsonify({"ok": True, "data": quarantine_listing(
            config.state_db,
            config.temp_dir,
            search=request.args.get("search", ""),
            state=request.args.get("state", "present"),
            limit=request.args.get("limit", 50, type=int),
            cursor=request.args.get("cursor") or None,
        )})

    @app.post("/api/management/relationships/preview")
    def management_relationship_preview():
        body = _json_body()
        return jsonify({"ok": True, "data": relationship_preview(
            config.state_db, left_file_id=str(body.get("left_file_id") or ""),
            right_file_id=str(body.get("right_file_id") or ""),
            verdict=str(body.get("verdict") or ""),
            variant_kind=str(body.get("variant_kind") or "other"),
            note=str(body.get("note") or ""),
        )})

    @app.post("/api/management/relationships/apply")
    def management_relationship_apply():
        body = _json_body()
        record = runner.enqueue("management_relationship", {
            "left_file_id": str(body.get("left_file_id") or ""),
            "right_file_id": str(body.get("right_file_id") or ""),
            "verdict": str(body.get("verdict") or ""),
            "variant_kind": str(body.get("variant_kind") or "other"),
            "note": str(body.get("note") or ""),
            "confirm_count": int(body.get("confirm_count", -1)),
            "confirm_plan_sha256": str(body.get("confirm_plan_sha256") or ""),
        })
        return jsonify({"ok": True, "data": record}), 202

    @app.post("/api/management/relationships/<int:decision_id>/cancel")
    def management_relationship_cancel(decision_id):
        record = runner.enqueue("management_relationship_cancel", {
            "decision_id": int(decision_id),
        })
        return jsonify({"ok": True, "data": record}), 202

    @app.post("/api/management/quarantine/preview")
    def management_quarantine_preview():
        body = _json_body()
        return jsonify({"ok": True, "data": quarantine_preview(
            config.state_db, temp_dir=config.temp_dir,
            source_file_id=str(body.get("source_file_id") or ""),
            keep_file_id=(str(body["keep_file_id"]) if body.get("keep_file_id") else None),
        )})

    @app.post("/api/management/quarantine/apply")
    def management_quarantine_apply():
        body = _json_body()
        record = runner.enqueue("management_quarantine", {
            "source_file_id": str(body.get("source_file_id") or ""),
            "keep_file_id": str(body["keep_file_id"]) if body.get("keep_file_id") else None,
            "confirm_count": int(body.get("confirm_count", -1)),
            "confirm_plan_sha256": str(body.get("confirm_plan_sha256") or ""),
        })
        return jsonify({"ok": True, "data": record}), 202

    @app.post("/api/management/quarantine/restore/preview")
    def management_restore_preview():
        body = _json_body()
        return jsonify({"ok": True, "data": restore_preview(
            config.state_db, house_dir=config.house_dir,
            operation_id=int(body.get("operation_id", -1)),
            reference_file_id=(str(body["reference_file_id"]) if body.get("reference_file_id") else None),
            verdict=str(body.get("verdict") or ""), note=str(body.get("note") or ""),
            destination_rel=(str(body["destination_rel"]) if body.get("destination_rel") else None),
        )})

    @app.post("/api/management/quarantine/restore/apply")
    def management_restore_apply():
        body = _json_body()
        record = runner.enqueue("management_restore", {
            "operation_id": int(body.get("operation_id", -1)),
            "reference_file_id": str(body["reference_file_id"]) if body.get("reference_file_id") else None,
            "verdict": str(body.get("verdict") or ""), "note": str(body.get("note") or ""),
            "destination_rel": str(body["destination_rel"]) if body.get("destination_rel") else None,
            "confirm_count": int(body.get("confirm_count", -1)),
            "confirm_plan_sha256": str(body.get("confirm_plan_sha256") or ""),
        })
        return jsonify({"ok": True, "data": record}), 202

    @app.post("/api/management/quarantine/purge/preview")
    def management_purge_preview():
        body = _json_body()
        values = body.get("operation_ids")
        if not isinstance(values, list):
            raise ValueError("operation_ids 배열이 필요합니다")
        return jsonify({"ok": True, "data": purge_preview(
            config.state_db, operation_ids=values,
        )})

    @app.post("/api/management/quarantine/purge/apply")
    def management_purge_apply():
        body = _json_body()
        values = body.get("operation_ids")
        if not isinstance(values, list):
            raise ValueError("operation_ids 배열이 필요합니다")
        record = runner.enqueue("management_purge", {
            "operation_ids": values, "confirm_count": int(body.get("confirm_count", -1)),
            "confirm_plan_sha256": str(body.get("confirm_plan_sha256") or ""),
        })
        return jsonify({"ok": True, "data": record}), 202

    @app.post("/api/management/files/relocate/preview")
    def management_file_relocate_preview():
        body = _json_body()
        return jsonify({"ok": True, "data": file_relocate_preview(
            config.state_db,
            house_dir=config.house_dir,
            file_id=str(body.get("file_id") or ""),
            target_directory=str(body.get("target_directory") or ""),
            new_name=(str(body["new_name"]) if body.get("new_name") else None),
            confirmed_title=(
                str(body["confirmed_title"]) if body.get("confirmed_title") is not None else None
            ),
            confirmed_author=(
                str(body["confirmed_author"]) if body.get("confirmed_author") is not None else None
            ),
        )})

    @app.post("/api/management/files/relocate/apply")
    def management_file_relocate_apply():
        body = _json_body()
        record = runner.enqueue("management_file_relocate", {
            "file_id": str(body.get("file_id") or ""),
            "target_directory": str(body.get("target_directory") or ""),
            "new_name": str(body["new_name"]) if body.get("new_name") else None,
            "confirmed_title": (
                str(body["confirmed_title"]) if body.get("confirmed_title") is not None else None
            ),
            "confirmed_author": (
                str(body["confirmed_author"]) if body.get("confirmed_author") is not None else None
            ),
            "confirm_count": int(body.get("confirm_count", -1)),
            "confirm_plan_sha256": str(body.get("confirm_plan_sha256") or ""),
        })
        return jsonify({"ok": True, "data": record}), 202

    @app.post("/api/management/files/title-correction/preview")
    def management_confirmed_title_corrections_preview():
        changes = _json_body().get("changes")
        if not isinstance(changes, list):
            raise ValueError("changes 배열이 필요합니다")
        return jsonify({"ok": True, "data": confirmed_title_corrections_preview(
            config.state_db, house_dir=config.house_dir, changes=changes
        )})

    @app.post("/api/management/files/title-correction/apply")
    def management_confirmed_title_corrections_apply():
        body = _json_body()
        changes = body.get("changes")
        if not isinstance(changes, list):
            raise ValueError("changes 배열이 필요합니다")
        plan = confirmed_title_corrections_preview(
            config.state_db, house_dir=config.house_dir, changes=changes
        )
        confirm_count = int(body.get("confirm_count", -1))
        confirm_sha = str(body.get("confirm_plan_sha256") or "")
        if not plan["apply_available"] or (
            confirm_count != plan["item_count"] or confirm_sha != plan["plan_sha256"]
        ):
            return jsonify({
                "ok": False, "error": {"code": "plan_blocked_or_stale",
                                       "message": "제목 교정 계획을 다시 확인하세요"},
                "data": plan,
            }), 409
        record = runner.enqueue("management_confirmed_title_corrections", {
            "changes": changes, "confirm_count": confirm_count,
            "confirm_plan_sha256": confirm_sha,
        })
        return jsonify({"ok": True, "data": record}), 202

    @app.post("/api/management/folders/create/preview")
    def management_folder_create_preview():
        body = _json_body()
        return jsonify({"ok": True, "data": managed_folder_preview(
            config.state_db,
            house_dir=config.house_dir,
            work_bucket_id=int(body.get("work_bucket_id", -1)),
            parent_directory=str(body.get("parent_directory") or ""),
            folder_name=str(body.get("folder_name") or ""),
            role=str(body.get("role") or ""),
        )})

    @app.post("/api/management/folders/create/apply")
    def management_folder_create_apply():
        body = _json_body()
        record = runner.enqueue("management_folder_create", {
            "work_bucket_id": int(body.get("work_bucket_id", -1)),
            "parent_directory": str(body.get("parent_directory") or ""),
            "folder_name": str(body.get("folder_name") or ""),
            "role": str(body.get("role") or ""),
            "confirm_count": int(body.get("confirm_count", -1)),
            "confirm_plan_sha256": str(body.get("confirm_plan_sha256") or ""),
        })
        return jsonify({"ok": True, "data": record}), 202

    @app.post("/api/management/folders/relocate/preview")
    def management_folder_relocate_preview():
        body = _json_body()
        return jsonify({"ok": True, "data": managed_folder_relocate_preview(
            config.state_db,
            house_dir=config.house_dir,
            folder_id=int(body.get("folder_id", -1)),
            target_parent=str(body.get("target_parent") or ""),
            new_name=(str(body["new_name"]) if body.get("new_name") else None),
        )})

    @app.post("/api/management/folders/relocate/apply")
    def management_folder_relocate_apply():
        body = _json_body()
        record = runner.enqueue("management_folder_relocate", {
            "folder_id": int(body.get("folder_id", -1)),
            "target_parent": str(body.get("target_parent") or ""),
            "new_name": str(body["new_name"]) if body.get("new_name") else None,
            "confirm_count": int(body.get("confirm_count", -1)),
            "confirm_plan_sha256": str(body.get("confirm_plan_sha256") or ""),
        })
        return jsonify({"ok": True, "data": record}), 202

    @app.post("/api/management/folders/adopt/preview")
    def management_folder_adopt_preview():
        body = _json_body()
        return jsonify({"ok": True, "data": managed_folder_adopt_preview(
            config.state_db,
            house_dir=config.house_dir,
            folder_path=str(body.get("folder_path") or ""),
            work_bucket_id=int(body.get("work_bucket_id", -1)),
            role=str(body.get("role") or ""),
        )})

    @app.post("/api/management/folders/adopt/apply")
    def management_folder_adopt_apply():
        body = _json_body()
        record = runner.enqueue("management_folder_adopt", {
            "folder_path": str(body.get("folder_path") or ""),
            "work_bucket_id": int(body.get("work_bucket_id", -1)),
            "role": str(body.get("role") or ""),
            "confirm_count": int(body.get("confirm_count", -1)),
            "confirm_plan_sha256": str(body.get("confirm_plan_sha256") or ""),
        })
        return jsonify({"ok": True, "data": record}), 202

    @app.post("/api/management/folders/quarantine/preview")
    def management_folder_quarantine_preview():
        body = _json_body()
        return jsonify({"ok": True, "data": folder_quarantine_preview(
            config.state_db, house_dir=config.house_dir, temp_dir=config.temp_dir,
            folder_path=str(body.get("folder_path") or ""),
        )})

    @app.post("/api/management/folders/quarantine/apply")
    def management_folder_quarantine_apply():
        body = _json_body()
        record = runner.enqueue("management_folder_quarantine", {
            "folder_path": str(body.get("folder_path") or ""),
            "confirm_count": int(body.get("confirm_count", -1)),
            "confirm_plan_sha256": str(body.get("confirm_plan_sha256") or ""),
        })
        return jsonify({"ok": True, "data": record}), 202

    @app.get("/api/management/works/<int:work_bucket_id>")
    def management_work_detail(work_bucket_id):
        return jsonify({
            "ok": True,
            "data": work_detail(config.state_db, work_bucket_id),
        })

    @app.get("/api/management/works")
    def management_work_search():
        return jsonify({
            "ok": True,
            "data": work_search(
                config.state_db,
                search=request.args.get("search", ""),
                limit=int(request.args.get("limit", 20)),
            ),
        })

    @app.post("/api/management/works/merge/preview")
    def management_work_merge_preview():
        body = _json_body()
        return jsonify({"ok": True, "data": work_merge_preview(
            config.state_db,
            source_work_id=int(body.get("source_work_id", -1)),
            target_work_id=int(body.get("target_work_id", -1)),
        )})

    @app.post("/api/management/works/merge/apply")
    def management_work_merge_apply():
        body = _json_body()
        record = runner.enqueue("management_work_merge", {
            "source_work_id": int(body.get("source_work_id", -1)),
            "target_work_id": int(body.get("target_work_id", -1)),
            "confirm_count": int(body.get("confirm_count", -1)),
            "confirm_plan_sha256": str(body.get("confirm_plan_sha256") or ""),
        })
        return jsonify({"ok": True, "data": record}), 202

    @app.post("/api/management/works/split/preview")
    def management_work_split_preview():
        body = _json_body()
        return jsonify({"ok": True, "data": work_split_preview(
            config.state_db,
            source_work_id=int(body.get("source_work_id", -1)),
            variant_ids=[int(value) for value in body.get("variant_ids", [])],
            display_title=str(body.get("display_title") or ""),
            folder_ids=[int(value) for value in body.get("folder_ids", [])],
            alias_ids=[int(value) for value in body.get("alias_ids", [])],
        )})

    @app.post("/api/management/works/split/apply")
    def management_work_split_apply():
        body = _json_body()
        record = runner.enqueue("management_work_split", {
            "source_work_id": int(body.get("source_work_id", -1)),
            "variant_ids": [int(value) for value in body.get("variant_ids", [])],
            "display_title": str(body.get("display_title") or ""),
            "folder_ids": [int(value) for value in body.get("folder_ids", [])],
            "alias_ids": [int(value) for value in body.get("alias_ids", [])],
            "confirm_count": int(body.get("confirm_count", -1)),
            "confirm_plan_sha256": str(body.get("confirm_plan_sha256") or ""),
        })
        return jsonify({"ok": True, "data": record}), 202

    @app.post("/api/management/works/aliases/preview")
    def management_work_alias_preview():
        body = _json_body()
        return jsonify({"ok": True, "data": alias_preview(
            config.state_db,
            alias_kind=str(body.get("alias_kind") or ""),
            alias_value=str(body.get("alias_value") or ""),
            work_bucket_id=int(body.get("work_bucket_id", -1)),
            preferred_folder_id=(
                int(body["preferred_folder_id"])
                if body.get("preferred_folder_id") is not None else None
            ),
            replace_alias_id=(
                int(body["replace_alias_id"])
                if body.get("replace_alias_id") is not None else None
            ),
        )})

    @app.post("/api/management/works/aliases/apply")
    def management_work_alias_apply():
        body = _json_body()
        record = runner.enqueue("management_work_alias", {
            "alias_kind": str(body.get("alias_kind") or ""),
            "alias_value": str(body.get("alias_value") or ""),
            "work_bucket_id": int(body.get("work_bucket_id", -1)),
            "preferred_folder_id": (
                int(body["preferred_folder_id"])
                if body.get("preferred_folder_id") is not None else None
            ),
            "replace_alias_id": (
                int(body["replace_alias_id"])
                if body.get("replace_alias_id") is not None else None
            ),
            "confirm_count": int(body.get("confirm_count", -1)),
            "confirm_plan_sha256": str(body.get("confirm_plan_sha256") or ""),
        })
        return jsonify({"ok": True, "data": record}), 202

    @app.post("/api/management/works/aliases/retire/preview")
    def management_work_alias_retire_preview():
        body = _json_body()
        return jsonify({"ok": True, "data": alias_retire_preview(
            config.state_db,
            alias_id=int(body.get("alias_id", -1)),
        )})

    @app.post("/api/management/works/aliases/retire/apply")
    def management_work_alias_retire_apply():
        body = _json_body()
        record = runner.enqueue("management_work_alias_retire", {
            "alias_id": int(body.get("alias_id", -1)),
            "confirm_count": int(body.get("confirm_count", -1)),
            "confirm_plan_sha256": str(body.get("confirm_plan_sha256") or ""),
        })
        return jsonify({"ok": True, "data": record}), 202

    @app.post("/api/management/variants/representative/preview")
    def management_representative_preview():
        body = _json_body()
        return jsonify({"ok": True, "data": representative_preview(
            config.state_db,
            variant_id=int(body.get("variant_id", -1)),
            file_id=str(body.get("file_id") or ""),
        )})

    @app.post("/api/management/variants/representative/apply")
    def management_representative_apply():
        body = _json_body()
        record = runner.enqueue("management_representative", {
            "variant_id": int(body.get("variant_id", -1)),
            "file_id": str(body.get("file_id") or ""),
            "confirm_count": int(body.get("confirm_count", -1)),
            "confirm_plan_sha256": str(body.get("confirm_plan_sha256") or ""),
        })
        return jsonify({"ok": True, "data": record}), 202

    @app.get("/api/settings/appearance")
    def appearance_settings():
        settings, persisted = read_appearance(appearance_path)
        return jsonify({
            "ok": True,
            "data": {"settings": settings, "persisted": persisted},
        })

    @app.put("/api/settings/appearance")
    def update_appearance_settings():
        body = _json_body()
        if not isinstance(body.get("settings"), dict):
            raise ValueError("settings 객체가 필요합니다")
        settings = write_appearance(appearance_path, body["settings"])
        return jsonify({
            "ok": True,
            "data": {"settings": settings, "persisted": True},
        })

    @app.delete("/api/settings/appearance")
    def reset_appearance_settings():
        settings = reset_appearance(appearance_path)
        return jsonify({
            "ok": True,
            "data": {"settings": settings, "persisted": False},
        })

    @app.get("/api/settings/appearance/presets")
    def appearance_presets():
        presets, persisted = read_appearance_presets(appearance_presets_path)
        return jsonify({
            "ok": True,
            "data": {"presets": presets, "persisted": persisted},
        })

    @app.post("/api/settings/appearance/presets")
    def create_custom_appearance_preset():
        body = _json_body()
        preset, presets = create_appearance_preset(
            appearance_presets_path, body.get("preset")
        )
        return jsonify({
            "ok": True,
            "data": {"preset": preset, "presets": presets, "persisted": True},
        }), 201

    @app.delete("/api/settings/appearance/presets/<preset_id>")
    def delete_custom_appearance_preset(preset_id: str):
        presets = delete_appearance_preset(appearance_presets_path, preset_id)
        return jsonify({
            "ok": True,
            "data": {"presets": presets, "persisted": bool(presets)},
        })

    @app.get("/api/providers")
    def providers():
        return jsonify({"ok": True, "data": registry.descriptors()})

    @app.get("/api/services")
    def service_catalog():
        return jsonify({"ok": True, "data": services.descriptors()})

    @app.get("/api/services/<service_id>")
    def service_detail(service_id):
        return jsonify({"ok": True, "data": services.descriptor(service_id)})

    @app.get("/api/general-books")
    def general_books():
        return jsonify({"ok": True, "data": general_book_metadata.listing(
            config.state_db, status=request.args.get("status", "review"),
            search=request.args.get("search", ""), cursor=request.args.get("cursor"),
            limit=request.args.get("limit", 12, type=int),
        )})

    @app.post("/api/general-books/review")
    @app.post("/api/general-books/recheck")
    def general_book_review():
        body = _json_body()
        file_id = str(body.get("file_id") or "")
        review_token = str(body.get("review_token") or "")
        confirming = request.path.endswith("/review")
        candidate_id = str(body.get("candidate_id") or "") if confirming else None
        if not file_id or not review_token or (confirming and not candidate_id):
            raise ValueError("검토 대상과 확인 값을 입력하세요.")
        # A direct write from the HTTP thread: serialize it with the job
        # worker and any CLI writer (one writer per library roots).
        from mutation_io import MutationLockBusy, mutation_lock_for_roots

        active = store.active_records()
        if active:
            raise JobActiveError(str(active[0]["job_id"]))
        try:
            with mutation_lock_for_roots(config.house_dir, config.temp_dir, "general-book-review"):
                data = general_book_metadata.apply_review(
                    config.state_db, config.house_dir, file_id=file_id,
                    review_token=review_token, candidate_id=candidate_id,
                )
        except MutationLockBusy as exc:
            raise JobActiveError("root_lock") from exc
        return jsonify({"ok": True, "data": data})

    @app.get("/api/general-books/<file_id>/cover")
    def general_book_cover(file_id):
        data, mimetype = general_book_metadata.cover(config.state_db, config.house_dir, file_id)
        return send_file(BytesIO(data), mimetype=mimetype)

    @app.get("/api/catalog")
    def catalog():
        return jsonify({
            "ok": True,
            "data": catalog_listing(
                config.state_db,
                search=request.args.get("search", ""),
                status=request.args.get("status", "all"),
                limit=request.args.get("limit", 50, type=int),
                cursor=request.args.get("cursor"),
            ),
        })

    @app.get("/api/review/queue")
    def review_queue():
        return jsonify({
            "ok": True,
            "data": review_queue_listing(
                config.state_db,
                config.temp_dir,
                search=request.args.get("search", ""),
                category=request.args.get("category", "all"),
                physical=request.args.get("physical", "all"),
                audience=request.args.get("audience", "human"),
                limit=request.args.get("limit", 100, type=int),
                cursor=request.args.get("cursor") or None,
            ),
        })

    @app.post("/api/services/<service_id>/start")
    def service_start(service_id):
        body = _json_body()
        source = str(body.get("source") or "service_detail")
        if source not in {"dashboard", "service_detail"}:
            raise ValueError("unknown service start source")
        try:
            record = services.start(service_id, source=source)
        except ServiceBlocked as exc:
            return jsonify({
                "ok": False,
                "error": {
                    "code": str(exc.descriptor.get("blocked_code") or "service_blocked"),
                    "message": str(exc),
                },
                "data": exc.descriptor,
            }), 409
        return jsonify({"ok": True, "data": record}), 202

    @app.get("/api/review/titles")
    def title_cases():
        result = title_provider.list_cases(
            search=request.args.get("search", ""),
            status_filter=request.args.get("status", "all"),
            cursor=request.args.get("cursor") or None,
            limit=request.args.get("limit", 50, type=int),
            sort=request.args.get("sort", "name"),
            direction=request.args.get("direction", "asc"),
        )
        return jsonify({"ok": True, "data": result})

    @app.get("/api/review/titles/<file_id>")
    def title_case(file_id):
        return jsonify({"ok": True, "data": title_provider.get_case(file_id)})

    @app.post("/api/review/titles/preview")
    def title_preview():
        body = _json_body()
        result = title_provider.preview(body)
        return jsonify({"ok": True, "data": result})

    @app.post("/api/review/titles/plan")
    def title_plan():
        body = _json_body()
        changes = body.get("changes")
        if not isinstance(changes, list):
            raise ValueError("changes 배열이 필요합니다")
        result = title_provider.build_plan(changes)
        return jsonify({"ok": True, "data": result})

    @app.post("/api/review/titles/apply")
    def title_apply():
        body = _json_body()
        changes = body.get("changes")
        if not isinstance(changes, list):
            raise ValueError("changes 배열이 필요합니다")
        confirm_count = int(body.get("confirm_count", -1))
        confirm_sha = str(body.get("confirm_plan_sha256") or "")
        plan = title_provider.build_plan(changes)
        if not plan["runnable"]:
            return jsonify({"ok": False, "error": {"code": "plan_blocked", "message": "실행할 수 없는 항목이 있습니다"}, "data": plan}), 409
        if confirm_count != plan["item_count"] or confirm_sha != plan["plan_sha256"]:
            return jsonify({"ok": False, "error": {"code": "confirmation_stale", "message": "확인한 계획과 현재 계획이 다릅니다"}, "data": plan}), 409
        record = runner.enqueue(
            "title_requeue",
            {
                "changes": changes,
                "confirm_count": confirm_count,
                "confirm_plan_sha256": confirm_sha,
            },
        )
        return jsonify({"ok": True, "data": record}), 202

    @app.get("/api/review/volumes")
    def volume_cases():
        result = volume_provider.list_cases(
            search=request.args.get("search", ""),
            classification=request.args.get("classification", "all"),
            cursor=request.args.get("cursor") or None,
            limit=request.args.get("limit", 50, type=int),
            sort=request.args.get("sort", "classification"),
            direction=request.args.get("direction", "asc"),
        )
        # The table shows case summaries; each case's file list (most of the
        # payload) is read from /api/review/volumes/<case_id> when opened.
        result = {
            **result,
            "items": [
                {key: value for key, value in case.items() if key != "items"}
                for case in result["items"]
            ],
        }
        return jsonify({"ok": True, "data": result})

    @app.get("/api/review/volumes/<case_id>")
    def volume_case(case_id):
        return jsonify({"ok": True, "data": volume_provider.get_case(case_id)})

    @app.post("/api/review/volumes/preview")
    def volume_preview():
        return jsonify({"ok": True, "data": volume_provider.preview(_json_body())})

    @app.post("/api/review/volumes/apply")
    def volume_apply():
        body = _json_body()
        confirm_count = int(body.get("confirm_count", -1))
        confirm_sha = str(body.get("confirm_plan_sha256") or "")
        plan = volume_provider.preview(body)
        if not plan["apply_available"]:
            return jsonify({
                "ok": False,
                "error": {"code": "plan_blocked", "message": "실행할 수 없는 분권 계획입니다"},
                "data": plan,
            }), 409
        if confirm_count != plan["item_count"] or confirm_sha != plan["plan_sha256"]:
            return jsonify({
                "ok": False,
                "error": {"code": "confirmation_stale", "message": "확인한 계획과 현재 계획이 다릅니다"},
                "data": plan,
            }), 409
        payload = {
            "case_id": body.get("case_id"),
            "source_revision": body.get("source_revision"),
            "selected_file_ids": body.get("selected_file_ids"),
            "target_folder_name": body.get("target_folder_name"),
            "allow_duplicate_coordinates": body.get("allow_duplicate_coordinates") is True,
            "allow_side_story_without_two_main_coordinates": (
                body.get("allow_side_story_without_two_main_coordinates") is True
            ),
            "confirm_count": confirm_count,
            "confirm_plan_sha256": confirm_sha,
        }
        record = runner.enqueue("volume_group_merge", payload)
        return jsonify({"ok": True, "data": record}), 202

    @app.get("/api/jobs")
    def jobs():
        return jsonify({"ok": True, "data": [
            job_summary(record)
            for record in runner.list(limit=request.args.get("limit", 50, type=int))
        ]})

    @app.get("/api/reports/dedup")
    def dedup_reports():
        return jsonify({
            "ok": True,
            "data": dedup_report_listing(
                config.temp_dir,
                search=request.args.get("search", ""),
                kind=request.args.get("kind", "all"),
                limit=request.args.get("limit", 200, type=int),
                cursor=request.args.get("cursor"),
            ),
        })

    @app.get("/api/reports/dedup/<name>")
    def dedup_report(name):
        return jsonify({
            "ok": True,
            "data": read_dedup_report(config.temp_dir, name),
        })

    @app.get("/api/reports/dedup/<name>/download")
    def dedup_report_download(name):
        report_format = request.args.get("format", "text")
        if report_format not in {"text", "json"}:
            raise ValueError("지원하지 않는 dedup 보고서 다운로드 형식입니다")
        if report_format == "text":
            download_name, text = export_dedup_report_text(config.temp_dir, name)
            return send_file(
                BytesIO(text.encode("utf-8")),
                as_attachment=True,
                download_name=download_name,
                mimetype="text/plain; charset=utf-8",
            )
        path = dedup_report_path(config.temp_dir, name, structured=True)
        return send_file(
            path,
            as_attachment=True,
            download_name=path.name,
            mimetype="application/json",
        )

    @app.get("/api/jobs/<job_id>")
    def job(job_id):
        return jsonify({"ok": True, "data": runner.get(job_id)})

    @app.post("/api/jobs/<job_id>/cancel")
    def cancel_queued_job(job_id):
        return jsonify({"ok": True, "data": runner.cancel(job_id)})

    @app.get("/api/jobs/<job_id>/log")
    def job_log(job_id):
        record = runner.get(job_id)
        path = Path(record["log_path"]).resolve()
        try:
            path.relative_to(store.logs_dir)
        except ValueError as exc:
            raise ValueError("job log path is outside the runtime log directory") from exc
        text, truncated = "", False
        if path.is_file():
            # The screen shows the tail; the full log stays on the download route.
            with path.open("rb") as stream:
                size = stream.seek(0, 2)
                truncated = size > _JOB_LOG_VIEW_BYTES
                stream.seek(max(0, size - _JOB_LOG_VIEW_BYTES))
                text = stream.read().decode("utf-8", "replace")
        return jsonify(
            {
                "ok": True,
                "data": {"job_id": job_id, "text": text, "truncated": truncated},
            }
        )

    @app.get("/api/jobs/<job_id>/log/download")
    def job_log_download(job_id):
        record = runner.get(job_id)
        path = Path(record["log_path"]).resolve()
        try:
            path.relative_to(store.logs_dir)
        except ValueError as exc:
            raise ValueError("job log path is outside the runtime log directory") from exc
        if not path.is_file():
            raise FileNotFoundError(f"job log is missing: {job_id}")
        return send_file(
            path,
            as_attachment=True,
            download_name=f"file-check-{job_id}.log",
            mimetype="text/plain; charset=utf-8",
        )

    @app.get("/api/jobs/<job_id>/events")
    def job_events(job_id):
        return jsonify({
            "ok": True,
            "data": {
                "job_id": job_id,
                "items": store.events(
                    job_id, limit=request.args.get("limit", 500, type=int)
                ),
            },
        })

    def index_response():
        index = config.frontend_dist / "index.html"
        if index.is_file():
            return send_file(index)
        return (
            "<!doctype html><meta charset='utf-8'><title>file_check</title>"
            "<body style='font-family:system-ui;padding:32px'>"
            f"<h1>도서 관리 서버 {SERVER_VERSION}</h1>"
            "<p>프런트 빌드가 없습니다. library_frontend에서 npm run build를 실행하세요.</p>"
            "</body>",
            503,
            {"Content-Type": "text/html; charset=utf-8"},
        )

    @app.get("/")
    def index():
        return index_response()

    @app.get("/<path:path>")
    def frontend(path: str):
        if path.startswith("api/"):
            return jsonify({"ok": False, "error": {"code": "not_found", "message": "API not found"}}), 404
        candidate = (config.frontend_dist / path).resolve()
        try:
            candidate.relative_to(config.frontend_dist)
        except ValueError:
            candidate = None
        if candidate is not None and candidate.is_file():
            response = send_from_directory(config.frontend_dist, path)
            if path.startswith("assets/"):
                # Vite puts a content hash in every asset name; a new build
                # gets new names, so the browser never needs to revalidate.
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            return response
        return index_response()

    return app


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="file_check 독립 도서 관리 서버")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "9012")))
    parser.add_argument("--server", choices=("flask", "waitress"), default="waitress")
    parser.add_argument("--state-db", default=str(STATE_DB))
    parser.add_argument("--house", default=str(HOUSE_DIR))
    parser.add_argument("--temp", default=str(TEMP_DIR))
    parser.add_argument("--index", default=str(FILE_INDEX))
    parser.add_argument("--runtime-dir", default=str(DEFAULT_RUNTIME_DIR))
    parser.add_argument("--frontend-dist", default=str(DEFAULT_FRONTEND_DIST))
    parser.add_argument("--project-root", default=str(PROJECT_ROOT))
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if not _is_loopback_host(args.host):
        print(
            "도서 관리 서버는 localhost, 127.0.0.1 또는 ::1에만 바인딩할 수 있습니다.",
            file=sys.stderr,
        )
        return 2
    app = create_app(
        state_db=Path(args.state_db),
        house_dir=Path(args.house),
        temp_dir=Path(args.temp),
        index_path=Path(args.index),
        runtime_dir=Path(args.runtime_dir),
        frontend_dist=Path(args.frontend_dist),
        project_root=Path(args.project_root),
    )

    def prewarm_volume_listing() -> None:
        try:
            app.extensions["library_volume_provider"].list_cases(limit=1)
        except Exception:
            # Startup/health must remain available even if the optional cache
            # warm-up cannot read a temporarily busy database.
            return

    threading.Thread(
        target=prewarm_volume_listing,
        name="volume-list-prewarm",
        daemon=True,
    ).start()

    stop_wal_monitor = threading.Event()

    def save_wal_recovery_snapshots() -> None:
        recovery = app.extensions["library_wal_recovery"]
        while not stop_wal_monitor.wait(5):
            recovery.save_if_idle()

    def terminate(_signum, _frame) -> None:
        raise SystemExit(0)

    previous_sigterm = signal.signal(signal.SIGTERM, terminate)
    monitor = threading.Thread(target=save_wal_recovery_snapshots, name="library-wal-recovery", daemon=True)
    monitor.start()
    try:
        if args.server == "flask":
            app.run(host=args.host, port=args.port, threaded=True, use_reloader=False)
        else:
            try:
                from waitress import serve
            except ImportError:
                print("waitress가 없습니다. pip install -r requirements.txt를 실행하세요.", file=sys.stderr)
                return 2
            serve(app, host=args.host, port=args.port, threads=8, channel_timeout=120)
    finally:
        # First drain the job runner (queued jobs never start; the running
        # one finishes) while the WAL monitor and read keeper still protect it.
        app.extensions["library_job_runner"].shutdown(wait=True)
        stop_wal_monitor.set()
        monitor.join()
        keeper = app.extensions["library_state_db_readonly_keeper"]
        if keeper is not None:
            keeper.close()
        signal.signal(signal.SIGTERM, previous_sigterm)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
