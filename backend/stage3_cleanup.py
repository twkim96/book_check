"""Stage 3: record sweep verdicts, build and apply the approved plan.

``assess`` records one sweep batch (``periodic_sweep``): AI verdicts on file
pairs and on deferred quarantine operations, plus the machine
``auto_one_copy`` pairs, after one DB backup, under the root lock. ``plan`` is
read-only: it re-hashes every file it would act on, re-proves automatic pairs
with the ordered-body rule, applies the cross-pair rules and runs the managed
previews. ``apply`` delegates each step to an existing managed path
(relation, user quarantine, and the stage-2 plan for operations) and never
moves a file itself. Relations and quarantines it makes carry
``actor=user_approval`` with the batch and assessment, so a later sweep may
judge them again (decision 6). See docs/design/stage3-sweep.md.
"""
from __future__ import annotations

import json
from pathlib import Path

import decision_store
import policy_manifest
import quarantine_cleanup
import quarantine_pipeline
import quarantine_review
import stage3_sweep
from mutation_io import inspect_regular_file, mutation_lock_for_roots
from quarantine_review import QuarantineReviewError

TOOL_VERSION = "stage3-cleanup-1"
POLICY_VERSION = policy_manifest.SWEEP_JUDGMENT_VERSION
FILE_PAIR_VERDICTS = frozenset({
    "one_copy_ok", "both_preserve_variant", "distinct_work", "merge_needed",
    "foreign_insert", "technical_unresolved", "human_needed",
})
RELATION_VERDICTS = {"both_preserve_variant": "same_work_distinct_variant", "distinct_work": "distinct_work"}
HOLD_VERDICTS = frozenset({"merge_needed", "foreign_insert"})
HUMAN_VERDICTS = frozenset({"technical_unresolved", "human_needed"})
QUARANTINE_SUBDIR = "sweep_one_copy"
_JUDGEABLE = ("needs_ai", "auto_one_copy")


def _pair_key(left, right):
    return (left, right) if left < right else (right, left)


# ------------------------------------------------------------------ assess

def _validate_pair(entry, pair):
    left, right = entry.get("left_file_id"), entry.get("right_file_id")
    label = f"{left}/{right}"
    if pair is None or pair["category"] not in _JUDGEABLE:
        raise QuarantineReviewError(f"{label}: not a sweep pair awaiting a verdict")
    shas = {pair["left_file_id"]: pair["left_raw_sha256"], pair["right_file_id"]: pair["right_raw_sha256"]}
    if {left: entry.get("left_raw_sha256"), right: entry.get("right_raw_sha256")} != shas:
        raise QuarantineReviewError(f"{label}: file SHA changed since the AI read it")
    verdict = entry.get("verdict")
    if verdict not in FILE_PAIR_VERDICTS:
        raise QuarantineReviewError(f"{label}: invalid file-pair verdict {verdict!r}")
    if not str(entry.get("reason") or "").strip():
        raise QuarantineReviewError(f"{label}: reason is required")
    preferred = entry.get("preferred_file_id")
    if preferred not in (None, left, right):
        raise QuarantineReviewError(f"{label}: preferred file is not part of the pair")
    if verdict == "one_copy_ok" and preferred is None:
        raise QuarantineReviewError(f"{label}: one_copy_ok must name the copy to keep")
    if verdict == "human_needed":
        # A person decides once, from a question and its choices, not by
        # re-reading the pair.
        options = entry.get("options")
        if not str(entry.get("question") or "").strip() or not isinstance(options, list) or len(options) < 2:
            raise QuarantineReviewError(f"{label}: human_needed needs a question and at least two options")
    if entry.get("evidence_path"):
        if not quarantine_cleanup._is_sha(entry.get("evidence_sha256")):
            raise QuarantineReviewError(f"{label}: evidence path needs its SHA")
        from review_routing import _valid_evidence
        if not _valid_evidence(entry["evidence_path"], entry["evidence_sha256"]):
            raise QuarantineReviewError(f"{label}: evidence file missing or SHA mismatch")
    return verdict, preferred


def _reason_text(entry):
    reason = str(entry["reason"]).strip()
    if entry.get("verdict") == "human_needed":
        reason += " || 질문: " + str(entry["question"]).strip() + " || 선택지: " + " / ".join(
            str(option).strip() for option in entry["options"])
    return reason


def _validate_volume_entries(entries, cases):
    """AI volume-grouping plans for review_required volume cases of the sweep."""
    by_id = {case["case_id"]: case for case in cases}
    plans, seen = [], set()
    for entry in entries:
        case = by_id.get(entry["volume_case_id"])
        if case is None or entry["volume_case_id"] in seen:
            raise QuarantineReviewError(f"{entry['volume_case_id']}: not a volume case of this sweep")
        seen.add(entry["volume_case_id"])
        if entry.get("source_revision") != case["source_revision"]:
            raise QuarantineReviewError(f"{entry['volume_case_id']}: the volume case changed since it was read")
        selected = entry.get("selected_file_ids")
        known = set(case["file_ids"])
        if selected is not None and (not isinstance(selected, list) or len(selected) < 2 or set(selected) - known):
            raise QuarantineReviewError(f"{entry['volume_case_id']}: selected files must be at least two case files")
        if not str(entry.get("reason") or "").strip():
            raise QuarantineReviewError(f"{entry['volume_case_id']}: reason is required")
        plans.append({k: entry.get(k) for k in (
            "volume_case_id", "source_revision", "selected_file_ids", "target_folder_name",
            "allow_duplicate_coordinates", "allow_side_story_without_two_main_coordinates", "reason")})
    return plans


def assess(state_db, cache_path, batch_path, *, house_dir, temp_dir, backup_dir=None):
    """Record one sweep batch of verdicts (DB only)."""
    batch = quarantine_cleanup._load_json(batch_path)
    if batch.get("kind") != "sweep_assessments":
        raise QuarantineReviewError("batch kind must be 'sweep_assessments'")
    entries = batch.get("assessments")
    if not isinstance(entries, list):
        raise QuarantineReviewError("batch assessments must be a list")
    if not batch.get("inventory_sha256"):
        raise QuarantineReviewError("the sweep inventory SHA the verdicts were made on is required")
    source = batch.get("source", "sweep")
    if source not in ("sweep", "recall"):
        raise QuarantineReviewError("batch source must be 'sweep' or 'recall'")
    max_title_group = int(batch.get("max_title_group") or stage3_sweep.MAX_TITLE_GROUP)
    volume_entries = [e for e in entries if e.get("volume_case_id")]
    entries = [e for e in entries if not e.get("volume_case_id")]
    pair_entries = [e for e in entries if e.get("operation_id") is None]
    op_entries = [e for e in entries if e.get("operation_id") is not None]
    keys = [_pair_key(e.get("left_file_id") or "", e.get("right_file_id") or "") for e in pair_entries]
    if len(set(keys)) != len(keys) or len({e["operation_id"] for e in op_entries}) != len(op_entries):
        raise QuarantineReviewError("each pair or operation may appear once per batch")
    state_db = Path(state_db)
    with mutation_lock_for_roots(house_dir, temp_dir, "stage3-assess"):
        report = stage3_sweep.sweep_report(state_db, cache_path, recall=source == "recall",
                                           max_title_group=max_title_group, house_dir=house_dir)
        if report["inventory_sha256"] != batch["inventory_sha256"]:
            raise QuarantineReviewError("sweep inventory changed since the verdicts were made; re-run sweep")
        pairs = {(p["left_file_id"], p["right_file_id"]): p for p in report["pairs"]}
        validated_pairs = []
        for entry, key in zip(pair_entries, keys):
            normalized = dict(entry, left_file_id=key[0], right_file_id=key[1])
            validated_pairs.append((normalized, *_validate_pair(normalized, pairs.get(key))))
        deferred = {op["operation_id"] for op in report["quarantine_ops"]}
        volume_plans = _validate_volume_entries(volume_entries, report.get("volume_cases") or [])
        conn = decision_store.connect_state_db(state_db)
        try:
            decision_store.validate_schema(conn)
            quarantine_cleanup._assert_quiet(conn)
            _, items = quarantine_review.build_items(
                conn, hash_files=True, operation_ids=sorted(deferred)) if deferred else (None, [])
            by_op = {}
            for item in items:
                # Deferred to this sweep (decision 5): judged here like stage 2.
                by_op[item["operation_id"]] = dict(item, category="needs_ai") \
                    if item["category"] == "sweep_deferred" else item
            validated_ops = []
            for entry in op_entries:
                if entry["operation_id"] not in deferred:
                    raise QuarantineReviewError(f"{entry['operation_id']}: not deferred to this sweep")
                validated_ops.append((entry, *quarantine_cleanup._validate_assessment(
                    entry, by_op.get(entry["operation_id"]))))
            judged = {key for key in keys}
            # Verdicts already recorded on these bytes but not yet carried out
            # (both copies still active): executed by this batch's plan.
            carried = sorted(p["assessment_id"] for p in report["pairs"]
                             if p["category"] == "approved_pending" and p["assessment_id"] is not None)
            auto_pairs = [
                [p["left_file_id"], p["right_file_id"], p["left_raw_sha256"], p["right_raw_sha256"]]
                for p in report["pairs"]
                if p["category"] == "auto_one_copy" and (p["left_file_id"], p["right_file_id"]) not in judged
            ]
            batch_id = quarantine_pipeline.new_batch_id("periodic_sweep")
            backup_root = Path(backup_dir) if backup_dir else state_db.parent / "backups"
            backup = decision_store.backup_state_db(conn, backup_root / f"before_{batch_id}.sqlite3")
            recorded = []
            with decision_store.transaction(conn):
                quarantine_pipeline.create_batch(
                    conn, kind="periodic_sweep", batch_id=batch_id,
                    tool_version=TOOL_VERSION, policy_version=POLICY_VERSION,
                    inventory_sha256=report["inventory_sha256"],
                    scope={
                        "assessment_file": str(batch_path), "backup_path": str(backup),
                        "policy_set_id": report["policy"]["policy_set_id"],
                        "detection_policy_id": report["policy"]["detection_policy_id"],
                        "sweep_counts": report["counts"], "coverage": report["coverage"],
                        "auto_pairs": auto_pairs, "source": source,
                        "carried_assessments": carried, "volume_plans": volume_plans,
                        "max_title_group": max_title_group,
                        "watermark": report["watermark"],
                        # What this sweep found but did not finish: while any
                        # remains, the watermark is not advanced (apply).
                        "residue": {
                            "unjudged_pairs": sum(1 for p in report["pairs"] if p["category"] == "needs_ai"
                                                  and (p["left_file_id"], p["right_file_id"]) not in judged),
                            "blocked_pairs": report["counts"].get("blocked", 0),
                            # Never-attempted maps only; files the backfill could
                            # not map are read by the AI instead (unmappable).
                            "unmapped_files": report["coverage"].get("unmapped_files", 0),
                            "title_group_overflow": report["coverage"].get("title_group_overflow", 0),
                            "unjudged_quarantine_ops": len(deferred - {e["operation_id"] for e in op_entries}),
                        },
                    },
                    db_identity={"schema": decision_store.SCHEMA_VERSION, "path": str(state_db.resolve())},
                )
                for entry, verdict, preferred in validated_pairs:
                    assessment_id = quarantine_pipeline.insert_assessment(
                        conn, batch_id=batch_id, subject_kind="file_pair",
                        left_file_id=entry["left_file_id"], right_file_id=entry["right_file_id"],
                        left_raw_sha256=entry["left_raw_sha256"], right_raw_sha256=entry["right_raw_sha256"],
                        verdict=verdict, preferred_file_id=preferred, reason=_reason_text(entry),
                        read_ranges=entry.get("read_ranges"),
                        evidence_path=entry.get("evidence_path"),
                        evidence_sha256=entry.get("evidence_sha256")
                        if quarantine_cleanup._is_sha(entry.get("evidence_sha256")) else None,
                        policy_version=POLICY_VERSION, tool_version=TOOL_VERSION,
                    )
                    recorded.append({"pair": [entry["left_file_id"], entry["right_file_id"]],
                                     "assessment_id": assessment_id, "verdict": verdict,
                                     "read_chars": quarantine_cleanup._read_chars(entry.get("read_ranges"))})
                for entry, verdict, preferred in validated_ops:
                    inv = by_op[entry["operation_id"]]["inventory"]
                    assessment_id = quarantine_pipeline.insert_assessment(
                        conn, batch_id=batch_id, subject_kind="quarantine_op",
                        operation_id=entry["operation_id"],
                        left_file_id=inv["discard_file_id"], right_file_id=inv["current_keep_file_id"],
                        left_raw_sha256=inv["discard_raw_sha256"],
                        right_raw_sha256=inv["current_keep_raw_sha256"],
                        verdict=verdict, preferred_file_id=preferred, reason=str(entry["reason"]).strip(),
                        read_ranges=entry.get("read_ranges"),
                        evidence_path=entry.get("evidence_path"),
                        evidence_sha256=entry.get("evidence_sha256")
                        if quarantine_cleanup._is_sha(entry.get("evidence_sha256")) else None,
                        # Same verdict policy as stage 2, which executes it.
                        policy_version=quarantine_review.POLICY_VERSION, tool_version=TOOL_VERSION,
                    )
                    quarantine_pipeline.transition_item(
                        conn, entry["operation_id"], quarantine_cleanup.VERDICT_STATES[verdict],
                        reason=f"ai:{verdict}", actor="ai_assessment", batch_id=batch_id,
                        assessment_id=assessment_id,
                    )
                    recorded.append({"operation_id": entry["operation_id"], "assessment_id": assessment_id,
                                     "verdict": verdict,
                                     "read_chars": quarantine_cleanup._read_chars(entry.get("read_ranges"))})
        finally:
            conn.close()
    return {
        "kind": "sweep_assessment_result", "batch_id": batch_id, "carried_count": len(carried),
        "volume_plan_count": len(volume_plans),
        "inventory_sha256": report["inventory_sha256"], "policy_set_id": report["policy"]["policy_set_id"],
        "assessed_count": len(recorded), "auto_pair_count": len(auto_pairs),
        "ai_read_pairs": len(recorded), "ai_read_chars": sum(r["read_chars"] for r in recorded),
        "assessments": recorded, "backup_path": str(backup),
    }


# -------------------------------------------------------------------- plan

def _load_sweep_batch(conn, batch_id):
    batch = conn.execute("SELECT * FROM review_batches WHERE batch_id = ?", (batch_id,)).fetchone()
    if batch is None or batch["kind"] != "periodic_sweep":
        raise QuarantineReviewError(f"unknown sweep batch: {batch_id}")
    if batch["finished_at"] is not None:
        raise QuarantineReviewError(f"sweep batch already finished: {batch_id}")
    return dict(batch)


def _file_rows(conn, file_ids):
    rows = {}
    for file_id in file_ids:
        row = conn.execute(
            "SELECT f.*, fp.raw_sha256 AS fp_raw_sha256, fp.encoding AS fp_encoding, "
            "fp.normalized_sha256 AS fp_normalized_sha256, "
            "EXISTS (SELECT 1 FROM representatives r WHERE r.file_id = f.file_id) AS representative "
            "FROM files f LEFT JOIN fingerprints fp ON fp.fingerprint_id = f.current_fingerprint_id "
            "WHERE f.file_id = ?", (file_id,)).fetchone()
        rows[file_id] = dict(row) if row else None
    return rows


def _current_problem(row, expected_sha):
    """Why this file is no longer the bytes the verdict was made on (or None)."""
    if row is None or not row["active"] or row["source"] != "house":
        return "file_not_active_in_house"
    if row["fp_raw_sha256"] != expected_sha:
        return "fingerprint_changed"
    try:
        evidence = inspect_regular_file(row["canonical_path"])
    except (OSError, RuntimeError):
        return "file_unreadable"
    if evidence.sha256 != expected_sha:
        return "bytes_changed"
    if (evidence.dev, evidence.ino, evidence.size, evidence.mtime_ns) != (
            row["dev"], row["ino"], row["size"], row["mtime_ns"]):
        return "identity_changed"
    return None


def _auto_proof(left_row, right_row):
    """Re-prove an automatic pair on the files: keep row, discard row, evidence.

    Returns (None, reason) unless identity holds both ways and the copy to
    discard has no unique passage (an epilogue or side story the keep lacks
    is never removed on machine evidence alone).
    """
    from copy_selection import assess_copy_pair
    from run_house_cleanup_once import _better_house_entry, _entry
    from text_preview import NormalizationDeferred, TextAnalysisError, read_normalized_line_sequence

    # Same raw bytes or the same normalized body (both re-hashed by the plan):
    # identity holds at any length, without the fuzzy ordered-body rule.
    same_raw = left_row["fp_raw_sha256"] == right_row["fp_raw_sha256"]
    same_text = bool(left_row["fp_normalized_sha256"]) and \
        left_row["fp_normalized_sha256"] == right_row["fp_normalized_sha256"]
    if same_raw or same_text:
        better = _better_house_entry(_entry(left_row), _entry(right_row))
        keep, discard = (left_row, right_row) if better["file_id"] == left_row["file_id"] else (right_row, left_row)
        summary = quarantine_review.summarize_evidence(
            {"left_normalized_sha256": discard["fp_normalized_sha256"] or discard["fp_raw_sha256"],
             "right_normalized_sha256": keep["fp_normalized_sha256"] or keep["fp_raw_sha256"]},
            discard_side="left", source="computed_copy_selection")
        return (keep, discard, summary), None
    try:
        left = read_normalized_line_sequence(left_row["canonical_path"], left_row["fp_encoding"] or "utf-8")
        right = read_normalized_line_sequence(right_row["canonical_path"], right_row["fp_encoding"] or "utf-8")
        computed = assess_copy_pair(left, right)
    except (NormalizationDeferred, TextAnalysisError, OSError, UnicodeDecodeError, ValueError):
        return None, "proof_unavailable"
    for row, seq in ((left_row, left), (right_row, right)):
        if (seq.dev, seq.ino, seq.size, seq.mtime_ns) != (row["dev"], row["ino"], row["size"], row["mtime_ns"]):
            return None, "identity_changed"
    preferred = computed.get("preferred_side")
    if preferred in ("left", "right"):
        keep_side = preferred
    else:
        better = _better_house_entry(_entry(left_row), _entry(right_row))
        keep_side = "left" if better["file_id"] == left_row["file_id"] else "right"
    discard_side = "right" if keep_side == "left" else "left"
    summary = quarantine_review.summarize_evidence(
        {"copy_selection": computed}, discard_side=discard_side, source="computed_copy_selection")
    if not (quarantine_review._bidirectional(summary) and quarantine_review._valid_copy_selection(summary)
            and summary["copy_selection_action"] in quarantine_review.AUTO_COPY_ACTIONS):
        return None, "ordered_body_proof_failed"
    reasons = quarantine_review._evidence_reasons(summary)
    if "discard_unique_material" in reasons or summary.get("preferred_role") == "discard":
        return None, "discard_unique_material"
    keep, discard = (left_row, right_row) if keep_side == "left" else (right_row, left_row)
    return (keep, discard, summary), None


def _still_safe(state_db, entry, plan):
    """Inside the managed lock, right before one step: the sweep's own rules.

    The managed preview does not know about sweep vetoes; a person may have
    recorded a relation or protected a file after the plan was approved, or
    the batch may already be closed by another run.
    """
    conn = quarantine_review.open_readonly(state_db)
    try:
        _load_sweep_batch(conn, plan["batch_id"])
        cutoff = quarantine_pipeline.pipeline_cutoff(conn)
        human = _human_pairs(conn, cutoff)
        if _pair_key(entry["left_file_id"], entry["right_file_id"]) in human:
            raise QuarantineReviewError("a person recorded a relation for this pair after the plan")
        if "discard_file_id" not in entry:
            return
        row = _file_rows(conn, [entry["discard_file_id"]])[entry["discard_file_id"]]
        if row is None or not row["active"] or row["fp_raw_sha256"] != entry["discard_raw_sha256"]:
            raise QuarantineReviewError("the copy to quarantine changed after the plan")
        if entry["discard_file_id"] in _human_files(conn, cutoff):
            raise QuarantineReviewError("a person decided about the copy to quarantine after the plan")
        group = sorted({e["discard_file_id"] for e in plan["quarantine"]
                        if e["keep_file_id"] == entry["keep_file_id"]} | {entry["keep_file_id"]})
        if any(_pair_key(a, b) in human for i, a in enumerate(group) for b in group[i + 1:]):
            raise QuarantineReviewError("a person separated copies that this plan merges into one keep")
    finally:
        conn.close()


def _relation_note(batch_id):
    # Part of the relation preview SHA: plan and apply must pass the same text.
    return f"stage3 sweep {batch_id}"


def _human_pairs(conn, cutoff):
    found = set()
    for decision in conn.execute(
        "SELECT decision_id, left_file_id, right_file_id, evidence_json FROM decisions WHERE active = 1"
    ):
        if quarantine_pipeline.is_human_decision(decision, cutoff):
            found.add(_pair_key(decision["left_file_id"], decision["right_file_id"]))
    return found


def _human_files(conn, cutoff):
    """Files a person decided about after the cutoff (never disposed by a sweep)."""
    return {file_id for pair in _human_pairs(conn, cutoff) for file_id in pair}


def _undisposed_keeps(conn):
    """{file_id: {operation_id}} for files an undisposed quarantine still keeps."""
    keeps = {}
    for row in conn.execute(
        "SELECT o.operation_id, o.keep_file_id, i.current_keep_file_id FROM quarantine_items i "
        "JOIN operations o ON o.operation_id = i.operation_id WHERE i.state NOT IN ('purged', 'restored')"
    ):
        for file_id in {row["keep_file_id"], row["current_keep_file_id"]} - {None}:
            keeps.setdefault(file_id, set()).add(row["operation_id"])
    return keeps


def _strip(entry):
    return {k: v for k, v in entry.items() if k not in ("evidence", "preview_sha256")}


def _actionable_sha(plan):
    """Approval SHA over everything that will run, nested stage-2 lists included.

    The nested plan is hashed from its own entries (never its stated SHA
    string), so editing it changes this value.
    """
    operations = plan["operations"]
    return quarantine_pipeline.canonical_sha256({
        "batch_id": plan["batch_id"],
        "quarantine": plan["quarantine"], "relation": plan["relation"],
        "cancel_decisions": plan.get("cancel_decisions") or [], "volume": plan.get("volume") or [],
        "operations_batch_id": operations.get("batch_id"),
        "operations_kind": operations.get("kind"),
        "operations_actions": quarantine_cleanup._actionable_sha(operations),
    })


def _action_count(plan):
    return (len(plan["quarantine"]) + len(plan["relation"]) + len(plan.get("cancel_decisions") or [])
            + len(plan.get("volume") or []) + quarantine_cleanup._action_count(plan["operations"]))


def build_plan(state_db, batch_id, *, house_dir, temp_dir):
    """Read-only execution list for one sweep batch, pinned to current bytes."""
    import library_management
    import volume_review

    conn = quarantine_review.open_readonly(state_db)
    try:
        batch = _load_sweep_batch(conn, batch_id)
        scope = json.loads(batch["scope_json"] or "{}")
        carried = [int(i) for i in scope.get("carried_assessments") or ()]
        assessments = [dict(r) for r in conn.execute(
            "SELECT * FROM ai_assessments WHERE subject_kind = 'file_pair' AND (batch_id = ? OR assessment_id IN "
            f"({','.join('?' * len(carried)) or 'NULL'})) ORDER BY assessment_id", (batch_id, *carried))]
        cutoff = quarantine_pipeline.pipeline_cutoff(conn)
        human = _human_pairs(conn, cutoff)
        human_files = _human_files(conn, cutoff)
        undisposed_keeps = _undisposed_keeps(conn)
        legacy = {}
        for decision in conn.execute(
            "SELECT decision_id, left_file_id, right_file_id, evidence_json FROM decisions WHERE active = 1"
        ):
            if not quarantine_pipeline.is_human_decision(decision, cutoff):
                problem = decision_store.decision_correction_problem(conn, decision["decision_id"])
                legacy.setdefault(_pair_key(decision["left_file_id"], decision["right_file_id"]), []).append(
                    (decision["decision_id"], problem))
        candidates = []
        for a in assessments:
            candidates.append({
                "left_file_id": a["left_file_id"], "right_file_id": a["right_file_id"],
                "left_raw_sha256": a["left_raw_sha256"], "right_raw_sha256": a["right_raw_sha256"],
                "verdict": a["verdict"], "preferred_file_id": a["preferred_file_id"],
                "assessment_id": a["assessment_id"], "basis": f"ai:{a['verdict']}", "reason": a["reason"],
            })
        for left, right, left_sha, right_sha in scope.get("auto_pairs") or ():
            candidates.append({
                "left_file_id": left, "right_file_id": right, "left_raw_sha256": left_sha,
                "right_raw_sha256": right_sha, "verdict": "one_copy_ok", "preferred_file_id": None,
                "assessment_id": None, "basis": "auto_one_copy", "reason": "sweep:auto_one_copy",
            })
        rows = _file_rows(conn, {c[k] for c in candidates for k in ("left_file_id", "right_file_id")})
    finally:
        conn.close()

    plan = {"kind": "stage3_sweep_plan", "batch_id": batch_id, "policy_version": POLICY_VERSION,
            "policy_set_id": scope.get("policy_set_id"),
            "quarantine": [], "relation": [], "cancel_decisions": [], "volume": [], "already": [],
            "merged_duplicates": [], "hold": [], "human": [], "blocked": []}

    def block(entry, *reasons):
        plan["blocked"].append({**_strip(entry), "reasons": sorted(set(reasons))})

    staged_quarantine, staged_relation = [], []
    for cand in candidates:
        base = {k: cand[k] for k in ("left_file_id", "right_file_id", "left_raw_sha256",
                                     "right_raw_sha256", "assessment_id", "basis")}
        if cand["verdict"] in HOLD_VERDICTS:
            plan["hold"].append({**base, "verdict": cand["verdict"], "preferred_file_id": cand["preferred_file_id"],
                                 "reason": cand["reason"]})
            continue
        if cand["verdict"] in HUMAN_VERDICTS:
            plan["human"].append({**base, "verdict": cand["verdict"], "reason": cand["reason"]})
            continue
        problems = [p for p in (
            _current_problem(rows[cand["left_file_id"]], cand["left_raw_sha256"]),
            _current_problem(rows[cand["right_file_id"]], cand["right_raw_sha256"])) if p]
        pair = _pair_key(cand["left_file_id"], cand["right_file_id"])
        if pair in human:
            problems.append("human_relation")
        if problems:
            block(base, *problems)
            continue
        if cand["verdict"] in RELATION_VERDICTS:
            staged_relation.append({**base, "verdict": cand["verdict"],
                                    "relation": RELATION_VERDICTS[cand["verdict"]], "reason": cand["reason"]})
            continue
        left_row, right_row = rows[cand["left_file_id"]], rows[cand["right_file_id"]]
        evidence = None
        if cand["basis"] == "auto_one_copy":
            proved, problem = _auto_proof(left_row, right_row)
            if proved is None:
                block(base, problem)
                continue
            keep, discard, evidence = proved
        else:
            keep = rows[cand["preferred_file_id"]]
            discard = right_row if keep is left_row else left_row
        if discard["file_id"] in human_files:
            # Only a person's post-patch decision protects a copy from a
            # sweep; pre-patch relations and automatic management do not
            # (decision 6), the managed path hands over representation.
            block(base, "discard_human_kept")
            continue
        cancel = []
        for decision_id, problem in legacy.get(pair, ()):
            if problem:
                block(base, "legacy_relation_not_isolated")
                break
            cancel.append(decision_id)
        else:
            staged_quarantine.append({**base, "keep_file_id": keep["file_id"], "discard_file_id": discard["file_id"],
                                      "keep_raw_sha256": keep["fp_raw_sha256"],
                                      "discard_raw_sha256": discard["fp_raw_sha256"],
                                      "size": discard["size"], "reason": cand["reason"],
                                      "evidence": evidence, "cancel_decision_ids": cancel})

    # Keep chains converge on the top keep (A<B<C: A and B both go into C);
    # several verdicts on one discard collapse into one disposal when they
    # agree on that top keep, and block when they do not.
    parent = {}
    for entry in staged_quarantine:
        parent.setdefault(entry["discard_file_id"], entry["keep_file_id"])

    def top_keep(file_id):
        seen = set()
        while file_id in parent:
            if file_id in seen:
                return None
            seen.add(file_id)
            file_id = parent[file_id]
        return file_id

    by_discard = {}
    for entry in staged_quarantine:
        by_discard.setdefault(entry["discard_file_id"], []).append(entry)
    converged = []
    for discard, entries in by_discard.items():
        finals = {top_keep(e["keep_file_id"]) for e in entries}
        if None not in finals and len(finals) > 1:
            # An AI verdict outranks an automatic pair on the same copy; the
            # automatic pair comes back next sweep against what remains.
            read = [e for e in entries if e["basis"] != "auto_one_copy"]
            if read and len({top_keep(e["keep_file_id"]) for e in read}) == 1:
                plan["merged_duplicates"].extend({**_strip(e), "superseded_by_ai": True}
                                                 for e in entries if e["basis"] == "auto_one_copy")
                entries = read
                finals = {top_keep(e["keep_file_id"]) for e in entries}
        if None in finals or len(finals) != 1:
            for e in entries:
                block(e, "conflicting_keeps")
            continue
        final = finals.pop()
        first = dict(entries[0])
        if final != first["keep_file_id"]:
            first["keep_redirected_from"] = first["keep_file_id"]
            first["keep_file_id"] = final
            first["keep_raw_sha256"] = rows[final]["fp_raw_sha256"] if rows.get(final) else None
            first["evidence"] = None   # the machine proof was against the old keep
        first["cancel_decision_ids"] = sorted({d for e in entries for d in e["cancel_decision_ids"]})
        converged.append(first)
        plan["merged_duplicates"].extend(_strip(e) for e in entries[1:])
    vetoed = set()
    groups = {}
    for entry in converged:
        groups.setdefault(entry["keep_file_id"], set()).add(entry["discard_file_id"])
    for keep, members in groups.items():
        group = sorted(members | {keep})
        if any(_pair_key(a, b) in human for i, a in enumerate(group) for b in group[i + 1:]):
            vetoed.add(keep)

    # Deferred quarantine operations judged in this batch: the stage-2 plan,
    # executed first (its purges free keeps the outer moves rely on).
    plan["operations"] = quarantine_cleanup.build_plan(state_db, batch_id, house_dir=house_dir)
    ops = plan["operations"]
    nested_done = {e["operation_id"] for name in ("purge", "revalidate_purge") for e in ops.get(name) or ()}
    nested_keeps = {e.get(key) for name in quarantine_cleanup._ACTION_KEYS for e in ops.get(name) or ()
                    for key in ("keep_file_id", "adopted_file_id", "displaced_file_id") if e.get(key)}
    discards = {e["discard_file_id"] for e in converged}
    holds = {f for e in plan["hold"] for f in (e["left_file_id"], e["right_file_id"])}

    for entry in converged:
        reasons = []
        if entry["keep_file_id"] in vetoed:
            reasons.append("human_veto_in_group")
        if entry["discard_file_id"] in nested_keeps:
            reasons.append("keep_of_planned_operation")
        if undisposed_keeps.get(entry["discard_file_id"], set()) - nested_done:
            # Another quarantine still relies on this file as its keep; its
            # purge would fail once the file left the house.
            reasons.append("keep_of_unresolved_quarantine")
        if entry["discard_file_id"] in holds or entry["keep_file_id"] in holds:
            reasons.append("file_pending_merge")
        if reasons:
            block(entry, *reasons)
            continue
        plan["cancel_decisions"].extend(
            {"decision_id": d, "pair": [entry["left_file_id"], entry["right_file_id"]]}
            for d in entry["cancel_decision_ids"])
        if entry["cancel_decision_ids"]:
            # The relation is cancelled first; the quarantine preview is taken
            # again right before the move (the managed state changes).
            plan["quarantine"].append({**entry, "preview_sha256": None})
            continue
        preview = library_management.quarantine_preview(
            state_db, temp_dir=temp_dir, source_file_id=entry["discard_file_id"],
            keep_file_id=entry["keep_file_id"], destination_subdir=QUARANTINE_SUBDIR)
        if not preview["apply_available"]:
            block(entry, *(f"preview:{r}" for r in preview["blocked_reasons"]))
            continue
        plan["quarantine"].append({**entry, "preview_sha256": preview["plan_sha256"],
                                   "impact": {"replacement_representative": (preview["replacement_representative"]
                                                                             or {}).get("file_id"),
                                              "retired_variant": preview["retired_variant"]}})

    relation_files = {}
    for entry in staged_relation:
        for file_id in (entry["left_file_id"], entry["right_file_id"]):
            relation_files[file_id] = relation_files.get(file_id, 0) + 1
    for entry in staged_relation:
        reasons = []
        if entry["left_file_id"] in discards or entry["right_file_id"] in discards:
            reasons.append("file_discarded_in_plan")
        if entry["left_file_id"] in holds or entry["right_file_id"] in holds:
            reasons.append("file_pending_merge")
        if relation_files[entry["left_file_id"]] > 1 or relation_files[entry["right_file_id"]] > 1:
            # Two relations on one file can change each other's preconditions
            # mid-run; one per file per batch, the rest next time.
            reasons.append("relation_conflict_in_plan")
        if reasons:
            block(entry, *reasons)
            continue
        preview = library_management.relationship_preview(
            state_db, left_file_id=entry["left_file_id"], right_file_id=entry["right_file_id"],
            verdict=entry["relation"], note=_relation_note(batch_id))
        if preview["blocked_reasons"] == ["same_active_decision"]:
            plan["already"].append(entry)
        elif not preview["apply_available"]:
            block(entry, *(f"preview:{r}" for r in preview["blocked_reasons"]))
        else:
            plan["relation"].append({**entry, "preview_sha256": preview["plan_sha256"], "mode": preview["mode"]})

    for volume in scope.get("volume_plans") or ():
        try:
            preview = volume_review.preview_volume_group(
                Path(state_db), house_dir=Path(house_dir), case_id=volume["volume_case_id"],
                source_revision=volume["source_revision"], selected_file_ids=volume.get("selected_file_ids"),
                target_folder_name=volume.get("target_folder_name"),
                allow_duplicate_coordinates=bool(volume.get("allow_duplicate_coordinates")),
                allow_side_story_without_two_main_coordinates=bool(
                    volume.get("allow_side_story_without_two_main_coordinates")))
        except (KeyError, ValueError, RuntimeError) as exc:
            plan["blocked"].append({**volume, "reasons": [f"volume:{type(exc).__name__}"]})
            continue
        if preview.get("blocked_reasons"):
            plan["blocked"].append({**volume, "reasons": [f"volume:{r}" for r in preview["blocked_reasons"]]})
            continue
        plan["volume"].append({**volume, "item_count": preview["item_count"], "preview_sha256": preview["plan_sha256"]})

    plan["counts"] = {key: len(plan[key]) for key in (
        "quarantine", "relation", "cancel_decisions", "volume", "already", "merged_duplicates", "hold",
        "human", "blocked")}
    plan["counts"]["operations"] = quarantine_cleanup._action_count(ops)
    plan["action_count"] = _action_count(plan)
    plan["quarantine_bytes"] = sum(e.get("size") or 0 for e in plan["quarantine"])
    plan["plan_sha256"] = _actionable_sha(plan)
    plan["confirm"] = f"--confirm-count {plan['action_count']} --confirm-plan-sha256 {plan['plan_sha256']}"
    return plan


# ------------------------------------------------------------------- apply

APPLY_CHUNK = 200


def apply(state_db, plan_path, *, house_dir, temp_dir, index_path, confirm_count, confirm_plan_sha256,
          progress=None):
    """Execute a confirmed sweep plan through the managed paths; nothing on mismatch.

    Order: the nested stage-2 plan, cancelled pre-patch relations, relations,
    quarantines (chunks of APPLY_CHUNK, one backup and one actual run each),
    volume groups. Then one index refresh, Doctor, batch close and watermarks
    under the root lock.
    """
    import library_management
    import volume_review
    from library_review import _refresh_review_index

    submitted = quarantine_cleanup._load_json(plan_path)
    if submitted.get("kind") != "stage3_sweep_plan":
        raise QuarantineReviewError("plan kind must be 'stage3_sweep_plan'")
    operations = submitted.get("operations") or {}
    if (operations.get("kind") != "quarantine_cleanup_plan"
            or operations.get("batch_id") != submitted.get("batch_id")):
        raise QuarantineReviewError("the nested stage-2 plan belongs to another batch")
    if operations.get("plan_sha256") != quarantine_cleanup._actionable_sha(operations):
        raise QuarantineReviewError("the nested stage-2 plan does not match its own SHA")
    if _actionable_sha(submitted) != submitted.get("plan_sha256"):
        raise QuarantineReviewError("plan file content does not match its plan SHA")
    if confirm_count != _action_count(submitted) or confirm_plan_sha256 != submitted["plan_sha256"]:
        raise QuarantineReviewError("confirmation count or plan SHA does not match the plan")
    current = build_plan(state_db, submitted["batch_id"], house_dir=house_dir, temp_dir=temp_dir)
    if current["plan_sha256"] != submitted["plan_sha256"]:
        raise QuarantineReviewError("state changed since the plan was made; build a new plan")
    batch_id = submitted["batch_id"]
    done = {"relations": [], "quarantined": [], "cancelled": [], "volumes": []}
    error = None
    problems = []
    approval = {"batch_id": batch_id, "cleanup_plan_sha256": submitted["plan_sha256"]}

    def note(result, step):
        if isinstance(result, dict) and result.get("_job_state") == "needs_review":
            problems.append(f"{step}:{result.get('_job_message')}")

    def chunks(entries):
        return [entries[i:i + APPLY_CHUNK] for i in range(0, len(entries), APPLY_CHUNK)]

    try:
        operations_done, op_error, op_problems = quarantine_cleanup.execute_plan(
            state_db, operations, house_dir=house_dir, temp_dir=temp_dir,
            index_path=index_path, progress=progress)
        done["operations"] = operations_done
        problems.extend(op_problems)
        if op_error:
            raise QuarantineReviewError(op_error)
        for cancel in submitted.get("cancel_decisions") or ():
            library_management.cancel_relationship(state_db, house_dir=house_dir, temp_dir=temp_dir,
                                                   decision_id=cancel["decision_id"])
            done["cancelled"].append(cancel["decision_id"])
        for chunk in chunks(submitted["relation"]):
            result = library_management.apply_relationships(
                state_db, house_dir=house_dir, temp_dir=temp_dir,
                entries=[{"left_file_id": e["left_file_id"], "right_file_id": e["right_file_id"],
                          "verdict": e["relation"], "variant_kind": "other", "note": _relation_note(batch_id),
                          "confirm_plan_sha256": e["preview_sha256"],
                          "approval": {**approval, "assessment_id": e["assessment_id"]}} for e in chunk],
                revalidate=lambda request, _plan, chunk=chunk: _still_safe(
                    state_db, next(e for e in chunk if (e["left_file_id"], e["right_file_id"]) ==
                                   (request["left_file_id"], request["right_file_id"])), submitted),
            )
            done["relations"].extend({"pair": [e["left_file_id"], e["right_file_id"]], "decision_id": d}
                                     for e, d in zip(chunk, result["decision_ids"]))
            if progress:
                progress("relation", len(done["relations"]))
        for chunk in chunks(submitted["quarantine"]):
            requests = []
            for e in chunk:
                sha = e["preview_sha256"]
                if sha is None:   # previewed again after its relation was cancelled
                    preview = library_management.quarantine_preview(
                        state_db, temp_dir=temp_dir, source_file_id=e["discard_file_id"],
                        keep_file_id=e["keep_file_id"], destination_subdir=QUARANTINE_SUBDIR)
                    if not preview["apply_available"]:
                        raise QuarantineReviewError("quarantine blocked after relation cancel: "
                                                    + ",".join(preview["blocked_reasons"]))
                    sha = preview["plan_sha256"]
                requests.append({
                    "source_file_id": e["discard_file_id"], "keep_file_id": e["keep_file_id"],
                    "confirm_plan_sha256": sha,
                    # Cleared by this approval; the permanent delete is the next
                    # stage-2 cleanup's (no batch event, so this batch's nested
                    # plan does not pick it up).
                    "item_state": {"state": "cleared",
                                   "reason": f"user_approval:sweep:{batch_id}:{e['basis']}",
                                   "actor": "user_approval", "batch_id": None,
                                   "assessment_id": e["assessment_id"]},
                    "quarantine_evidence": e.get("evidence")})
            result = library_management.apply_quarantines(
                state_db, house_dir=house_dir, temp_dir=temp_dir, entries=requests,
                destination_subdir=QUARANTINE_SUBDIR,
                revalidate=lambda request, _plan, chunk=chunk: _still_safe(
                    state_db, next(e for e in chunk if e["discard_file_id"] == request["source_file_id"]), submitted),
            )
            note(result, "quarantine")
            done["quarantined"].extend({"discard_file_id": e["discard_file_id"], "operation_id": r.get("operation_id")}
                                       for e, r in zip(chunk, result["results"]))
            if progress:
                progress("quarantine", len(done["quarantined"]))
        for volume in submitted.get("volume") or ():
            result = volume_review.apply_volume_plan(
                Path(state_db), house_dir=Path(house_dir), temp_dir=Path(temp_dir),
                case_id=volume["volume_case_id"], source_revision=volume["source_revision"],
                selected_file_ids=volume.get("selected_file_ids"), target_folder_name=volume.get("target_folder_name"),
                allow_duplicate_coordinates=bool(volume.get("allow_duplicate_coordinates")),
                allow_side_story_without_two_main_coordinates=bool(
                    volume.get("allow_side_story_without_two_main_coordinates")),
                confirm_count=volume["item_count"], confirm_plan_sha256=volume["preview_sha256"])
            note(result, "volume")
            done["volumes"].append(volume["volume_case_id"])
    except Exception as exc:  # each managed step is atomic and journaled
        error = f"{type(exc).__name__}: {exc}"
    index = None
    if done["quarantined"]:
        try:
            index = _refresh_review_index(state_db=state_db, house_dir=house_dir,
                                          index_path=index_path, temp_dir=temp_dir)
        except Exception as exc:
            index = {"index_updated": False, "warning": f"index refresh failed: {exc}"}
        if not index.get("index_updated", True) or index.get("house_index_synced") is False:
            problems.append("index_refresh_failed")
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        doctor = decision_store.doctor_issues(conn)
    finally:
        conn.close()
    if doctor:
        problems.append(f"doctor:{doctor[0]['kind']}")
    status = "failed" if error else ("needs_review" if problems else "succeeded")
    summary = {
        "kind": "stage3_sweep_result", "batch_id": batch_id, "status": status, "problems": problems,
        "error": error, "plan_sha256": submitted["plan_sha256"], "planned": submitted["counts"],
        "watermarks": [],
        "done": {"relations": len(done["relations"]), "quarantined": len(done["quarantined"]),
                 "cancelled_relations": len(done["cancelled"]), "volumes": len(done["volumes"]),
                 **{f"operations_{k}": len(v) for k, v in (done.get("operations") or {}).items()}},
        "details": done, "index": index,
        "hold_count": len(submitted["hold"]), "human_count": len(submitted["human"]),
        "blocked_count": len(submitted["blocked"]),
        # Automatic pairs whose proof failed go to the AI next time.
        "auto_proof_failed": [
            [b["left_file_id"], b["right_file_id"], b["left_raw_sha256"], b["right_raw_sha256"]]
            for b in submitted["blocked"] if b.get("basis") == "auto_one_copy"
            and {"ordered_body_proof_failed", "proof_unavailable", "discard_unique_material"} & set(b["reasons"])],
    }
    if error is None:
        with mutation_lock_for_roots(house_dir, temp_dir, "stage3-finish"):
            conn = decision_store.connect_state_db(state_db)
            try:
                scope = json.loads(conn.execute("SELECT scope_json FROM review_batches WHERE batch_id = ?",
                                                (batch_id,)).fetchone()[0] or "{}")
                mark = scope.get("watermark") or {}
                pending = quarantine_cleanup.pending_replacement_problem(conn, batch_id)
                if pending:
                    problems.append(pending)
                    summary["status"] = "needs_review"
                # The watermark says detection is complete up to an entry
                # operation. Hold it while anything found is still unread,
                # unmapped, unjudged, unexecuted or unchecked.
                residue = {k: v for k, v in dict(scope.get("residue") or {},
                                                 plan_blocked=len(submitted["blocked"]),
                                                 post_check_problems=len(problems)).items() if v}
                summary["watermark_residue"] = residue
                scopes = []
                if mark.get("detection_policy_id") and not residue:
                    scopes = ["incremental_recall"] if scope.get("source") == "recall" else [
                        "full_sweep", "incremental_recall"]
                if not pending:
                    with decision_store.transaction(conn):
                        for name in scopes:
                            quarantine_pipeline.advance_watermark(
                                conn, name, detection_policy_version=mark["detection_policy_id"],
                                batch_id=batch_id, covered_ingest_operation_id=mark.get("covered_ingest_operation_id"))
                        summary["watermarks"] = scopes
                        quarantine_pipeline.finish_batch(conn, batch_id, result=summary)
            finally:
                conn.close()
    return summary
