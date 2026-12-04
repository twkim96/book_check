"""Safe 1.3.2 human relationship and quarantine workflows."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from datetime import datetime
from pathlib import Path
from typing import Mapping, Sequence

import decision_store
from dedup_mutations import _ensure_intake_fingerprint, _file_state, user_quarantine
from mutation_io import (
    FileEvidence,
    ensure_directory_nofollow,
    evidence_matches,
    inspect_verified_destination,  # noqa: F401  (patched by tests)
    inspect_regular_file,
    mutation_lock,
    mutation_lock_for_roots,
    unlink_owned,
)


RELATIONSHIP_VERDICTS = frozenset({
    "same_content", "same_work_distinct_variant", "distinct_work",
})
RESTORE_VERDICTS = frozenset({"same_work_distinct_variant", "distinct_work"})
QUARANTINE_ACTIONS = frozenset({"exact_quarantine", "human_quarantine", "user_quarantine"})
MAX_PURGE_BATCH = 200


def _hash(payload: Mapping[str, object]) -> str:
    return hashlib.sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")).hexdigest()


def _backup_path(state_db, label: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    # CLIs pass the state DB as a string.
    return Path(state_db).parent / "backups" / f"before_{label}_{stamp}_{uuid.uuid4().hex[:8]}.sqlite3"


def _file_row(conn, file_id: str, *, active: bool | None = None):
    clause = "" if active is None else " AND f.active = ?"
    params = (file_id,) if active is None else (file_id, 1 if active else 0)
    row = conn.execute(
        """
        SELECT f.*, a.core_title, a.readable_title, a.author,
               v.work_bucket_id, v.variant_kind, v.label AS variant_label,
               CASE WHEN r.file_id IS NULL THEN 0 ELSE 1 END AS representative,
               fp.raw_sha256, fp.normalized_sha256, fp.normalized_length,
               fp.status AS fingerprint_status
        FROM files AS f
        LEFT JOIN file_analysis AS a ON a.file_id = f.file_id
        LEFT JOIN variants AS v ON v.variant_id = f.variant_id
        LEFT JOIN representatives AS r ON r.file_id = f.file_id
        LEFT JOIN fingerprints AS fp ON fp.fingerprint_id = f.current_fingerprint_id
        WHERE f.file_id = ?
        """ + clause,
        params,
    ).fetchone()
    if row is None:
        raise KeyError(file_id)
    return row


def _public_file(row) -> dict:
    path = Path(str(row["canonical_path"]))
    return {
        "file_id": row["file_id"], "name": path.name, "canonical_path": str(path),
        "source": row["source"], "active": bool(row["active"]), "size": row["size"],
        "mtime_ns": row["mtime_ns"], "dev": row["dev"], "ino": row["ino"],
        "ctime_ns": row["ctime_ns"], "current_fingerprint_id": row["current_fingerprint_id"],
        "raw_sha256": row["raw_sha256"], "normalized_sha256": row["normalized_sha256"],
        "normalized_length": row["normalized_length"], "fingerprint_status": row["fingerprint_status"],
        "core_title": row["core_title"], "readable_title": row["readable_title"],
        "author": row["author"], "assignment_state": row["assignment_state"],
        "variant_id": row["variant_id"], "work_bucket_id": row["work_bucket_id"],
        "variant_kind": row["variant_kind"], "variant_label": row["variant_label"],
        "protected": bool(row["protected"]), "representative": bool(row["representative"]),
        "coordinate_kind": row["coordinate_kind"], "coordinate_raw": row["coordinate_raw"],
        "part_num": row["part_num"], "part_den": row["part_den"],
        "volume_num": row["volume_num"], "volume_den": row["volume_den"],
        "coordinate_symbol": row["coordinate_symbol"],
        "episode_start": row["episode_start"], "episode_end": row["episode_end"],
    }


def _require_owned_regular_file(path) -> None:
    info = os.stat(path, follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or (hasattr(os, "getuid") and info.st_uid != os.getuid())):
        raise RuntimeError(f"file is not an owned single-link regular file: {path}")


def _require_current_file(
    row, *, source: str = "house", require_fingerprint: bool = True,
) -> None:
    if not row["active"] or row["source"] != source:
        raise RuntimeError(f"file must be an active {source} file: {row['file_id']}")
    if require_fingerprint and row["current_fingerprint_id"] is None:
        raise RuntimeError(f"current fingerprint is missing: {row['file_id']}")
    try:
        _require_owned_regular_file(row["canonical_path"])
        evidence = inspect_regular_file(row["canonical_path"])
    except OSError as exc:
        raise RuntimeError(f"file snapshot is unavailable: {row['file_id']}: {exc}") from exc
    expected = (row["dev"], row["ino"], row["size"], row["mtime_ns"])
    actual = (evidence.dev, evidence.ino, evidence.size, evidence.mtime_ns)
    if expected != actual or (row["raw_sha256"] and evidence.sha256 != row["raw_sha256"]):
        raise RuntimeError(f"file snapshot is stale: {row['file_id']}")


def _prepare_current_fingerprint(conn, file_id: str):
    """Attach a current raw fingerprint after backup, reusing immutable evidence."""
    source = _file_state(conn, file_id)
    if source["current_fingerprint_id"] is not None:
        return source
    _require_current_file(_file_row(conn, file_id, active=True), require_fingerprint=False)
    evidence = inspect_regular_file(source["canonical_path"])
    existing = conn.execute(
        """
        SELECT fingerprint_id, raw_sha256
        FROM fingerprints
        WHERE file_id = ? AND canonical_path = ? AND size = ? AND mtime_ns = ?
          AND raw_sha256 IS NOT NULL
        ORDER BY fingerprint_id DESC
        """,
        (source["file_id"], source["canonical_path"], source["size"], source["mtime_ns"]),
    ).fetchall()
    reusable = next((row for row in existing if row["raw_sha256"] == evidence.sha256), None)
    if reusable is not None:
        with decision_store.transaction(conn):
            conn.execute(
                "UPDATE files SET current_fingerprint_id = ? WHERE file_id = ? "
                "AND current_fingerprint_id IS NULL",
                (reusable["fingerprint_id"], source["file_id"]),
            )
        return _file_state(conn, file_id)
    return _ensure_intake_fingerprint(conn, source)


def relationship_preview(
    state_db: Path, *, left_file_id: str, right_file_id: str,
    verdict: str, variant_kind: str = "other", note: str = "",
) -> dict:
    if verdict not in RELATIONSHIP_VERDICTS:
        raise ValueError("unknown relationship verdict")
    if variant_kind not in {"base", "revision", "adult", "translation", "other"}:
        raise ValueError("unknown variant kind")
    if not left_file_id or not right_file_id or left_file_id == right_file_id:
        raise ValueError("two distinct file IDs are required")
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        left = _file_row(conn, left_file_id, active=True)
        right = _file_row(conn, right_file_id, active=True)
        blockers = []
        for row in (left, right):
            if row["source"] != "house":
                blockers.append(f"outside_house:{row['file_id']}")
            if row["current_fingerprint_id"] is None:
                blockers.append(f"missing_fingerprint:{row['file_id']}")
        ordered = sorted((left_file_id, right_file_id))
        existing = conn.execute(
            "SELECT * FROM decisions WHERE left_file_id = ? AND right_file_id = ? AND active = 1",
            ordered,
        ).fetchone()
        payload = {
            "left_file_id": left_file_id, "right_file_id": right_file_id,
            "left_fingerprint_id": left["current_fingerprint_id"],
            "right_fingerprint_id": right["current_fingerprint_id"],
            "verdict": verdict, "variant_kind": variant_kind, "note": note.strip(),
            "existing_decision_id": existing["decision_id"] if existing else None,
            "existing_verdict": existing["verdict"] if existing else None,
        }
        if existing and existing["verdict"] == verdict:
            blockers.append("same_active_decision")
        elif existing:
            # The executor (correct_decision) only resets an isolated pair
            # whose review row still matches the current bytes.
            problem = decision_store.decision_correction_problem(conn, existing["decision_id"])
            if problem:
                blockers.append("correction_not_isolated")
        elif left["assignment_state"] == "managed" and right["assignment_state"] == "managed":
            # Two managed files: the executor accepts only a verdict that
            # agrees with their existing work/variant identities.
            if not decision_store._managed_relationship_matches(conn, left, right, verdict):
                blockers.append("managed_identity_conflict")
        return {
            "version": "1.3.2", "kind": "relationship", "item_count": 2,
            "left": _public_file(left), "right": _public_file(right),
            "verdict": verdict, "variant_kind": variant_kind, "note": note.strip(),
            "existing_decision": dict(existing) if existing else None,
            "mode": "correction" if existing else "new",
            "blocked_reasons": blockers, "apply_available": not blockers,
            "plan_sha256": _hash(payload), "readonly": True,
        }
    finally:
        conn.close()


def _record_relationship(conn, plan, *, left_file_id, right_file_id, verdict, variant_kind, note,
                         evidence_actor, source, final_evidence):
    """Write one previewed relation (new or a correction) with its provenance."""
    existing = plan["existing_decision"]
    if existing:
        decision_id = decision_store.correct_decision(
            conn, decision_id=existing["decision_id"], verdict=verdict,
            variant_kind=variant_kind, note=note.strip() or None,
            evidence_json=final_evidence,
        )
    else:
        with decision_store.transaction(conn):
            left = decision_store._active_file_with_fingerprint(conn, left_file_id)
            right = decision_store._active_file_with_fingerprint(conn, right_file_id)
            if (
                left["current_fingerprint_id"] != plan["left"]["current_fingerprint_id"]
                or right["current_fingerprint_id"] != plan["right"]["current_fingerprint_id"]
            ):
                raise RuntimeError("relationship fingerprint changed")
            evidence = json.dumps({
                **evidence_actor, "source": source,
                "plan_sha256": plan["plan_sha256"],
            }, ensure_ascii=False, sort_keys=True)
            left_fp, right_fp = left["current_fingerprint_id"], right["current_fingerprint_id"]
            # An auditor review may already be open for this pair:
            # decide on it (one open review per pair is enforced).
            open_review = conn.execute(
                """
                SELECT review_id, candidate_file_id, reference_file_id FROM review_items
                WHERE state IN ('pending', 'deferred')
                  AND ((candidate_file_id = ? AND reference_file_id = ?
                        AND left_fingerprint_id = ? AND right_fingerprint_id = ?)
                    OR (candidate_file_id = ? AND reference_file_id = ?
                        AND left_fingerprint_id = ? AND right_fingerprint_id = ?))
                ORDER BY review_id LIMIT 1
                """,
                (left_file_id, right_file_id, left_fp, right_fp,
                 right_file_id, left_file_id, right_fp, left_fp),
            ).fetchone()
            if open_review is not None:
                review_id = open_review["review_id"]
                candidate_id, reference_id = open_review["candidate_file_id"], open_review["reference_file_id"]
            else:
                review_id = conn.execute(
                    """
                    INSERT INTO review_items(
                        candidate_file_id, reference_file_id,
                        left_fingerprint_id, right_fingerprint_id,
                        classification, state, evidence_json
                    ) VALUES (?, ?, ?, ?, 'user_pair_review', 'pending', ?)
                    """,
                    (left_file_id, right_file_id, left_fp, right_fp, evidence),
                ).lastrowid
                candidate_id, reference_id = left_file_id, right_file_id
            decision_id = decision_store.apply_decision(
                conn, review_id=review_id, candidate_file_id=candidate_id,
                reference_file_id=reference_id, verdict=verdict,
                variant_kind=variant_kind, note=note.strip() or None,
            )
            # Same transaction: the decision never exists without its
            # actor (an approval must not read as a human decision).
            conn.execute("UPDATE decisions SET evidence_json = ? WHERE decision_id = ?",
                         (final_evidence, decision_id))
    return decision_id


def apply_relationship(
    state_db: Path, *, house_dir: Path, temp_dir: Path,
    left_file_id: str, right_file_id: str, verdict: str,
    variant_kind: str, note: str, confirm_count: int, confirm_plan_sha256: str,
    approval: Mapping[str, object] | None = None,
    revalidate=None,
) -> dict:
    """Record a relation the user confirmed.

    ``approval`` marks a relation from an approved sweep plan (batch
    approval of an AI opinion, ``actor=user_approval``) instead of a direct
    human decision; later sweeps may judge it again (decision 6).
    """
    evidence_actor = _approval_evidence(approval)
    source = "stage3_sweep" if approval else "library_ui"
    with mutation_lock_for_roots(house_dir, temp_dir, "library-relationship-1.3.2"):
        plan = relationship_preview(
            state_db, left_file_id=left_file_id, right_file_id=right_file_id,
            verdict=verdict, variant_kind=variant_kind, note=note,
        )
        if not plan["apply_available"]:
            raise RuntimeError("relationship plan is blocked: " + ",".join(plan["blocked_reasons"]))
        if confirm_count != plan["item_count"] or confirm_plan_sha256 != plan["plan_sha256"]:
            raise RuntimeError("relationship confirmation is stale")
        if revalidate is not None:
            # A batch caller re-checks its own rules inside this lock.
            revalidate(plan)
        final_evidence = json.dumps({
            **evidence_actor, "source": source,
            "plan_sha256": plan["plan_sha256"], "mode": plan["mode"],
        }, ensure_ascii=False, sort_keys=True)
        conn = decision_store.connect_state_db(state_db)
        try:
            issues = decision_store.doctor_issues(conn)
            if issues:
                raise RuntimeError(f"doctor failed before relationship decision: {issues[0]['kind']}")
            backup = decision_store.backup_state_db(conn, _backup_path(state_db, "relationship_decision"))
            decision_id = _record_relationship(
                conn, plan, left_file_id=left_file_id, right_file_id=right_file_id, verdict=verdict,
                variant_kind=variant_kind, note=note, evidence_actor=evidence_actor, source=source,
                final_evidence=final_evidence)
            remaining = decision_store.doctor_issues(conn)
            if remaining:
                raise RuntimeError(f"doctor failed after relationship decision: {remaining[0]['kind']}")
            return {"decision_id": decision_id, "backup_path": str(backup), "plan_sha256": plan["plan_sha256"]}
        finally:
            conn.close()


def cancel_relationship(state_db: Path, *, house_dir: Path, temp_dir: Path, decision_id: int) -> dict:
    with mutation_lock_for_roots(house_dir, temp_dir, "cancel-relationship-1.3.2"):
        conn = decision_store.connect_state_db(state_db)
        try:
            issues = decision_store.doctor_issues(conn)
            if issues:
                raise RuntimeError(
                    f"doctor failed before decision cancel: {issues[0]['kind']}"
                )
            backup = decision_store.backup_state_db(conn, _backup_path(state_db, "cancel_relationship"))
            review_id = decision_store.cancel_decision(conn, int(decision_id))
            issues = decision_store.doctor_issues(conn)
            if issues:
                raise RuntimeError(f"doctor failed after decision cancel: {issues[0]['kind']}")
            return {"decision_id": int(decision_id), "review_id": review_id, "backup_path": str(backup)}
        finally:
            conn.close()


QUARANTINE_SUBDIRS = ("user_approved_discard", "sweep_one_copy")


def quarantine_preview(
    state_db: Path, *, temp_dir: Path, source_file_id: str,
    keep_file_id: str | None = None, destination_subdir: str = "user_approved_discard",
) -> dict:
    if destination_subdir not in QUARANTINE_SUBDIRS:
        raise ValueError("unknown quarantine folder")
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        source = _file_row(conn, source_file_id)
        blockers = []
        if not source["active"]:
            blockers.append("source_inactive")
        elif source["source"] != "house":
            blockers.append("source_outside_active_house")
        else:
            try:
                _require_current_file(source, require_fingerprint=False)
            except RuntimeError as exc:
                blockers.append(str(exc))
        keep = None
        if keep_file_id:
            if keep_file_id == source_file_id:
                blockers.append("keep_matches_source")
            else:
                try:
                    keep = _file_row(conn, keep_file_id, active=True)
                    _require_current_file(keep, require_fingerprint=False)
                except (KeyError, RuntimeError) as exc:
                    blockers.append(f"invalid_keep:{exc}")
        replacement = None
        remaining_variant_files = 0
        retired_variant = False
        retired_work = False
        if source["representative"] and source["variant_id"] is not None:
            # Every active member counts (a queue/temp member too): otherwise
            # the preview passes and user_quarantine fails mid-run.
            remaining_variant_files = conn.execute(
                "SELECT COUNT(*) FROM files WHERE variant_id = ? AND active = 1 AND file_id != ?",
                (source["variant_id"], source_file_id),
            ).fetchone()[0]
            candidates = conn.execute(
                """
                SELECT f.file_id FROM files AS f
                WHERE f.variant_id = ? AND f.active = 1 AND f.source = 'house'
                  AND f.assignment_state = 'managed' AND f.file_id != ?
                ORDER BY CASE WHEN f.file_id = ? THEN 0 ELSE 1 END, f.protected DESC, f.canonical_path
                """,
                (source["variant_id"], source_file_id, keep_file_id or ""),
            ).fetchall()
            if candidates:
                replacement = _file_row(conn, candidates[0]["file_id"], active=True)
                try:
                    _require_current_file(replacement, require_fingerprint=False)
                except RuntimeError as exc:
                    blockers.append(f"invalid_replacement:{exc}")
            elif remaining_variant_files:
                blockers.append("variant_has_no_managed_replacement")
            else:
                retired_variant = True
                if source["work_bucket_id"] is not None:
                    active_work_files = conn.execute(
                        """
                        SELECT COUNT(*) FROM files AS f JOIN variants AS v ON v.variant_id = f.variant_id
                        WHERE v.work_bucket_id = ? AND f.active = 1 AND f.file_id != ?
                        """,
                        (source["work_bucket_id"], source_file_id),
                    ).fetchone()[0]
                    retired_work = active_work_files == 0
        destination_root = Path(temp_dir).resolve() / "trash_bin" / destination_subdir
        payload = {
            "source_file_id": source_file_id, "source_fingerprint_id": source["current_fingerprint_id"],
            "source_path": source["canonical_path"], "keep_file_id": keep_file_id,
            "keep_fingerprint_id": keep["current_fingerprint_id"] if keep else None,
            "replacement_file_id": replacement["file_id"] if replacement else None,
            "destination_root": str(destination_root),
            # Bind identity too: a file without a fingerprint is otherwise
            # pinned only by its path.
            "source_identity": [source[k] for k in ("dev", "ino", "size", "mtime_ns")],
            "keep_identity": [keep[k] for k in ("dev", "ino", "size", "mtime_ns")] if keep else None,
        }
        preparation_ids = {
            row["file_id"] for row in (source, keep, replacement)
            if (
                row is not None
                and row["active"]
                and row["source"] == "house"
                and row["current_fingerprint_id"] is None
            )
        }
        return {
            "version": "1.3.2", "kind": "user_quarantine", "item_count": 1,
            "source": _public_file(source), "keep": _public_file(keep) if keep else None,
            "replacement_representative": _public_file(replacement) if replacement else None,
            "remaining_variant_files": remaining_variant_files,
            "retired_variant": retired_variant, "retired_work": retired_work,
            "fingerprint_preparation_count": len(preparation_ids),
            "destination_root": str(destination_root),
            "blocked_reasons": blockers, "apply_available": not blockers,
            "plan_sha256": _hash(payload), "readonly": True,
        }
    finally:
        conn.close()


def apply_quarantine(
    state_db: Path, *, house_dir: Path, temp_dir: Path, index_path: Path,
    source_file_id: str, keep_file_id: str | None,
    confirm_count: int, confirm_plan_sha256: str, progress=None,
    destination_subdir: str = "user_approved_discard",
    item_state: Mapping[str, object] | None = None,
    quarantine_evidence: Mapping[str, object] | None = None,
    refresh_index: bool = True,
    revalidate=None,
) -> dict:
    """Quarantine one house file the user confirmed.

    ``item_state`` carries an approved sweep plan's state for the new
    quarantine item (``cleared`` by ``user_approval`` with its batch and
    assessment) so the commit does not record it as a direct human discard.
    """
    from library_review import _refresh_review_index
    with mutation_lock_for_roots(house_dir, temp_dir, "user-quarantine-1.3.2"):
        plan = quarantine_preview(
            state_db, temp_dir=temp_dir, source_file_id=source_file_id,
            keep_file_id=keep_file_id, destination_subdir=destination_subdir,
        )
        if not plan["apply_available"]:
            raise RuntimeError("quarantine plan is blocked: " + ",".join(plan["blocked_reasons"]))
        if confirm_count != 1 or confirm_plan_sha256 != plan["plan_sha256"]:
            raise RuntimeError("quarantine confirmation is stale")
        if revalidate is not None:
            # A batch caller re-checks its own rules (human relations,
            # protection) inside this lock, right before the move.
            revalidate(plan)
        conn = decision_store.connect_state_db(state_db)
        try:
            issues = decision_store.doctor_issues(conn)
            if issues:
                raise RuntimeError(f"doctor failed before quarantine: {issues[0]['kind']}")
            backup = decision_store.backup_state_db(conn, _backup_path(state_db, "user_quarantine"))
            preparation_ids = [source_file_id]
            for key in ("keep", "replacement_representative"):
                item = plan[key]
                if item and item["file_id"] not in preparation_ids:
                    preparation_ids.append(item["file_id"])
            for file_id in preparation_ids:
                _prepare_current_fingerprint(conn, file_id)
            decision_store.issue_actual_run_token(conn, str(backup), house_dir=house_dir, temp_dir=temp_dir, reuse_preflight_doctor=True)
        finally:
            conn.close()
        paths = [plan["source"]["canonical_path"]]
        for key in ("keep", "replacement_representative"):
            if plan[key] and plan[key]["canonical_path"] not in paths:
                paths.append(plan[key]["canonical_path"])
        run_id, manifest_path = decision_store.prepare_actual_run(
            state_db, house_dir, temp_dir, manifest_paths=paths,
            preflight_receipt=decision_store.consume_preflight_validation_receipt(
                state_db, house_dir, temp_dir
            ),
        )
        try:
            conn = decision_store.connect_state_db(state_db)
            try:
                ensure_directory_nofollow(plan["destination_root"])
                result = user_quarantine(
                    conn, source_file_id=source_file_id, keep_file_id=keep_file_id,
                    replacement_file_id=(plan["replacement_representative"] or {}).get("file_id"),
                    quarantine_dir=plan["destination_root"], run_id=run_id,
                    quarantine_evidence=dict(quarantine_evidence) if quarantine_evidence else None,
                    quarantine_item_state=dict(item_state) if item_state else None,
                )
                decision_store.finish_actual_run(conn, run_id, success=True)
            finally:
                conn.close()
        except BaseException as exc:
            conn = decision_store.connect_state_db(state_db)
            try:
                decision_store.finish_actual_run(conn, run_id, success=False, error=str(exc))
            finally:
                conn.close()
            raise
        if progress:
            progress(1, 1, plan["source"]["name"])
        if not refresh_index:
            # A batch caller refreshes the index once after all its steps.
            return _after_mutation(state_db, {**result, "run_id": run_id, "manifest_path": manifest_path,
                                              "backup_path": str(backup), "index_deferred": True})
        try:
            index = _refresh_review_index(
                state_db=state_db, house_dir=house_dir, index_path=index_path,
                temp_dir=temp_dir,
            )
        except Exception as exc:
            index = {"index_updated": False, "house_index_synced": False,
                     "warning": f"격리는 완료됐지만 index 갱신에 실패했습니다: {exc}"}
        return _after_mutation(state_db, {**result, "run_id": run_id, "manifest_path": manifest_path,
                "backup_path": str(backup), "impact": {
                    "retired_variant": plan["retired_variant"], "retired_work": plan["retired_work"],
                    "replacement_representative": plan["replacement_representative"],
                }, **index})


def apply_relationships(
    state_db: Path, *, house_dir: Path, temp_dir: Path, entries: Sequence[Mapping[str, object]],
    revalidate=None,
) -> dict:
    """Record many confirmed relations under one lock, one Doctor pass each
    side and one DB backup (a batch caller such as an approved sweep).

    Each entry: left_file_id, right_file_id, verdict, variant_kind, note,
    confirm_plan_sha256, approval. Every preview is re-checked before any
    write; one mismatch writes nothing.
    """
    if not entries:
        return {"decision_ids": [], "backup_path": None}
    with mutation_lock_for_roots(house_dir, temp_dir, "library-relationships-batch"):
        plans = []
        for entry in entries:
            plan = relationship_preview(
                state_db, left_file_id=entry["left_file_id"], right_file_id=entry["right_file_id"],
                verdict=entry["verdict"], variant_kind=entry.get("variant_kind", "other"), note=entry.get("note", ""),
            )
            if not plan["apply_available"]:
                raise RuntimeError("relationship plan is blocked: " + ",".join(plan["blocked_reasons"]))
            if entry["confirm_plan_sha256"] != plan["plan_sha256"]:
                raise RuntimeError("relationship confirmation is stale")
            if revalidate is not None:
                revalidate(entry, plan)
            plans.append(plan)
        conn = decision_store.connect_state_db(state_db)
        try:
            issues = decision_store.doctor_issues(conn)
            if issues:
                raise RuntimeError(f"doctor failed before relationship decisions: {issues[0]['kind']}")
            backup = decision_store.backup_state_db(conn, _backup_path(state_db, "relationship_batch"))
            decision_ids = []
            for entry, plan in zip(entries, plans):
                evidence_actor = _approval_evidence(entry.get("approval"))
                source = "stage3_sweep" if entry.get("approval") else "library_ui"
                final_evidence = json.dumps({
                    **evidence_actor, "source": source,
                    "plan_sha256": plan["plan_sha256"], "mode": plan["mode"],
                }, ensure_ascii=False, sort_keys=True)
                decision_ids.append(_record_relationship(
                    conn, plan, left_file_id=entry["left_file_id"], right_file_id=entry["right_file_id"],
                    verdict=entry["verdict"], variant_kind=entry.get("variant_kind", "other"),
                    note=entry.get("note", ""), evidence_actor=evidence_actor, source=source,
                    final_evidence=final_evidence))
            remaining = decision_store.doctor_issues(conn)
            if remaining:
                raise RuntimeError(f"doctor failed after relationship decisions: {remaining[0]['kind']}")
            return {"decision_ids": decision_ids, "backup_path": str(backup)}
        finally:
            conn.close()


def apply_quarantines(
    state_db: Path, *, house_dir: Path, temp_dir: Path, entries: Sequence[Mapping[str, object]],
    destination_subdir: str = "user_approved_discard", revalidate=None,
) -> dict:
    """Quarantine many confirmed house files under one lock, one Doctor pass
    each side, one DB backup and one actual run (each move still has its own
    ``user_quarantine`` journal). The index is left to the caller.

    Each entry: source_file_id, keep_file_id, confirm_plan_sha256, and
    optionally item_state and quarantine_evidence. Every preview is
    re-checked before any move; one mismatch moves nothing.
    """
    if not entries:
        return {"results": [], "run_id": None, "backup_path": None}
    with mutation_lock_for_roots(house_dir, temp_dir, "user-quarantine-batch"):
        plans = []
        for entry in entries:
            plan = quarantine_preview(
                state_db, temp_dir=temp_dir, source_file_id=entry["source_file_id"],
                keep_file_id=entry["keep_file_id"], destination_subdir=destination_subdir,
            )
            if not plan["apply_available"]:
                raise RuntimeError("quarantine plan is blocked: " + ",".join(plan["blocked_reasons"]))
            if entry["confirm_plan_sha256"] != plan["plan_sha256"]:
                raise RuntimeError("quarantine confirmation is stale")
            if revalidate is not None:
                revalidate(entry, plan)
            plans.append(plan)
        conn = decision_store.connect_state_db(state_db)
        try:
            issues = decision_store.doctor_issues(conn)
            if issues:
                raise RuntimeError(f"doctor failed before quarantine: {issues[0]['kind']}")
            backup = decision_store.backup_state_db(conn, _backup_path(state_db, "user_quarantine_batch"))
            paths, prepared = [], set()
            for plan in plans:
                for key in ("source", "keep", "replacement_representative"):
                    item = plan[key]
                    if item and item["file_id"] not in prepared:
                        _prepare_current_fingerprint(conn, item["file_id"])
                        prepared.add(item["file_id"])
                        paths.append(item["canonical_path"])
            decision_store.issue_actual_run_token(conn, str(backup), house_dir=house_dir, temp_dir=temp_dir, reuse_preflight_doctor=True)
        finally:
            conn.close()
        run_id, manifest_path = decision_store.prepare_actual_run(
            state_db, house_dir, temp_dir, manifest_paths=paths,
            preflight_receipt=decision_store.consume_preflight_validation_receipt(
                state_db, house_dir, temp_dir
            ),)
        results = []
        conn = decision_store.connect_state_db(state_db)
        try:
            try:
                for entry, plan in zip(entries, plans):
                    ensure_directory_nofollow(plan["destination_root"])
                    results.append(user_quarantine(
                        conn, source_file_id=entry["source_file_id"], keep_file_id=entry["keep_file_id"],
                        replacement_file_id=(plan["replacement_representative"] or {}).get("file_id"),
                        quarantine_dir=plan["destination_root"], run_id=run_id,
                        quarantine_evidence=dict(entry["quarantine_evidence"]) if entry.get("quarantine_evidence") else None,
                        quarantine_item_state=dict(entry["item_state"]) if entry.get("item_state") else None,
                    ))
                decision_store.finish_actual_run(conn, run_id, success=True)
            except BaseException as exc:
                decision_store.finish_actual_run(conn, run_id, success=False, error=str(exc))
                raise
        finally:
            conn.close()
    return _after_mutation(state_db, {"results": results, "run_id": run_id, "manifest_path": manifest_path,
                                      "backup_path": str(backup), "index_deferred": True})


def apply_purge_revalidations(
    state_db: Path, *, house_dir: Path, temp_dir: Path, entries: Sequence[Mapping[str, object]],
    plan_sha256: str, revalidate=None,
) -> dict:
    """Bind live quarantines to their current active keep for a later purge.

    For a quarantine whose recorded keep was itself replaced (lineage), an
    approved verdict against the current keep is the content proof; this
    records it as fresh owned evidence (``user_approved_purge_revalidation``
    children of a ``stage2_lineage_revalidation`` group) without moving bytes.
    Each entry: operation_id, keep_file_id, quarantine_path, keep_path.
    """
    from dedup_mutations import record_user_approved_purge_revalidation

    if not entries:
        return {"revalidated": [], "group_id": None}
    with mutation_lock_for_roots(house_dir, temp_dir, "stage2-lineage-revalidation"):
        if revalidate is not None:
            revalidate(entries)
        conn = decision_store.connect_state_db(state_db)
        try:
            issues = decision_store.doctor_issues(conn)
            if issues:
                raise RuntimeError(f"doctor failed before purge revalidation: {issues[0]['kind']}")
            backup = decision_store.backup_state_db(conn, _backup_path(state_db, "purge_revalidation"))
            for entry in entries:
                _prepare_current_fingerprint(conn, entry["keep_file_id"])
            decision_store.issue_actual_run_token(conn, str(backup), house_dir=house_dir, temp_dir=temp_dir, reuse_preflight_doctor=True)
        finally:
            conn.close()
        paths = sorted({p for e in entries for p in (e["quarantine_path"], e["keep_path"])})
        run_id, manifest_path = decision_store.prepare_actual_run(state_db, house_dir, temp_dir, manifest_paths=paths, preflight_receipt=decision_store.consume_preflight_validation_receipt(state_db, house_dir, temp_dir))
        conn = decision_store.connect_state_db(state_db)
        try:
            try:
                with decision_store.transaction(conn):
                    group_id = decision_store.create_operation_group(
                        conn, run_id=run_id, action="stage2_lineage_revalidation", plan_sha256=plan_sha256,
                        item_count=len(entries), manifest_path=manifest_path,
                        source_manifest_json=json.dumps(list(entries), sort_keys=True, ensure_ascii=False))
                results = [record_user_approved_purge_revalidation(
                    conn, origin_operation_id=entry["operation_id"], keep_file_id=entry["keep_file_id"],
                    run_id=run_id, operation_group_id=group_id) for entry in entries]
                with decision_store.transaction(conn):
                    for state in ("fs_done", "db_done", "committed"):
                        decision_store.transition_operation_group(conn, group_id, state)
                decision_store.finish_actual_run(conn, run_id, success=True)
            except BaseException as exc:
                decision_store.finish_actual_run(conn, run_id, success=False, error=str(exc))
                raise
        finally:
            conn.close()
    return _after_mutation(state_db, {"revalidated": results, "group_id": group_id, "run_id": run_id,
                                      "backup_path": str(backup)})


def _after_mutation(state_db: Path, result: dict) -> dict:
    """Post-change Doctor and index outcome for a finished managed change.

    The change already committed; a Doctor issue or a failed index refresh
    is reported (job ``needs_review``) instead of a green "succeeded".
    The index refresh just ran the same full Doctor; when it found the DB
    clean and nothing has written since, that result stands.
    """
    conn = decision_store.connect_state_db(state_db)
    try:
        issues = decision_store.doctor_issues(conn, reuse_clean_result=True)
    finally:
        conn.close()
    result["doctor_issue_count"] = len(issues)
    problems = []
    if issues:
        problems.append(f"doctor:{issues[0]['kind']}")
    if result.get("index_updated") is False or result.get("house_index_synced") is False \
            or result.get("extension_index_synced") is False:
        problems.append("index_refresh_failed")
    if problems:
        result["_job_state"] = "needs_review"
        result["_job_message"] = "작업은 반영됐지만 확인 필요: " + ", ".join(problems)
    return result


def _quarantine_origin(conn, operation_id: int):
    row = conn.execute(
        """
        SELECT o.*, f.canonical_path AS file_path, f.source AS file_source,
               f.active AS file_active, f.current_fingerprint_id AS file_fingerprint_id,
               f.variant_id AS file_variant_id
        FROM operations AS o JOIN files AS f ON f.file_id = o.file_id
        WHERE o.operation_id = ?
        """,
        (int(operation_id),),
    ).fetchone()
    if row is None:
        raise KeyError(operation_id)
    return row


def _restore_preview(
    state_db: Path, *, house_dir: Path, operation_id: int,
    reference_file_id: str | None, verdict: str, note: str = "",
    destination_rel: str | None = None, preferred_copy: bool = False,
) -> dict:
    if not preferred_copy and verdict not in RESTORE_VERDICTS:
        raise ValueError("restore verdict must preserve distinct content")
    if preferred_copy and verdict is not None:
        raise ValueError("preferred-copy adoption is not a distinct-content decision")
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        origin = _quarantine_origin(conn, operation_id)
        blockers = []
        if origin["action"] not in QUARANTINE_ACTIONS or origin["state"] != "committed":
            blockers.append("not_committed_quarantine")
        if origin["purged_at"]:
            blockers.append("already_purged")
        if origin["file_active"] or origin["file_source"] != "quarantine":
            blockers.append("file_not_quarantined")
        quarantine_path = Path(origin["quarantine_path"] or origin["dest_path"] or "")
        verified_source = None
        source_identity_refreshed = False
        house_root = Path(house_dir).resolve()
        lexical_destination = None
        if destination_rel is None:
            lexical_destination = Path(origin["source_path"])
            destination = Path(origin["source_path"]).resolve()
            try:
                destination.relative_to(house_root)
            except ValueError:
                blockers.append("original_path_outside_house")
        else:
            relative = Path(str(destination_rel).strip())
            if (
                not str(destination_rel).strip()
                or relative.is_absolute()
                or ".." in relative.parts
                or not relative.parts
            ):
                blockers.append("invalid_explicit_destination")
                destination = house_root
            else:
                lexical_destination = house_root / relative
                destination = (house_root / relative).resolve()
                try:
                    destination.relative_to(house_root)
                except ValueError:
                    blockers.append("explicit_destination_outside_house")
        if lexical_destination is not None:
            from mutation_io import canonical_absolute_path

            lexical = canonical_absolute_path(lexical_destination)
            if os.path.islink(lexical):
                # Also a dangling link: resolve() named its missing target,
                # which the existence check below would call free.
                blockers.append("original_destination_occupied")
            elif lexical.parent.resolve() != lexical.parent:
                # A symlinked folder on the way could lead outside the house.
                blockers.append("destination_path_traverses_symlink")
        if conn.execute(
            "SELECT 1 FROM files WHERE canonical_path = ? AND file_id <> ? LIMIT 1",
            (decision_store.canonicalize_path(destination), origin["file_id"]),
        ).fetchone():
            # An inactive (purged/retired) row still owns this path; moving
            # the bytes first would end in a UNIQUE failure after fs_done.
            blockers.append("destination_path_registered")
        if not quarantine_path.is_file() or quarantine_path.is_symlink():
            blockers.append("quarantine_bytes_missing")
        elif (quarantine_path.stat().st_nlink != 1
              or (hasattr(os, "getuid") and quarantine_path.stat().st_uid != os.getuid())):
            blockers.append("quarantine_identity_stale")
        else:
            evidence = inspect_regular_file(quarantine_path)
            expected = (
                origin["destination_dev"], origin["destination_ino"],
                origin["destination_ctime_ns"], origin["destination_size"],
                origin["destination_mtime_ns"], origin["destination_sha256"],
            )
            actual = (
                evidence.dev, evidence.ino, evidence.ctime_ns, evidence.size,
                evidence.mtime_ns, evidence.sha256,
            )
            if expected[:2] + expected[3:] != actual[:2] + actual[3:]:
                # Same custody rule as purge (decision_store): a rolled-back
                # restore's re-created copy or a device-only remount drift.
                # The new plan and run pin the freshly verified identity.
                source_identity_refreshed = (
                    origin["file_path"] == str(quarantine_path)
                    and decision_store.quarantine_custody_matches(conn, origin["operation_id"], evidence)
                )
                if not source_identity_refreshed:
                    blockers.append("quarantine_identity_stale")
            verified_source = {
                "dev": evidence.dev, "ino": evidence.ino, "ctime_ns": evidence.ctime_ns,
                "size": evidence.size, "mtime_ns": evidence.mtime_ns, "sha256": evidence.sha256,
            }
        if destination.exists() or destination.is_symlink():
            blockers.append("original_destination_occupied")
        reference_file_id = reference_file_id or origin["keep_file_id"]
        reference = None
        if not reference_file_id:
            blockers.append("reference_file_required")
        else:
            try:
                reference = _file_row(conn, reference_file_id, active=True)
                _require_current_file(reference)
            except (KeyError, RuntimeError) as exc:
                blockers.append(f"invalid_reference:{exc}")
        file_row = _file_row(conn, origin["file_id"], active=False)
        if preferred_copy:
            for row in (file_row, reference):
                if row is not None and (row["protected"] or row["representative"] or row["variant_id"] is not None):
                    blockers.append("preferred_copy_requires_unmanaged_unprotected_pair")
        payload = {
            "operation_id": int(operation_id), "file_id": origin["file_id"],
            "fingerprint_id": origin["file_fingerprint_id"],
            "reference_file_id": reference_file_id,
            "reference_fingerprint_id": reference["current_fingerprint_id"] if reference else None,
            "verdict": verdict, "destination": str(destination),
            "destination_rel": str(destination_rel).strip() if destination_rel is not None else None,
            "note": note.strip(),
            "verified_source": {k: v for k, v in verified_source.items() if k != "ctime_ns"} if verified_source else None,
        }
        return {
            "version": "1.3.2", "kind": "quarantine_restore", "item_count": 1,
            "operation_id": int(operation_id), "source": _public_file(file_row),
            "reference": _public_file(reference) if reference else None,
            "quarantine_path": str(quarantine_path), "destination_path": str(destination),
            "verdict": verdict, "note": note.strip(), "blocked_reasons": blockers,
            "verified_source": verified_source,
            "source_identity_refreshed": source_identity_refreshed,
            "apply_available": not blockers, "plan_sha256": _hash(payload), "readonly": True,
        }
    finally:
        conn.close()


def restore_preview(
    state_db: Path, *, house_dir: Path, operation_id: int,
    reference_file_id: str | None, verdict: str, note: str = "",
    destination_rel: str | None = None,
) -> dict:
    return _restore_preview(
        state_db, house_dir=house_dir, operation_id=operation_id,
        reference_file_id=reference_file_id, verdict=verdict, note=note,
        destination_rel=destination_rel,
    )


def preferred_copy_preview(
    state_db: Path, *, house_dir: Path, operation_id: int,
    reference_file_id: str, destination_rel: str, source_sha256: str,
    reference_sha256: str, evidence_sha256: str, note: str,
) -> dict:
    """Pin an explicitly audited copy choice without asserting distinct works.

    This is an opt-in disposition, not an automatic duplicate/keep rule.
    The caller must preserve the displaced house copy with user_quarantine.
    """
    for digest in (source_sha256, reference_sha256, evidence_sha256):
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("preferred-copy approval requires full SHA256 evidence")
    if not note.strip():
        raise ValueError("preferred-copy approval requires a reviewed selection reason")
    plan = _restore_preview(
        state_db, house_dir=house_dir, operation_id=operation_id,
        reference_file_id=reference_file_id, verdict=None, note=note,
        destination_rel=destination_rel, preferred_copy=True,
    )
    if not plan.get("verified_source") or plan["verified_source"]["sha256"] != source_sha256:
        plan["blocked_reasons"].append("audited_source_SHA_changed")
    if plan.get("reference"):
        try:
            current = inspect_regular_file(plan["reference"]["canonical_path"])
        except (OSError, RuntimeError):
            # Missing, replaced by a symlink, or multiply linked: a blocker,
            # not an exception that aborts a whole batch plan.
            plan["blocked_reasons"].append("audited_reference_unreadable")
        else:
            if current.sha256 != reference_sha256:
                plan["blocked_reasons"].append("audited_reference_SHA_changed")
    plan.update(kind="audited_preferred_copy_restore", source_sha256=source_sha256,
                reference_sha256=reference_sha256, evidence_sha256=evidence_sha256)
    plan["apply_available"] = not plan["blocked_reasons"]
    plan["plan_sha256"] = _hash({
        "restore_plan_sha256": plan["plan_sha256"], "kind": plan["kind"],
        "source_sha256": source_sha256, "reference_sha256": reference_sha256,
        "evidence_sha256": evidence_sha256,
    })
    return plan


def _approval_evidence(approval: Mapping[str, object] | None) -> dict:
    """Batch approval of a stage-2 cleanup plan: who approved and from which AI opinion."""
    if not approval:
        return {"actor": "local_user"}
    missing = {"assessment_id", "batch_id", "cleanup_plan_sha256"} - set(approval)
    if missing:
        raise ValueError(f"cleanup approval is incomplete: {sorted(missing)}")
    return {
        "actor": "user_approval",
        "assessment_id": int(approval["assessment_id"]),
        "batch_id": str(approval["batch_id"]),
        "cleanup_plan_sha256": str(approval["cleanup_plan_sha256"]),
    }


def _restore_quarantine_file(
    conn, *, plan: Mapping[str, object], run_id: str,
    approval: Mapping[str, object] | None = None,
    replacement_intent: Mapping[str, object] | None = None,
) -> dict:
    preferred_copy = plan.get("kind") == "audited_preferred_copy_restore"
    if plan.get("kind") not in {"quarantine_restore", "audited_preferred_copy_restore"}:
        raise ValueError("unsupported quarantine restore disposition")
    if not plan.get("apply_available"):
        raise RuntimeError("restore plan is blocked")
    actual_run = decision_store.assert_active_actual_run(conn, run_id)
    origin = _quarantine_origin(conn, int(plan["operation_id"]))
    source = Path(str(plan["quarantine_path"]))
    destination = Path(str(plan["destination_path"]))
    reference = _file_row(conn, plan["reference"]["file_id"], active=True)
    if preferred_copy:
        candidate = _file_row(conn, origin["file_id"], active=False)
        if any(row["protected"] or row["representative"] or row["variant_id"] is not None for row in (candidate, reference)):
            raise RuntimeError("preferred-copy pair became managed or protected")
        if (inspect_regular_file(source).sha256 != plan["source_sha256"]
                or inspect_regular_file(reference["canonical_path"]).sha256 != plan["reference_sha256"]):
            raise RuntimeError("preferred-copy audited bytes changed")
    decision_store.assert_actual_run_path(actual_run, source, "temp_root")
    decision_store.assert_actual_run_path(actual_run, destination, "house_root")
    decision_store.assert_actual_run_path(actual_run, reference["canonical_path"], "house_root")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    source_evidence = inspect_regular_file(source)
    if plan.get("verified_source") is not None and not evidence_matches(
        source_evidence, FileEvidence(**plan["verified_source"])
    ):
        raise RuntimeError("restore verified quarantine identity changed")
    reference_evidence = inspect_regular_file(reference["canonical_path"])
    if approval and (
        reference["current_fingerprint_id"] != plan["reference"]["current_fingerprint_id"]
        or reference_evidence.sha256 != plan["reference"]["raw_sha256"]
    ):
        raise RuntimeError("restore approved reference changed")
    decision_store.assert_manifest_source(actual_run, source, "temp_root", source_evidence)
    decision_store.assert_manifest_source(actual_run, reference["canonical_path"], "house_root", reference_evidence)
    ensure_directory_nofollow(destination.parent)
    with decision_store.transaction(conn):
        operation_id = decision_store.create_operation(
            conn, run_id=run_id, action="user_quarantine_restore",
            source_path=str(source), dest_path=str(destination), file_id=origin["file_id"],
            keep_file_id=reference["file_id"], expected_size=source_evidence.size,
            expected_mtime_ns=source_evidence.mtime_ns,
            expected_fingerprint_id=origin["file_fingerprint_id"],
            expected_keep_fingerprint_id=reference["current_fingerprint_id"],
            parent_operation_id=origin["operation_id"], source_dev=source_evidence.dev,
            source_ino=source_evidence.ino, source_ctime_ns=source_evidence.ctime_ns,
            source_sha256=source_evidence.sha256,
        )
        if replacement_intent:
            import quarantine_pipeline
            # Bound to this restore operation, inside the managed lock and
            # after every preview/Doctor check: only this restore can owe
            # the second move of the replacement.
            quarantine_pipeline.record_replacement_intent(
                conn, {**replacement_intent["entry"], "restore_operation_id": operation_id},
                batch_id=replacement_intent["batch_id"],
            )
    def restore_guard():
        decision_store.assert_active_actual_run(conn, run_id)
        current_origin = _quarantine_origin(conn, int(plan["operation_id"]))
        if (
            current_origin["file_active"]
            or current_origin["file_source"] != "quarantine"
            or current_origin["file_fingerprint_id"]
            != plan["source"]["current_fingerprint_id"]
        ):
            raise RuntimeError("quarantine source changed before restore")
        current_reference = _file_row(conn, reference["file_id"], active=True)
        if (
            current_reference["current_fingerprint_id"]
            != reference["current_fingerprint_id"]
            or not evidence_matches(
                inspect_regular_file(reference["canonical_path"]),
                reference_evidence,
            )
        ):
            raise RuntimeError("restore reference changed before consume")

    destination_evidence = decision_store.copy_record_consume_operation(
        conn, operation_id, source, destination, source_evidence,
        guard=restore_guard,
    )
    with decision_store.transaction(conn):
        current = _quarantine_origin(conn, int(plan["operation_id"]))
        if current["file_fingerprint_id"] != plan["source"]["current_fingerprint_id"]:
            raise RuntimeError("quarantine fingerprint changed")
        conn.execute(
            """
            UPDATE files SET canonical_path = ?, source = 'house', active = 1,
                variant_id = NULL, assignment_state = 'unassigned', assignment_origin = NULL,
                protected = 0, dev = ?, ino = ?, ctime_ns = ?, size = ?, mtime_ns = ?
            WHERE file_id = ? AND active = 0
            """,
            (str(destination), destination_evidence.dev, destination_evidence.ino,
             destination_evidence.ctime_ns, destination_evidence.size,
             destination_evidence.mtime_ns, origin["file_id"]),
        )
        fingerprint_id = decision_store._clone_fingerprint_for_recovered_file(
            conn, origin["file_id"], destination, destination_evidence
        )
        conn.execute(
            "UPDATE files SET current_fingerprint_id = ? WHERE file_id = ?",
            (fingerprint_id, origin["file_id"]),
        )
        decision_store.upsert_file_analysis(conn, origin["file_id"], destination)
        _file_state(conn, origin["file_id"], run_id=run_id)
        decision_store.supersede_open_reviews_for_file(
            conn, origin["file_id"], reason="user_selected_restore"
        )
        decision_id = None
        if not preferred_copy:
            review_id = conn.execute(
                """
                INSERT INTO review_items(
                    candidate_file_id, reference_file_id, left_fingerprint_id,
                    right_fingerprint_id, classification, state, evidence_json
                ) VALUES (?, ?, ?, ?, 'user_restore_review', 'pending', ?)
                """,
                (origin["file_id"], reference["file_id"], fingerprint_id,
                 reference["current_fingerprint_id"], json.dumps({
                     "actor": "local_user", "human_disposition": "user_selected_restore",
                     "origin_operation_id": origin["operation_id"],
                     "plan_sha256": plan["plan_sha256"],
                     **_approval_evidence(approval),
                 }, ensure_ascii=False, sort_keys=True)),
            ).lastrowid
            decision_id = decision_store.apply_decision(
                conn, review_id=review_id, candidate_file_id=origin["file_id"],
                reference_file_id=reference["file_id"], verdict=plan["verdict"],
                variant_kind="other", note=plan["note"] or None,
                allowed_active_run_id=run_id,
            )
            conn.execute(
                "UPDATE decisions SET evidence_json = ? WHERE decision_id = ?",
                (json.dumps({
                    "actor": "local_user", "source": "quarantine_restore",
                    "origin_operation_id": origin["operation_id"],
                    "plan_sha256": plan["plan_sha256"],
                    **_approval_evidence(approval),
                }, ensure_ascii=False, sort_keys=True), decision_id),
            )
        decision_store.transition_operation(conn, operation_id, "db_done")
    with decision_store.transaction(conn):
        decision_store.transition_operation(conn, operation_id, "committed")
    return {"operation_id": operation_id, "decision_id": decision_id,
            "source_path": str(source), "dest_path": str(destination)}


def apply_restore(
    state_db: Path, *, house_dir: Path, temp_dir: Path, index_path: Path,
    operation_id: int, reference_file_id: str | None, verdict: str, note: str,
    confirm_count: int, confirm_plan_sha256: str, progress=None,
    destination_rel: str | None = None,
    approval: Mapping[str, object] | None = None,
    revalidate=None,
) -> dict:
    """``revalidate(plan)`` runs inside the root lock right before the
    managed restore and raises to stop it (stage-2 cleanup re-checks)."""
    from library_review import _refresh_review_index
    _approval_evidence(approval)
    with mutation_lock_for_roots(house_dir, temp_dir, "quarantine-restore-1.3.2"):
        plan = restore_preview(
            state_db, house_dir=house_dir, operation_id=operation_id,
            reference_file_id=reference_file_id, verdict=verdict, note=note,
            destination_rel=destination_rel,
        )
        if not plan["apply_available"]:
            raise RuntimeError("restore plan is blocked: " + ",".join(plan["blocked_reasons"]))
        if confirm_count != 1 or confirm_plan_sha256 != plan["plan_sha256"]:
            raise RuntimeError("restore confirmation is stale")
        if revalidate is not None:
            revalidate(plan)
        if approval:
            # The preview's confirmed fingerprint supplies the approved SHA.
            # The run manifest must not establish a new reference snapshot.
            reference = plan["reference"]
            if inspect_regular_file(reference["canonical_path"]).sha256 != reference["raw_sha256"]:
                raise RuntimeError("restore approved reference changed")
        conn = decision_store.connect_state_db(state_db)
        try:
            issues = decision_store.doctor_issues(conn)
            if issues:
                raise RuntimeError(f"doctor failed before restore: {issues[0]['kind']}")
            backup = decision_store.backup_state_db(conn, _backup_path(state_db, "quarantine_restore"))
            decision_store.issue_actual_run_token(conn, str(backup), house_dir=house_dir, temp_dir=temp_dir, reuse_preflight_doctor=True)
        finally:
            conn.close()
        run_id, manifest_path = decision_store.prepare_actual_run(
            state_db, house_dir, temp_dir,
            manifest_paths=[plan["quarantine_path"], plan["reference"]["canonical_path"]],
            preflight_receipt=decision_store.consume_preflight_validation_receipt(
                state_db, house_dir, temp_dir
            ),
        )
        try:
            conn = decision_store.connect_state_db(state_db)
            try:
                result = _restore_quarantine_file(conn, plan=plan, run_id=run_id, approval=approval)
                decision_store.finish_actual_run(conn, run_id, success=True)
            finally:
                conn.close()
        except BaseException as exc:
            conn = decision_store.connect_state_db(state_db)
            try:
                decision_store.finish_actual_run(conn, run_id, success=False, error=str(exc))
            finally:
                conn.close()
            raise
        if progress:
            progress(1, 1, plan["source"]["name"])
        try:
            index = _refresh_review_index(
                state_db=state_db, house_dir=house_dir, index_path=index_path,
                temp_dir=temp_dir,
            )
        except Exception as exc:
            index = {"index_updated": False, "house_index_synced": False,
                     "warning": f"복원은 완료됐지만 index 갱신에 실패했습니다: {exc}"}
        return _after_mutation(state_db, {**result, "run_id": run_id, "manifest_path": manifest_path,
                "backup_path": str(backup), **index})


def apply_preferred_copy(
    state_db: Path, *, house_dir: Path, temp_dir: Path, index_path: Path,
    operation_id: int, reference_file_id: str, destination_rel: str,
    source_sha256: str, reference_sha256: str, evidence_sha256: str, note: str,
    confirm_plan_sha256: str,
    displaced_dir_name: str = "replaced_after_ai_audit",
    displaced_item_state: Mapping[str, object] | None = None,
    revalidate=None,
    replacement_intent: Mapping[str, object] | None = None,
) -> dict:
    """Run the documented audited preferred-copy replacement end to end.

    Composition of the existing managed steps only: ``preferred_copy_preview``
    pins both SHAs and the review evidence, ``_restore_quarantine_file``
    journals ``user_quarantine_restore`` and ``user_quarantine`` preserves the
    displaced house copy with the restore as its keep origin. Nothing is
    overwritten or permanently deleted, and no relation decision is created.
    """
    from library_review import _refresh_review_index
    with mutation_lock_for_roots(house_dir, temp_dir, "preferred-copy"):
        plan = preferred_copy_preview(
            state_db, house_dir=house_dir, operation_id=operation_id,
            reference_file_id=reference_file_id, destination_rel=destination_rel,
            source_sha256=source_sha256, reference_sha256=reference_sha256,
            evidence_sha256=evidence_sha256, note=note,
        )
        if not plan["apply_available"]:
            raise RuntimeError("preferred-copy plan is blocked: " + ",".join(plan["blocked_reasons"]))
        if confirm_plan_sha256 != plan["plan_sha256"]:
            raise RuntimeError("preferred-copy confirmation is stale")
        if revalidate is not None:
            revalidate(plan)
        conn = decision_store.connect_state_db(state_db)
        try:
            issues = decision_store.doctor_issues(conn)
            if issues:
                raise RuntimeError(f"doctor failed before preferred copy: {issues[0]['kind']}")
            backup = decision_store.backup_state_db(conn, _backup_path(state_db, "preferred_copy"))
            decision_store.issue_actual_run_token(conn, str(backup), house_dir=house_dir, temp_dir=temp_dir, reuse_preflight_doctor=True)
        finally:
            conn.close()
        run_id, manifest_path = decision_store.prepare_actual_run(
            state_db, house_dir, temp_dir,
            manifest_paths=[plan["quarantine_path"], plan["reference"]["canonical_path"]],
            preflight_receipt=decision_store.consume_preflight_validation_receipt(
                state_db, house_dir, temp_dir
            ),
        )
        try:
            conn = decision_store.connect_state_db(state_db)
            try:
                with mutation_lock(conn, f"preferred_copy:{run_id}", run_id=run_id):
                    adopted = _restore_quarantine_file(
                        conn, plan=plan, run_id=run_id, replacement_intent=replacement_intent)
                    origin = _quarantine_origin(conn, int(operation_id))
                    displaced = user_quarantine(
                        conn, source_file_id=reference_file_id, keep_file_id=origin["file_id"],
                        quarantine_dir=Path(temp_dir) / "trash_bin" / displaced_dir_name,
                        run_id=run_id, keep_origin_operation_id=adopted["operation_id"],
                        reason="audited_preferred_copy",
                        quarantine_item_state=dict(displaced_item_state) if displaced_item_state else None,
                    )
                decision_store.finish_actual_run(conn, run_id, success=True)
            finally:
                conn.close()
        except BaseException as exc:
            conn = decision_store.connect_state_db(state_db)
            try:
                decision_store.finish_actual_run(conn, run_id, success=False, error=str(exc))
            finally:
                conn.close()
            raise
        try:
            index = _refresh_review_index(
                state_db=state_db, house_dir=house_dir, index_path=index_path, temp_dir=temp_dir,
            )
        except Exception as exc:
            index = {"index_updated": False, "house_index_synced": False,
                     "warning": f"교체는 완료됐지만 index 갱신에 실패했습니다: {exc}"}
        return _after_mutation(state_db, {"restore_operation_id": adopted["operation_id"], "adopted_path": adopted["dest_path"],
                "displaced_operation_id": displaced["operation_id"],
                "displaced_path": displaced["dest_path"], "run_id": run_id,
                "manifest_path": manifest_path, "backup_path": str(backup), **index})


def complete_preferred_copy(
    state_db: Path, *, house_dir: Path, temp_dir: Path, index_path: Path,
    displaced_file_id: str, displaced_sha256: str, adopted_file_id: str, adopted_sha256: str,
    displaced_item_state: Mapping[str, object] | None = None, revalidate=None,
    displaced_dir_name: str = "replaced_after_ai_audit",
) -> dict:
    """Finish an approved replacement whose adopted copy was already restored.

    The second move of ``apply_preferred_copy`` (preserving the displaced
    house copy with ``user_quarantine``) is run on its own, after both copies
    are re-checked by SHA. Nothing is overwritten or permanently deleted.
    """
    from library_review import _refresh_review_index
    with mutation_lock_for_roots(house_dir, temp_dir, "preferred-copy-resume"):
        conn = decision_store.connect_state_db_readonly(state_db)
        try:
            displaced = _file_row(conn, displaced_file_id, active=True)
            adopted = _file_row(conn, adopted_file_id, active=True)
        finally:
            conn.close()
        for row, sha in ((displaced, displaced_sha256), (adopted, adopted_sha256)):
            if row["source"] != "house" or inspect_regular_file(row["canonical_path"]).sha256 != sha:
                raise RuntimeError("preferred-copy resume: a copy changed since the approved plan")
            if row["protected"] or row["representative"] or row["variant_id"] is not None:
                # Same rule as preferred_copy_preview: never displace managed copies.
                raise RuntimeError("preferred-copy resume: a copy became managed or protected")
        if revalidate is not None:
            revalidate({"displaced_file_id": displaced_file_id, "adopted_file_id": adopted_file_id})
        conn = decision_store.connect_state_db(state_db)
        try:
            issues = decision_store.doctor_issues(conn)
            if issues:
                raise RuntimeError(f"doctor failed before preferred-copy resume: {issues[0]['kind']}")
            backup = decision_store.backup_state_db(conn, _backup_path(state_db, "preferred_copy_resume"))
            decision_store.issue_actual_run_token(conn, str(backup), house_dir=house_dir, temp_dir=temp_dir, reuse_preflight_doctor=True)
        finally:
            conn.close()
        run_id, manifest_path = decision_store.prepare_actual_run(
            state_db, house_dir, temp_dir,
            manifest_paths=[displaced["canonical_path"], adopted["canonical_path"]],
            preflight_receipt=decision_store.consume_preflight_validation_receipt(
                state_db, house_dir, temp_dir
            ),
        )
        try:
            conn = decision_store.connect_state_db(state_db)
            try:
                with mutation_lock(conn, f"preferred_copy_resume:{run_id}", run_id=run_id):
                    result = user_quarantine(
                        conn, source_file_id=displaced_file_id, keep_file_id=adopted_file_id,
                        quarantine_dir=Path(temp_dir) / "trash_bin" / displaced_dir_name,
                        run_id=run_id, reason="audited_preferred_copy",
                        quarantine_item_state=dict(displaced_item_state) if displaced_item_state else None,
                    )
                decision_store.finish_actual_run(conn, run_id, success=True)
            finally:
                conn.close()
        except BaseException as exc:
            conn = decision_store.connect_state_db(state_db)
            try:
                decision_store.finish_actual_run(conn, run_id, success=False, error=str(exc))
            finally:
                conn.close()
            raise
        try:
            index = _refresh_review_index(
                state_db=state_db, house_dir=house_dir, index_path=index_path, temp_dir=temp_dir,
            )
        except Exception as exc:
            index = {"index_updated": False, "house_index_synced": False,
                     "warning": f"교체 마무리는 완료됐지만 index 갱신에 실패했습니다: {exc}"}
        return _after_mutation(state_db, {"displaced_operation_id": result["operation_id"], "displaced_path": result["dest_path"],
                "run_id": run_id, "manifest_path": manifest_path, "backup_path": str(backup), **index})


def purge_preview(state_db: Path, *, operation_ids: Sequence[int]) -> dict:
    from dedup_recover import _validate_purge_candidate
    selected = sorted({int(value) for value in operation_ids})
    if not selected or len(selected) > MAX_PURGE_BATCH:
        raise ValueError(f"purge batch must contain 1..{MAX_PURGE_BATCH} operations")
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        placeholders = ",".join("?" for _ in selected)
        rows = conn.execute(
            f"""
            SELECT o.operation_id, o.action, o.quarantine_path, o.dest_path,
                   o.created_at, o.keep_file_id, o.expected_fingerprint_id,
                   o.expected_keep_fingerprint_id, o.expected_size,
                   o.expected_mtime_ns, o.state, o.purged_at,
                   o.destination_dev AS parent_dev, o.destination_ino AS parent_ino,
                   o.destination_ctime_ns AS parent_ctime_ns,
                   o.destination_size AS parent_size,
                   o.destination_mtime_ns AS parent_mtime_ns,
                   o.destination_sha256 AS parent_sha256,
                   f.file_id, f.protected, f.canonical_path AS file_path,
                   f.active AS file_active, f.source AS file_source,
                   keep.canonical_path AS keep_path
            FROM operations AS o JOIN files AS f ON f.file_id = o.file_id
            LEFT JOIN files AS keep ON keep.file_id = o.keep_file_id
            WHERE o.operation_id IN ({placeholders})
            ORDER BY o.operation_id
            """,
            selected,
        ).fetchall()
        blockers = []
        if len(rows) != len(selected):
            blockers.append("operation_not_found")
        # Merge originals are purged only when the adoption's proof holds again.
        merged = {r[0]: (r[1], r[2]) for r in conn.execute(
            f"SELECT operation_id, state_reason, current_keep_file_id FROM quarantine_items "
            f"WHERE operation_id IN ({placeholders}) AND state_reason LIKE 'user_approval:merge:%'",
            selected)} if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'quarantine_items'").fetchone() else {}
        items, total_size = [], 0
        for row in rows:
            path = Path(row["quarantine_path"] or row["dest_path"] or "")
            item_blockers = []
            if row["action"] not in QUARANTINE_ACTIONS or row["state"] != "committed":
                item_blockers.append("not_committed_quarantine")
            if row["purged_at"]:
                item_blockers.append("already_purged")
            if row["file_active"] or row["file_source"] != "quarantine":
                item_blockers.append("file_not_quarantined")
            if row["protected"]:
                item_blockers.append("protected")
            evidence = keep_evidence = validated_keep_path = None
            size = 0
            if not path.is_file() or path.is_symlink():
                item_blockers.append("quarantine_bytes_missing")
            else:
                try:
                    evidence = inspect_regular_file(path)
                    size = evidence.size
                    _, _, validated_keep_path = _validate_purge_candidate(conn, row)
                    if validated_keep_path is not None:
                        keep_evidence = inspect_regular_file(validated_keep_path)
                except (OSError, RuntimeError) as exc:
                    item_blockers.append(f"safety_revalidation_failed:{exc}")
            if not item_blockers and row["operation_id"] in merged:
                import merge_candidates

                reason, current_keep = merged[row["operation_id"]]
                item_blockers += merge_candidates.purge_problems(
                    conn, state_db, reason, file_id=row["file_id"], quarantine_path=path,
                    keep_file_id=current_keep or row["keep_file_id"])
            blockers.extend(f"{row['operation_id']}:{value}" for value in item_blockers)
            total_size += size
            items.append({"operation_id": row["operation_id"], "file_id": row["file_id"],
                          "name": path.name, "path": str(path), "size": size,
                          "keep_path": (
                              str(validated_keep_path)
                              if not item_blockers and validated_keep_path is not None
                              else row["keep_path"]
                          ),
                          "age_days": (max(0, int((datetime.now().timestamp() - evidence.mtime_ns / 1e9) // 86400))
                                       if evidence is not None else None),
                          "evidence": _evidence_fields(evidence),
                          "keep_evidence": _evidence_fields(keep_evidence),
                          "blocked_reasons": item_blockers})
        # The confirmation binds what will be deleted and what proves it safe:
        # each quarantine file's identity/bytes and the keep that survives.
        payload = {"operation_ids": selected, "items": [
            (item["operation_id"], item["file_id"], item["path"], item["evidence"],
             item["keep_path"], item["keep_evidence"])
            for item in items
        ]}
        return {"version": "1.3.2", "kind": "quarantine_purge", "item_count": len(items),
                "total_size": total_size, "items": items,
                "blocked_reasons": blockers, "apply_available": not blockers,
                "plan_sha256": _hash(payload), "irreversible": True, "readonly": True}
    finally:
        conn.close()


def _evidence_fields(evidence):
    if evidence is None:
        return None
    return {"dev": evidence.dev, "ino": evidence.ino, "size": evidence.size,
            "mtime_ns": evidence.mtime_ns, "sha256": evidence.sha256}


def apply_purge(
    state_db: Path, *, house_dir: Path, temp_dir: Path, operation_ids: Sequence[int],
    confirm_count: int, confirm_plan_sha256: str, progress=None, revalidate=None,
) -> dict:
    """``revalidate(plan)`` runs inside the root lock before any deletion."""
    with mutation_lock_for_roots(house_dir, temp_dir, "quarantine-purge-1.3.2"):
        plan = purge_preview(state_db, operation_ids=operation_ids)
        if not plan["apply_available"]:
            raise RuntimeError("purge plan is blocked: " + ",".join(plan["blocked_reasons"]))
        if confirm_count != plan["item_count"] or confirm_plan_sha256 != plan["plan_sha256"]:
            raise RuntimeError("purge confirmation is stale or incomplete")
        if revalidate is not None:
            revalidate(plan)
        conn = decision_store.connect_state_db(state_db)
        try:
            issues = decision_store.doctor_issues(conn)
            if issues:
                raise RuntimeError(f"doctor failed before purge: {issues[0]['kind']}")
            backup = decision_store.backup_state_db(conn, _backup_path(state_db, "quarantine_purge"))
            decision_store.issue_actual_run_token(conn, str(backup), house_dir=house_dir, temp_dir=temp_dir, reuse_preflight_doctor=True)
        finally:
            conn.close()
        manifest_paths = [item["path"] for item in plan["items"]]
        manifest_paths.extend(
            item["keep_path"] for item in plan["items"]
            if item.get("keep_path") and item["keep_path"] not in manifest_paths
        )
        run_id, manifest_path = decision_store.prepare_actual_run(
            state_db, house_dir, temp_dir, manifest_paths=manifest_paths,
            preflight_receipt=decision_store.consume_preflight_validation_receipt(
                state_db, house_dir, temp_dir
            ),
        )
        purged = []
        try:
            current_plan = purge_preview(state_db, operation_ids=operation_ids)
            if not current_plan["apply_available"] or current_plan["plan_sha256"] != plan["plan_sha256"]:
                raise RuntimeError("purge safety evidence changed after activation")
            conn = decision_store.connect_state_db(state_db)
            try:
                with mutation_lock(conn, f"quarantine_purge:{run_id}", run_id=run_id):
                    actual_run = decision_store.assert_active_actual_run(conn, run_id)
                    for index, item in enumerate(plan["items"], start=1):
                        parent = _quarantine_origin(conn, item["operation_id"])
                        path = Path(item["path"])
                        evidence = inspect_regular_file(path)
                        if _evidence_fields(evidence) != item["evidence"]:
                            raise RuntimeError(f"purge target changed after confirmation: {path.name}")
                        decision_store.assert_actual_run_path(actual_run, path, "temp_root")
                        decision_store.assert_manifest_source(actual_run, path, "temp_root", evidence)
                        if item.get("keep_path"):
                            keep_evidence = inspect_regular_file(item["keep_path"])
                            decision_store.assert_actual_run_path(actual_run, item["keep_path"], "house_root")
                            decision_store.assert_manifest_source(
                                actual_run, item["keep_path"], "house_root", keep_evidence
                            )
                        with decision_store.transaction(conn):
                            purge_operation_id = decision_store.create_operation(
                                conn, run_id=run_id, action="quarantine_purge",
                                source_path=str(path), file_id=parent["file_id"],
                                keep_file_id=parent["keep_file_id"], expected_size=evidence.size,
                                expected_mtime_ns=evidence.mtime_ns,
                                expected_fingerprint_id=parent["expected_fingerprint_id"],
                                expected_keep_fingerprint_id=parent["expected_keep_fingerprint_id"],
                                parent_operation_id=parent["operation_id"], source_dev=evidence.dev,
                                source_ino=evidence.ino, source_ctime_ns=evidence.ctime_ns,
                                source_sha256=evidence.sha256,
                            )
                        unlink_owned(path, expected=evidence)
                        with decision_store.transaction(conn):
                            decision_store.transition_operation(conn, purge_operation_id, "fs_done")
                        with decision_store.transaction(conn):
                            conn.execute("UPDATE operations SET purged_at = CURRENT_TIMESTAMP WHERE operation_id = ?", (parent["operation_id"],))
                            decision_store.transition_operation(conn, purge_operation_id, "db_done")
                        with decision_store.transaction(conn):
                            decision_store.transition_operation(conn, purge_operation_id, "committed")
                        purged.append({"operation_id": parent["operation_id"], "path": str(path), "size": item["size"]})
                        if progress:
                            progress(index, plan["item_count"], item["name"])
                decision_store.finish_actual_run(conn, run_id, success=True)
                post_issues = decision_store.doctor_issues(conn)
            finally:
                conn.close()
        except BaseException as exc:
            conn = decision_store.connect_state_db(state_db)
            try:
                decision_store.finish_actual_run(conn, run_id, success=False, error=str(exc))
            finally:
                conn.close()
            raise
        result = {"run_id": run_id, "manifest_path": manifest_path, "backup_path": str(backup),
                  "purged": purged, "purged_count": len(purged), "released_bytes": sum(item["size"] for item in purged),
                  "doctor_issue_count": len(post_issues)}
        if post_issues:
            # The bytes are gone either way; the job reports it for review.
            result["_job_state"] = "needs_review"
            result["_job_message"] = "영구 삭제는 반영됐지만 Doctor 검토가 필요합니다"
            result["doctor_first_issue"] = post_issues[0]["kind"]
        return result
