"""Stage 3: demote the sweep's duplicate candidates to open review relations.

Stage 3 neither judges nor disposes (2026-12-03 user decision). Each sweep
pair that still calls for an action becomes an open ``review_items`` row
between the two active files; stage 2 judges it and carries it out
(``review_evidence.py`` gather/coverage, then ``review_batch.py`` decide,
discard, accept or merge with one batch approval). Files stay where they
are: nothing is moved, quarantined or deleted here.

A pair is skipped when either file left the active house or changed since
the sweep read it (raw SHA), or when the pair already has an open relation.
"""

from __future__ import annotations

import json
from pathlib import Path

import decision_store
from mutation_io import mutation_lock_for_roots
from quarantine_review import QuarantineReviewError

TOOL_VERSION = "stage3-hold-1"
CLASSIFICATION = "sweep_candidate"
# Pairs that call for an action. A carried verdict (approved_pending,
# pending_followup) is shown to the stage-2 AI as evidence, not executed.
HOLD_CATEGORIES = ("needs_ai", "auto_one_copy", "approved_pending", "pending_followup")
REPORT_KINDS = ("stage3_sweep_inventory", "stage2_recall_inventory")


def _current(conn, file_id):
    return conn.execute(
        "SELECT f.active, f.source, fp.raw_sha256 FROM files f "
        "LEFT JOIN fingerprints fp ON fp.fingerprint_id = f.current_fingerprint_id WHERE f.file_id = ?",
        (file_id,),
    ).fetchone()


def _open_relation(conn, left, right):
    return conn.execute(
        "SELECT review_id FROM review_items WHERE state IN ('pending', 'deferred') "
        "AND ((candidate_file_id = ? AND reference_file_id = ?) "
        "  OR (candidate_file_id = ? AND reference_file_id = ?)) LIMIT 1",
        (left, right, right, left),
    ).fetchone()


def hold_plan(conn, report):
    """Which sweep pairs open a relation, and why the others do not (read-only)."""
    if report.get("kind") not in REPORT_KINDS or not isinstance(report.get("pairs"), list):
        raise QuarantineReviewError("expected a sweep report with pairs (not --summary)")
    opened, skipped = [], []
    for pair in report["pairs"]:
        if pair.get("category") not in HOLD_CATEGORIES:
            continue
        left, right = pair["left_file_id"], pair["right_file_id"]
        key = {"left_file_id": left, "right_file_id": right, "category": pair["category"]}
        reason = None
        for file_id, expected in ((left, pair["left_raw_sha256"]), (right, pair["right_raw_sha256"])):
            row = _current(conn, file_id)
            if row is None or not row["active"] or row["source"] != "house":
                reason = f"not_active_house:{file_id}"
                break
            if row["raw_sha256"] != expected:
                reason = f"changed_since_sweep:{file_id}"
                break
        if reason is None and _open_relation(conn, left, right):
            reason = "open_relation_exists"
        if reason:
            skipped.append({**key, "reason": reason})
            continue
        evidence = {
            "source": "stage3_sweep", "tool_version": TOOL_VERSION,
            "inventory_sha256": report.get("inventory_sha256"),
            "category": pair["category"], "reasons": pair.get("reasons", []),
            "sources": pair.get("sources", []), "maps": pair.get("maps"),
            "raw_sha256": {left: pair["left_raw_sha256"], right: pair["right_raw_sha256"]},
        }
        if pair.get("verdict"):
            # An earlier AI verdict on these bytes: evidence for the new read.
            evidence["prior_verdict"] = {"verdict": pair["verdict"], "assessment_id": pair.get("assessment_id")}
        opened.append({**key, "evidence": evidence})
    return {"kind": "stage3_hold_plan", "opened": opened, "skipped": skipped,
            "counts": {"open": len(opened), "skipped": len(skipped)}}


def hold(state_db, report_path, *, house_dir, temp_dir, dry_run=False):
    """Open a review relation for every actionable sweep pair (DB only)."""
    report = json.loads(Path(report_path).read_text(encoding="utf-8"))
    if dry_run:
        conn = decision_store.connect_state_db_readonly(state_db)
        try:
            return hold_plan(conn, report)
        finally:
            conn.close()
    with mutation_lock_for_roots(house_dir, temp_dir, "stage3-hold"):
        conn = decision_store.connect_state_db(state_db)
        try:
            plan = hold_plan(conn, report)
            backup = decision_store.managed_cli_preflight(conn, "stage3-hold") if plan["opened"] else None
            review_ids = []
            for entry in plan["opened"]:
                review_ids.append(decision_store.add_review_item(
                    conn, candidate_file_id=entry["left_file_id"], reference_file_id=entry["right_file_id"],
                    classification=CLASSIFICATION,
                    evidence_json=json.dumps(entry["evidence"], ensure_ascii=False, sort_keys=True),
                ))
        finally:
            conn.close()
    return {"kind": "stage3_hold_result", "backup_path": str(backup) if backup else None,
            "review_ids": review_ids, "counts": plan["counts"], "skipped": plan["skipped"],
            "next": "Stage 2: review_evidence.py gather, then review_batch.py plan/apply."
            if review_ids else None}
