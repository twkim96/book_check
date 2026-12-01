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
    if entry.get("evidence_path"):
        if not quarantine_cleanup._is_sha(entry.get("evidence_sha256")):
            raise QuarantineReviewError(f"{label}: evidence path needs its SHA")
        from review_routing import _valid_evidence
        if not _valid_evidence(entry["evidence_path"], entry["evidence_sha256"]):
            raise QuarantineReviewError(f"{label}: evidence file missing or SHA mismatch")
    return verdict, preferred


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
    pair_entries = [e for e in entries if e.get("operation_id") is None]
    op_entries = [e for e in entries if e.get("operation_id") is not None]
    keys = [_pair_key(e.get("left_file_id") or "", e.get("right_file_id") or "") for e in pair_entries]
    if len(set(keys)) != len(keys) or len({e["operation_id"] for e in op_entries}) != len(op_entries):
        raise QuarantineReviewError("each pair or operation may appear once per batch")
    state_db = Path(state_db)
    with mutation_lock_for_roots(house_dir, temp_dir, "stage3-assess"):
        report = stage3_sweep.sweep_report(state_db, cache_path, recall=source == "recall")
        if report["inventory_sha256"] != batch["inventory_sha256"]:
            raise QuarantineReviewError("sweep inventory changed since the verdicts were made; re-run sweep")
        pairs = {(p["left_file_id"], p["right_file_id"]): p for p in report["pairs"]}
        validated_pairs = []
        for entry, key in zip(pair_entries, keys):
            normalized = dict(entry, left_file_id=key[0], right_file_id=key[1])
            validated_pairs.append((normalized, *_validate_pair(normalized, pairs.get(key))))
        deferred = {op["operation_id"] for op in report["quarantine_ops"]}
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
                        "watermark": report["watermark"],
                        # What this sweep found but did not finish: while any
                        # remains, the watermark is not advanced (apply).
                        "residue": {
                            "unjudged_pairs": sum(1 for p in report["pairs"] if p["category"] == "needs_ai"
                                                  and (p["left_file_id"], p["right_file_id"]) not in judged),
                            "blocked_pairs": report["counts"].get("blocked", 0),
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
                        verdict=verdict, preferred_file_id=preferred, reason=str(entry["reason"]).strip(),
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
        "kind": "sweep_assessment_result", "batch_id": batch_id,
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

    Returns (None, reason) when the ordered-body rule does not hold both ways.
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
    keep, discard = (left_row, right_row) if keep_side == "left" else (right_row, left_row)
    return (keep, discard, summary), None


def _still_safe(state_db, entry, plan):
    """Inside the managed lock, right before one step: the sweep's own rules.

    The managed preview does not know about sweep vetoes; a person may have
    recorded a relation or protected a file after the plan was approved.
    """
    conn = quarantine_review.open_readonly(state_db)
    try:
        human = _human_pairs(conn, quarantine_pipeline.pipeline_cutoff(conn))
        if _pair_key(entry["left_file_id"], entry["right_file_id"]) in human:
            raise QuarantineReviewError("a person recorded a relation for this pair after the plan")
        if "discard_file_id" not in entry:
            return
        row = _file_rows(conn, [entry["discard_file_id"]])[entry["discard_file_id"]]
        if row is None or not row["active"] or row["fp_raw_sha256"] != entry["discard_raw_sha256"]:
            raise QuarantineReviewError("the copy to quarantine changed after the plan")
        if row["protected"] or row["representative"] or row["variant_id"] is not None \
                or row["assignment_state"] == "managed":
            raise QuarantineReviewError("the copy to quarantine became protected or managed after the plan")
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


def _actionable_sha(plan):
    """Approval SHA over everything that will run, nested stage-2 lists included.

    The nested plan is hashed from its own entries (never its stated SHA
    string), so editing it changes this value.
    """
    operations = plan["operations"]
    return quarantine_pipeline.canonical_sha256({
        "batch_id": plan["batch_id"],
        "quarantine": plan["quarantine"], "relation": plan["relation"],
        "operations_batch_id": operations.get("batch_id"),
        "operations_kind": operations.get("kind"),
        "operations_actions": quarantine_cleanup._actionable_sha(operations),
    })


def _action_count(plan):
    return (len(plan["quarantine"]) + len(plan["relation"])
            + quarantine_cleanup._action_count(plan["operations"]))


def build_plan(state_db, batch_id, *, house_dir, temp_dir):
    """Read-only execution list for one sweep batch, pinned to current bytes."""
    import library_management

    conn = quarantine_review.open_readonly(state_db)
    try:
        batch = _load_sweep_batch(conn, batch_id)
        scope = json.loads(batch["scope_json"] or "{}")
        assessments = [dict(r) for r in conn.execute(
            "SELECT * FROM ai_assessments WHERE batch_id = ? AND subject_kind = 'file_pair' "
            "ORDER BY assessment_id", (batch_id,))]
        cutoff = quarantine_pipeline.pipeline_cutoff(conn)
        human = _human_pairs(conn, cutoff)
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
            "quarantine": [], "relation": [], "already": [], "hold": [], "human": [], "blocked": []}

    def block(entry, *reasons):
        plan["blocked"].append({**entry, "reasons": sorted(set(reasons))})

    staged = []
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
        if _pair_key(cand["left_file_id"], cand["right_file_id"]) in human:
            problems.append("human_relation")
        if problems:
            block(base, *problems)
            continue
        if cand["verdict"] in RELATION_VERDICTS:
            staged.append(("relation", {**base, "verdict": cand["verdict"],
                                        "relation": RELATION_VERDICTS[cand["verdict"]], "reason": cand["reason"]}))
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
        guard = []
        if discard["protected"]:
            guard.append("discard_protected")
        if discard["representative"] or discard["variant_id"] is not None or discard["assignment_state"] == "managed":
            guard.append("discard_managed_member")
        if guard:
            block(base, *guard)
            continue
        staged.append(("quarantine", {**base, "keep_file_id": keep["file_id"], "discard_file_id": discard["file_id"],
                                      "keep_raw_sha256": keep["fp_raw_sha256"],
                                      "discard_raw_sha256": discard["fp_raw_sha256"],
                                      "size": discard["size"], "reason": cand["reason"],
                                      "evidence": evidence}))

    # Cross-pair rules: one disposal per file, never discard a file another
    # entry keeps, never discard into a keep a person separated it from.
    discards, keeps_of = {}, {}
    for kind, entry in staged:
        if kind == "quarantine":
            discards.setdefault(entry["discard_file_id"], []).append(entry)
            keeps_of.setdefault(entry["keep_file_id"], set()).add(entry["discard_file_id"])
    vetoed_keeps = set()
    for keep, members in keeps_of.items():
        group = sorted(members | {keep})
        if any(_pair_key(a, b) in human for i, a in enumerate(group) for b in group[i + 1:]):
            vetoed_keeps.add(keep)
    first_discard = {file_id: entries[0] for file_id, entries in discards.items()}
    for kind, entry in staged:
        reasons = []
        if kind == "quarantine":
            if first_discard[entry["discard_file_id"]] is not entry:
                reasons.append("discard_twice")
            if entry["keep_file_id"] in discards:
                reasons.append("keep_discarded_in_plan")
            if entry["keep_file_id"] in vetoed_keeps:
                reasons.append("human_veto_in_group")
        elif entry["left_file_id"] in discards or entry["right_file_id"] in discards:
            reasons.append("file_discarded_in_plan")
        if reasons:
            block({k: v for k, v in entry.items() if k != "evidence"}, *reasons)
            continue
        if kind == "relation":
            preview = library_management.relationship_preview(
                state_db, left_file_id=entry["left_file_id"], right_file_id=entry["right_file_id"],
                verdict=entry["relation"], note=_relation_note(batch_id))
            if preview["blocked_reasons"] == ["same_active_decision"]:
                plan["already"].append(entry)
            elif not preview["apply_available"]:
                block(entry, *(f"preview:{r}" for r in preview["blocked_reasons"]))
            else:
                plan["relation"].append({**entry, "preview_sha256": preview["plan_sha256"],
                                         "mode": preview["mode"]})
        else:
            preview = library_management.quarantine_preview(
                state_db, temp_dir=temp_dir, source_file_id=entry["discard_file_id"],
                keep_file_id=entry["keep_file_id"], destination_subdir=QUARANTINE_SUBDIR)
            if not preview["apply_available"]:
                block({k: v for k, v in entry.items() if k != "evidence"},
                      *(f"preview:{r}" for r in preview["blocked_reasons"]))
            elif preview["replacement_representative"] or preview["retired_variant"]:
                block({k: v for k, v in entry.items() if k != "evidence"}, "preview:changes_representative")
            else:
                plan["quarantine"].append({**entry, "preview_sha256": preview["plan_sha256"]})

    # Deferred quarantine operations judged in this batch: the stage-2 plan.
    plan["operations"] = quarantine_cleanup.build_plan(state_db, batch_id, house_dir=house_dir)
    nested_keeps = {entry.get(key) for name in quarantine_cleanup._ACTION_KEYS
                    for entry in plan["operations"].get(name) or ()
                    for key in ("keep_file_id", "adopted_file_id") if entry.get(key)}
    kept = []
    for entry in plan["quarantine"]:
        if entry["discard_file_id"] in nested_keeps:
            block({k: v for k, v in entry.items() if k not in ("evidence", "preview_sha256")},
                  "keep_of_planned_operation")
        else:
            kept.append(entry)
    plan["quarantine"] = kept
    plan["counts"] = {key: len(plan[key]) for key in ("quarantine", "relation", "already", "hold", "human", "blocked")}
    plan["counts"]["operations"] = quarantine_cleanup._action_count(plan["operations"])
    plan["action_count"] = _action_count(plan)
    plan["quarantine_bytes"] = sum(e.get("size") or 0 for e in plan["quarantine"])
    plan["plan_sha256"] = _actionable_sha(plan)
    plan["confirm"] = f"--confirm-count {plan['action_count']} --confirm-plan-sha256 {plan['plan_sha256']}"
    return plan


# ------------------------------------------------------------------- apply

def apply(state_db, plan_path, *, house_dir, temp_dir, index_path, confirm_count, confirm_plan_sha256,
          progress=None):
    """Execute a confirmed sweep plan through the managed paths; nothing on mismatch."""
    import library_management
    from library_review import _refresh_review_index

    submitted = quarantine_cleanup._load_json(plan_path)
    if submitted.get("kind") != "stage3_sweep_plan":
        raise QuarantineReviewError("plan kind must be 'stage3_sweep_plan'")
    operations = submitted.get("operations") or {}
    if (operations.get("kind") != "quarantine_cleanup_plan"
            or operations.get("batch_id") != submitted.get("batch_id")):
        raise QuarantineReviewError("the nested stage-2 plan belongs to another batch")
    if _actionable_sha(submitted) != submitted.get("plan_sha256"):
        raise QuarantineReviewError("plan file content does not match its plan SHA")
    if confirm_count != _action_count(submitted) or confirm_plan_sha256 != submitted["plan_sha256"]:
        raise QuarantineReviewError("confirmation count or plan SHA does not match the plan")
    current = build_plan(state_db, submitted["batch_id"], house_dir=house_dir, temp_dir=temp_dir)
    if current["plan_sha256"] != submitted["plan_sha256"]:
        raise QuarantineReviewError("state changed since the plan was made; build a new plan")
    batch_id = submitted["batch_id"]
    done = {"relations": [], "quarantined": []}
    error = None
    problems = []
    approval = {"batch_id": batch_id, "cleanup_plan_sha256": submitted["plan_sha256"]}
    try:
        for entry in submitted["relation"]:
            # A machine pair has no AI opinion; its approval names the batch only.
            result = library_management.apply_relationship(
                state_db, house_dir=house_dir, temp_dir=temp_dir,
                left_file_id=entry["left_file_id"], right_file_id=entry["right_file_id"],
                verdict=entry["relation"], variant_kind="other", note=_relation_note(batch_id),
                confirm_count=2, confirm_plan_sha256=entry["preview_sha256"],
                approval={**approval, "assessment_id": entry["assessment_id"]},
                revalidate=lambda _plan, entry=entry: _still_safe(state_db, entry, submitted),
            )
            done["relations"].append({"pair": [entry["left_file_id"], entry["right_file_id"]],
                                      "decision_id": result["decision_id"]})
            if progress:
                progress("relation", len(done["relations"]))
        for entry in submitted["quarantine"]:
            result = library_management.apply_quarantine(
                state_db, house_dir=house_dir, temp_dir=temp_dir, index_path=index_path,
                source_file_id=entry["discard_file_id"], keep_file_id=entry["keep_file_id"],
                confirm_count=1, confirm_plan_sha256=entry["preview_sha256"],
                destination_subdir=QUARANTINE_SUBDIR,
                # Cleared by this approval; the permanent delete is left to
                # the next stage-2 cleanup (no batch event here, so this
                # batch's embedded stage-2 plan does not pick it up).
                item_state={"state": "cleared",
                            "reason": f"user_approval:sweep:{batch_id}:{entry['basis']}",
                            "actor": "user_approval", "batch_id": None,
                            "assessment_id": entry["assessment_id"]},
                quarantine_evidence=entry.get("evidence"),
                refresh_index=False,
                revalidate=lambda _plan, entry=entry: _still_safe(state_db, entry, submitted),
            )
            done["quarantined"].append({"discard_file_id": entry["discard_file_id"],
                                        "operation_id": result.get("operation_id"), "run_id": result["run_id"]})
            if result.get("_job_state") == "needs_review":
                problems.append(f"quarantine:{result.get('_job_message')}")
            if progress:
                progress("quarantine", len(done["quarantined"]))
        operations_done, error = quarantine_cleanup.execute_plan(
            state_db, submitted["operations"], house_dir=house_dir, temp_dir=temp_dir,
            index_path=index_path, progress=progress)
        done["operations"] = operations_done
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
        "done": {"relations": len(done["relations"]), "quarantined": len(done["quarantined"]),
                 **{f"operations_{k}": len(v) for k, v in (done.get("operations") or {}).items()}},
        "details": done, "index": index,
        "hold_count": len(submitted["hold"]), "human_count": len(submitted["human"]),
        "blocked_count": len(submitted["blocked"]),
        # Automatic pairs whose ordered-body proof failed go to the AI next time.
        "auto_proof_failed": [
            [b["left_file_id"], b["right_file_id"], b["left_raw_sha256"], b["right_raw_sha256"]]
            for b in submitted["blocked"] if b.get("basis") == "auto_one_copy"
            and {"ordered_body_proof_failed", "proof_unavailable"} & set(b["reasons"])],
    }
    if error is None:
        conn = decision_store.connect_state_db(state_db)
        try:
            scope = json.loads(conn.execute("SELECT scope_json FROM review_batches WHERE batch_id = ?",
                                            (batch_id,)).fetchone()[0] or "{}")
            mark = scope.get("watermark") or {}
            # The watermark says detection is complete up to an ingest. Hold
            # it while anything found by this sweep is still unread, unmapped,
            # unjudged or blocked: the next run must see those again.
            residue = {k: v for k, v in dict(scope.get("residue") or {},
                                             plan_blocked=len(submitted["blocked"]),
                                             post_check_problems=len(problems)).items() if v}
            summary["watermark_residue"] = residue
            scopes = []
            if mark.get("detection_policy_id") and not residue:
                scopes = ["incremental_recall"] if scope.get("source") == "recall" else [
                    "full_sweep", "incremental_recall"]
            with decision_store.transaction(conn):
                quarantine_pipeline.finish_batch(conn, batch_id, result=summary)
                # A complete full sweep covers every ingest up to its inventory;
                # incremental recall then starts from there.
                for name in scopes:
                    quarantine_pipeline.advance_watermark(
                        conn, name, detection_policy_version=mark["detection_policy_id"],
                        batch_id=batch_id, covered_ingest_operation_id=mark.get("covered_ingest_operation_id"))
            summary["watermarks"] = scopes
        finally:
            conn.close()
    return summary
