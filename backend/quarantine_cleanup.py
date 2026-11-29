"""Stage-2 quarantine cleanup: record AI verdicts, build and apply approved plans.

``assess`` writes only schema-20 records (AI opinions, item state events) under
the root lock after one DB backup per batch. ``plan`` is read-only and pins
every actionable item to current raw SHAs. ``apply`` delegates each item to an
existing managed path (web purge, managed restore with relation, audited
preferred-copy replacement); it never moves or deletes a file itself.
Relations are only created by ``apply`` from a plan the user confirmed by
count and plan SHA (``actor=user_approval``).
"""
from __future__ import annotations

import json
from pathlib import Path

import decision_store
import quarantine_pipeline
import quarantine_review
from mutation_io import mutation_lock_for_roots
from quarantine_review import POLICY_VERSION, TOOL_VERSION, QuarantineReviewError, policy_major
from state_schema import AI_ASSESSMENT_VERDICTS

VERDICT_STATES = {
    "one_copy_ok": "cleared",
    "keep_direction_wrong": "restore_planned",
    "both_preserve_variant": "restore_planned",
    "distinct_work": "restore_planned",
    "merge_needed": "hold_merge",
    "foreign_insert": "hold_merge",
    "technical_unresolved": "human_review",
    "human_needed": "human_review",
}
RESTORE_VERDICTS = {
    "both_preserve_variant": "same_work_distinct_variant",
    "distinct_work": "distinct_work",
}
_TERMINAL = {"purged", "restored"}
# Items cleared only because they sit in trash_bin/user_approved_discard.
SWEEP_DEFERRED_REASON = "user_approved_discard_folder"
_SHA_KEYS = ("discard_raw_sha256", "keep_raw_sha256")


def _is_sha(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _load_json(path):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise QuarantineReviewError(f"cannot read {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise QuarantineReviewError(f"{path} must contain a JSON object")
    return payload


def _write_new_json(path, payload):
    quarantine_review._write_output(payload, str(path))


def _assert_quiet(conn):
    runs = conn.execute(
        "SELECT run_id, state FROM actual_runs WHERE state IN ('approved', 'active')"
    ).fetchall()
    if runs:
        raise QuarantineReviewError(f"actual run in progress: {runs[0]['run_id']}:{runs[0]['state']}")
    unfinished = conn.execute(
        "SELECT operation_id FROM operations WHERE state IN ('planned', 'fs_done', 'db_done') LIMIT 1"
    ).fetchone()
    if unfinished:
        raise QuarantineReviewError(f"unfinished operation: {unfinished[0]}")
    group = conn.execute(
        "SELECT group_id FROM operation_groups WHERE state IN ('planned', 'fs_done', 'db_done') LIMIT 1"
    ).fetchone()
    if group:
        raise QuarantineReviewError(f"unfinished operation group: {group[0]}")


# ------------------------------------------------------------------ assess

def _validate_assessment(entry, item):
    op_id = entry.get("operation_id")
    if item is None:
        raise QuarantineReviewError(f"{op_id}: not an undisposed quarantine operation")
    if item["category"] == "blocked":
        raise QuarantineReviewError(f"{op_id}: blocked ({', '.join(item['reasons'])})")
    if item["category"] == "sweep_deferred":
        raise QuarantineReviewError(f"{op_id}: deferred to the stage-3 sweep (decision 5)")
    if not item["inventory"]["current_keep_file_id"]:
        raise QuarantineReviewError(f"{op_id}: no current keep to judge against")
    verdict = entry.get("verdict")
    if verdict not in AI_ASSESSMENT_VERDICTS or verdict == "legacy_route":
        raise QuarantineReviewError(f"{op_id}: invalid verdict {verdict!r}")
    if not str(entry.get("reason") or "").strip():
        raise QuarantineReviewError(f"{op_id}: reason is required")
    inventory = item["inventory"]
    if entry.get("keep_file_id") != inventory["current_keep_file_id"]:
        raise QuarantineReviewError(f"{op_id}: assessed keep is not the current keep")
    if (entry.get("discard_raw_sha256") != inventory["discard_raw_sha256"]
            or entry.get("keep_raw_sha256") != inventory["current_keep_raw_sha256"]):
        raise QuarantineReviewError(f"{op_id}: file SHA changed since the AI read it")
    preferred = entry.get("preferred_file_id")
    if verdict == "keep_direction_wrong":
        preferred = preferred or inventory["discard_file_id"]
        if preferred != inventory["discard_file_id"]:
            raise QuarantineReviewError(f"{op_id}: keep_direction_wrong must prefer the quarantined copy")
        if not _is_sha(entry.get("evidence_sha256")):
            raise QuarantineReviewError(f"{op_id}: a replacement needs the review evidence SHA")
    if preferred not in (None, inventory["discard_file_id"], inventory["current_keep_file_id"]):
        raise QuarantineReviewError(f"{op_id}: preferred file is not part of the pair")
    if entry.get("evidence_path"):
        if not _is_sha(entry.get("evidence_sha256")):
            raise QuarantineReviewError(f"{op_id}: evidence path needs its SHA")
        from review_routing import _valid_evidence
        if not _valid_evidence(entry["evidence_path"], entry["evidence_sha256"]):
            raise QuarantineReviewError(f"{op_id}: evidence file missing or SHA mismatch")
    return verdict, preferred


def _read_chars(read_ranges):
    total = 0
    for entry in read_ranges or ():
        if isinstance(entry, dict):
            try:
                total += max(0, int(entry.get("chars", 0)))
            except (TypeError, ValueError):
                continue
    return total


def assess(state_db, batch_path, *, house_dir, temp_dir, backup_dir=None, compute_copy_selection=False):
    """Record one batch of AI verdicts (DB only) and clear machine-proved items."""
    batch = _load_json(batch_path)
    if batch.get("kind") != "quarantine_assessments":
        raise QuarantineReviewError("batch kind must be 'quarantine_assessments'")
    entries = batch.get("assessments")
    if not isinstance(entries, list):
        raise QuarantineReviewError("batch assessments must be a list")
    if len({e.get("operation_id") for e in entries}) != len(entries):
        raise QuarantineReviewError("each operation may appear once per batch")
    state_db = Path(state_db)
    with mutation_lock_for_roots(house_dir, temp_dir, "quarantine-assess"):
        conn = decision_store.connect_state_db(state_db)
        try:
            decision_store.validate_schema(conn)
            _assert_quiet(conn)
            # Fresh, hashed view of every undisposed item: the inventory the
            # verdicts are checked against and recorded with.
            _, items = quarantine_review.build_items(
                conn, hash_files=True, compute_copy_selection=compute_copy_selection)
            by_op = {item["operation_id"]: item for item in items}
            inventory = [item["inventory"] for item in sorted(items, key=lambda i: i["operation_id"])]
            inventory_sha = quarantine_pipeline.canonical_sha256(inventory)
            submitted = batch.get("inventory_sha256")
            if submitted is not None and submitted != inventory_sha:
                raise QuarantineReviewError(
                    "quarantine inventory changed since the queue the verdicts were made on; "
                    "re-run queue and re-check")
            validated = [(entry, *_validate_assessment(entry, by_op.get(entry.get("operation_id"))))
                         for entry in entries]
            item_states = dict(conn.execute("SELECT operation_id, state FROM quarantine_items"))
            batch_id = quarantine_pipeline.new_batch_id("quarantine_cleanup")
            backup_root = Path(backup_dir) if backup_dir else state_db.parent / "backups"
            backup = decision_store.backup_state_db(conn, backup_root / f"before_{batch_id}.sqlite3")
            recorded, auto_cleared = [], []
            with decision_store.transaction(conn):
                quarantine_pipeline.create_batch(
                    conn, kind="quarantine_cleanup", batch_id=batch_id,
                    tool_version=TOOL_VERSION, policy_version=POLICY_VERSION,
                    inventory_sha256=inventory_sha,
                    scope={"assessment_file": str(batch_path), "submitted_inventory_sha256":
                           batch.get("inventory_sha256"), "backup_path": str(backup)},
                    db_identity={"schema": decision_store.SCHEMA_VERSION, "path": str(state_db.resolve())},
                )
                for entry, verdict, preferred in validated:
                    inv = by_op[entry["operation_id"]]["inventory"]
                    assessment_id = quarantine_pipeline.insert_assessment(
                        conn, batch_id=batch_id, subject_kind="quarantine_op",
                        operation_id=entry["operation_id"],
                        left_file_id=inv["discard_file_id"], right_file_id=inv["current_keep_file_id"],
                        left_raw_sha256=inv["discard_raw_sha256"],
                        right_raw_sha256=inv["current_keep_raw_sha256"],
                        verdict=verdict, preferred_file_id=preferred, reason=str(entry["reason"]).strip(),
                        read_ranges=entry.get("read_ranges"),
                        machine_evidence_sha256=entry.get("machine_evidence_sha256")
                        if _is_sha(entry.get("machine_evidence_sha256")) else None,
                        evidence_path=entry.get("evidence_path"),
                        evidence_sha256=entry.get("evidence_sha256") if _is_sha(entry.get("evidence_sha256")) else None,
                        policy_version=POLICY_VERSION, tool_version=TOOL_VERSION,
                    )
                    current = item_states.get(entry["operation_id"])
                    if current is None:
                        raise QuarantineReviewError(f"{entry['operation_id']}: quarantine item is missing")
                    quarantine_pipeline.transition_item(
                        conn, entry["operation_id"], VERDICT_STATES[verdict],
                        reason=f"ai:{verdict}", actor="ai_assessment", batch_id=batch_id,
                        assessment_id=assessment_id,
                    )
                    recorded.append({"operation_id": entry["operation_id"], "assessment_id": assessment_id,
                                     "verdict": verdict, "state": VERDICT_STATES[verdict],
                                     "read_chars": _read_chars(entry.get("read_ranges"))})
                assessed_ops = {entry["operation_id"] for entry, _, _ in validated}
                for item in items:
                    op_id = item["operation_id"]
                    if (item["category"] == "auto_clear" and op_id not in assessed_ops
                            and item_states.get(op_id) == "pending_ai"):
                        quarantine_pipeline.transition_item(
                            conn, op_id, "cleared", reason="queue:auto_clear", actor="system",
                            batch_id=batch_id,
                        )
                        auto_cleared.append(op_id)
        finally:
            conn.close()
    return {
        "kind": "quarantine_assessment_result", "batch_id": batch_id,
        "inventory_sha256": inventory_sha, "target_count": len(items),
        "assessed_count": len(recorded), "auto_cleared_count": len(auto_cleared),
        "ai_read_pairs": len(recorded), "ai_read_chars": sum(r["read_chars"] for r in recorded),
        "assessments": recorded, "auto_cleared": auto_cleared, "backup_path": str(backup),
    }


# -------------------------------------------------------------------- plan

def _house_relative(path, house_dir):
    try:
        return Path(path).resolve().relative_to(Path(house_dir).resolve())
    except (ValueError, OSError):
        return None


def _occupied(path):
    path = Path(path)
    return path.exists() or path.is_symlink()  # a dangling link still blocks


def _restore_destination(source_path, keep_path, house_dir):
    """Original house path when free, else beside the keep with the old name."""
    original = _house_relative(source_path, house_dir)
    if original is not None and not _occupied(Path(house_dir) / original):
        return None, str(original)
    keep_dir = _house_relative(Path(keep_path).parent, house_dir)
    if keep_dir is None:
        return "keep_outside_house", None
    candidate = keep_dir / Path(source_path).name
    if _occupied(Path(house_dir) / candidate):
        return "restore_destination_occupied", None
    return None, str(candidate)


def _actionable_sha(plan):
    return quarantine_pipeline.canonical_sha256({
        key: plan[key] for key in ("batch_id", "include_cleared", "purge", "restore", "replace")
    })


def _note(entry):
    return f"AI 판정 #{entry['assessment_id']}: {entry['reason']}"


def _block(plan, entry, state, reasons):
    plan["blocked"].append({**entry, "state": state, "blocked_reasons": sorted(set(reasons))})


def _load_batch(conn, batch_id):
    batch = conn.execute("SELECT * FROM review_batches WHERE batch_id = ?", (batch_id,)).fetchone()
    if batch is None or batch["kind"] != "quarantine_cleanup":
        raise QuarantineReviewError(f"unknown cleanup batch: {batch_id}")
    if batch["finished_at"] is not None:
        raise QuarantineReviewError(f"cleanup batch already finished: {batch_id}; assess a new batch")
    return batch


def build_plan(state_db, batch_id, *, house_dir, include_cleared=False):
    """Read-only execution list for one batch, pinned to current SHAs.

    Every actionable entry has passed the same read-only preview that the
    managed path will run (purge_preview / restore_preview /
    preferred_copy_preview), so ``apply`` does not stop half-way on a rule
    the plan could have known.
    """
    import library_management

    conn = quarantine_review.open_readonly(state_db)
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] < 20:
            raise QuarantineReviewError("plan requires schema 20")
        _load_batch(conn, batch_id)
        rows = conn.execute(
            "SELECT i.operation_id, i.state, i.state_reason, i.last_assessment_id, "
            "(SELECT batch_id FROM quarantine_item_events e WHERE e.operation_id = i.operation_id "
            " ORDER BY event_id DESC LIMIT 1) AS last_batch "
            "FROM quarantine_items i WHERE i.state NOT IN ('purged', 'restored')"
        ).fetchall()
        selected = {
            r["operation_id"]: dict(r) for r in rows
            if r["last_batch"] == batch_id or (include_cleared and r["state"] == "cleared")
        }
        # The batch's own opinions plus any AI (non-legacy) opinion an included
        # item last received, e.g. from a stage-3 sweep batch.
        last_ids = sorted({r["last_assessment_id"] for r in selected.values() if r["last_assessment_id"]})
        assessments = {
            r["assessment_id"]: dict(r) for r in conn.execute(
                "SELECT * FROM ai_assessments WHERE verdict != 'legacy_route' AND (batch_id = ? OR "
                f"assessment_id IN ({','.join('?' * len(last_ids)) or 'NULL'}))", (batch_id, *last_ids),
            )
        }
        _, items = quarantine_review.build_items(
            conn, hash_files=True, operation_ids=sorted(selected)) if selected else (None, [])
        # Files that unresolved quarantines still defer to as their keep.
        keep_of = {}
        for r in conn.execute(
            "SELECT o.operation_id, o.keep_file_id, i.current_keep_file_id FROM quarantine_items i "
            "JOIN operations o ON o.operation_id = i.operation_id "
            "WHERE i.state NOT IN ('purged', 'restored')"
        ):
            for file_id in {r["keep_file_id"], r["current_keep_file_id"]} - {None}:
                keep_of.setdefault(file_id, set()).add(r["operation_id"])
    finally:
        conn.close()

    plan = {"kind": "quarantine_cleanup_plan", "batch_id": batch_id, "include_cleared": bool(include_cleared),
            "purge": [], "restore": [], "replace": [], "hold": [], "human": [], "blocked": [],
            "sweep_deferred": [], "policy_version": POLICY_VERSION}
    for item in sorted(items, key=lambda i: i["operation_id"]):
        row = selected[item["operation_id"]]
        assessment = assessments.get(row["last_assessment_id"])
        inv = item["inventory"]
        state = row["state"]
        base = {"operation_id": item["operation_id"], "discard_file_id": inv["discard_file_id"],
                "discard_raw_sha256": inv["discard_raw_sha256"],
                "keep_file_id": inv["current_keep_file_id"],
                "keep_raw_sha256": inv["current_keep_raw_sha256"],
                "size": (item.get("discard") or {}).get("size"),
                "assessment_id": assessment["assessment_id"] if assessment else None}
        blockers = [r for r in item["reasons"] if r in quarantine_review.BLOCKING_REASONS]
        blockers += [f"execution:{n}" for n in item.get("execution_notes", ())]
        if assessment is not None and (
            assessment["left_file_id"] != inv["discard_file_id"]
            or assessment["left_raw_sha256"] != inv["discard_raw_sha256"]
            or assessment["right_raw_sha256"] != inv["current_keep_raw_sha256"]
            or assessment["right_file_id"] != inv["current_keep_file_id"]
            or policy_major(assessment["policy_version"]) != policy_major(POLICY_VERSION)
        ):
            blockers.append("assessment_stale")
        if state == "cleared":
            reason = str(row["state_reason"] or "")
            if assessment is None and reason.endswith(SWEEP_DEFERRED_REASON):
                if blockers:
                    _block(plan, base, state, blockers)
                else:
                    plan["sweep_deferred"].append({**base, "basis": reason})
                continue
            if assessment is None and reason == "queue:auto_clear" and item["category"] != "auto_clear":
                # The machine proof that cleared it no longer holds.
                blockers.append("auto_clear_stale")
            # Human relations and managed variants always need a person.
            blockers += [r for r in item["reasons"]
                         if r in ("human_relation_conflict", "human_relation_linked", "variant_mismatch")]
            if assessment is None:
                blockers += [r for r in item["reasons"] if r == "prior_ai_hold"]
            if blockers:
                _block(plan, base, state, blockers)
            else:
                plan["purge"].append({**base, "basis": reason})
        elif state == "restore_planned":
            if assessment is None:
                blockers.append("restore_without_assessment")
            elif assessment["verdict"] not in ("keep_direction_wrong", *RESTORE_VERDICTS):
                blockers.append("restore_verdict_unknown")
            elif assessment["verdict"] == "keep_direction_wrong" and not assessment["evidence_sha256"]:
                blockers.append("replacement_evidence_missing")
            problem, destination = (None, None)
            if not blockers:
                problem, destination = _restore_destination(
                    item["discard"]["source_path"], item["current_keep"]["path"], house_dir)
                if problem:
                    blockers.append(problem)
            if blockers:
                _block(plan, base, state, blockers)
            elif assessment["verdict"] == "keep_direction_wrong":
                plan["replace"].append({**base, "destination_rel": destination,
                                        "evidence_sha256": assessment["evidence_sha256"],
                                        "reason": assessment["reason"]})
            else:
                plan["restore"].append({**base, "relation": RESTORE_VERDICTS[assessment["verdict"]],
                                        "destination_rel": destination, "reason": assessment["reason"]})
        elif state == "hold_merge":
            plan["hold"].append({**base, "reason": assessment["reason"] if assessment else row["state_reason"]})
        elif state == "human_review":
            plan["human"].append({**base, "reason": assessment["reason"] if assessment else row["state_reason"]})
        else:
            _block(plan, base, state, blockers + [f"state:{state}"])

    _cross_item_rules(plan, keep_of)
    _managed_previews(plan, state_db, house_dir, library_management)

    plan["action_count"] = len(plan["purge"]) + len(plan["restore"]) + len(plan["replace"])
    plan["purge_bytes"] = sum(entry["size"] or 0 for entry in plan["purge"])
    plan["counts"] = {key: len(plan[key]) for key in (
        "purge", "restore", "replace", "hold", "human", "blocked", "sweep_deferred")}
    plan["plan_sha256"] = _actionable_sha(plan)
    plan["confirm"] = (
        f"--confirm-count {plan['action_count']} --confirm-plan-sha256 {plan['plan_sha256']}"
    )
    return plan


def _cross_item_rules(plan, keep_of):
    """Rules between entries of one plan; blocked items stay unresolved."""
    # Two replacements of one keep: the second would find the keep gone.
    replace_keeps = {}
    for entry in plan["replace"]:
        replace_keeps.setdefault(entry["keep_file_id"], []).append(entry)
    kept = []
    for entry in plan["replace"]:
        if len(replace_keeps[entry["keep_file_id"]]) > 1:
            _block(plan, entry, "restore_planned", ["keep_replaced_twice"])
        else:
            kept.append(entry)
    plan["replace"] = kept
    replaced_keeps = {entry["keep_file_id"] for entry in plan["replace"]}
    # One destination per plan.
    destinations = {}
    for entry in plan["replace"] + plan["restore"]:
        destinations.setdefault(entry["destination_rel"], []).append(entry["operation_id"])
    for key, state in (("replace", "restore_planned"), ("restore", "restore_planned"), ("purge", "cleared")):
        kept = []
        for entry in plan[key]:
            reasons = []
            if key == "purge":
                # Any other unresolved quarantine (blocked, held or also being
                # purged) that still defers to this file keeps it alive.
                reasons += [f"keep_of_unresolved:{op}" for op in
                            sorted(keep_of.get(entry["discard_file_id"], set()) - {entry["operation_id"]})]
            if key != "replace" and entry["keep_file_id"] in replaced_keeps:
                # A replacement in this plan displaces that keep; re-plan next round.
                reasons.append("keep_replaced_in_plan")
            if key != "purge" and len(destinations.get(entry["destination_rel"], ())) > 1:
                reasons.append("restore_destination_shared")
            if reasons:
                _block(plan, entry, state, reasons)
            else:
                kept.append(entry)
        plan[key] = kept


def _managed_previews(plan, state_db, house_dir, library_management):
    """Run the managed read-only previews and pin their plan SHAs."""
    from mutation_io import inspect_regular_file

    kept = []
    for entry in plan["replace"]:
        preview = library_management.preferred_copy_preview(
            state_db, house_dir=house_dir, operation_id=entry["operation_id"],
            reference_file_id=entry["keep_file_id"], destination_rel=entry["destination_rel"],
            source_sha256=entry["discard_raw_sha256"], reference_sha256=entry["keep_raw_sha256"],
            evidence_sha256=entry["evidence_sha256"], note=_note(entry),
        )
        if preview["apply_available"]:
            kept.append({**entry, "preview_sha256": preview["plan_sha256"]})
        else:
            _block(plan, entry, "restore_planned", [f"preview:{r}" for r in preview["blocked_reasons"]])
    plan["replace"] = kept
    kept = []
    for entry in plan["restore"]:
        preview = library_management.restore_preview(
            state_db, house_dir=house_dir, operation_id=entry["operation_id"],
            reference_file_id=entry["keep_file_id"], verdict=entry["relation"], note=_note(entry),
            destination_rel=entry["destination_rel"],
        )
        reasons = [f"preview:{r}" for r in preview["blocked_reasons"]]
        if not reasons and (preview["verified_source"] or {}).get("sha256") != entry["discard_raw_sha256"]:
            reasons.append("preview:source_sha_changed")
        if not reasons and inspect_regular_file(preview["reference"]["canonical_path"]).sha256 != entry["keep_raw_sha256"]:
            reasons.append("preview:reference_sha_changed")
        if reasons:
            _block(plan, entry, "restore_planned", reasons)
        else:
            kept.append({**entry, "preview_sha256": preview["plan_sha256"]})
    plan["restore"] = kept
    ids = [entry["operation_id"] for entry in plan["purge"]]
    blocked = {}
    for start in range(0, len(ids), library_management.MAX_PURGE_BATCH):
        preview = library_management.purge_preview(state_db, operation_ids=ids[start:start + library_management.MAX_PURGE_BATCH])
        for item in preview["items"]:
            if item["blocked_reasons"]:
                blocked[item["operation_id"]] = [f"preview:{r}" for r in item["blocked_reasons"]]
        for reason in preview["blocked_reasons"]:
            op, _, detail = str(reason).partition(":")
            if op.isdigit() and int(op) not in blocked:
                blocked[int(op)] = [f"preview:{detail}"]
    kept = []
    for entry in plan["purge"]:
        if entry["operation_id"] in blocked:
            _block(plan, entry, "cleared", blocked[entry["operation_id"]])
        else:
            kept.append(entry)
    plan["purge"] = kept


# ------------------------------------------------------------------- apply

def _still_planned(state_db, house_dir, submitted, key, entries):
    """Inside the managed lock: the entries are still in a fresh plan, unchanged."""
    fresh = build_plan(state_db, submitted["batch_id"], house_dir=house_dir,
                       include_cleared=submitted.get("include_cleared", False))
    current = {entry["operation_id"]: entry for entry in fresh[key]}
    for entry in entries:
        now = current.get(entry["operation_id"])
        if now is None or any(now.get(k) != entry.get(k) for k in (
                "discard_raw_sha256", "keep_file_id", "keep_raw_sha256", "assessment_id", "preview_sha256")):
            raise QuarantineReviewError(
                f"{entry['operation_id']}: no longer in the approved {key} plan; build a new plan")


def apply(state_db, plan_path, *, house_dir, temp_dir, index_path, confirm_count, confirm_plan_sha256,
          progress=None):
    """Execute a confirmed plan through the managed paths; nothing on mismatch.

    Each managed step re-checks its entries against a fresh plan from inside
    its own root lock, right before it changes anything.
    """
    import library_management

    submitted = _load_json(plan_path)
    if submitted.get("kind") != "quarantine_cleanup_plan":
        raise QuarantineReviewError("plan kind must be 'quarantine_cleanup_plan'")
    if _actionable_sha(submitted) != submitted.get("plan_sha256"):
        raise QuarantineReviewError("plan file content does not match its plan SHA")
    action_count = len(submitted["purge"]) + len(submitted["restore"]) + len(submitted["replace"])
    if confirm_count != action_count or confirm_plan_sha256 != submitted["plan_sha256"]:
        raise QuarantineReviewError("confirmation count or plan SHA does not match the plan")
    # Re-derive from the current DB and files immediately before any change
    # (also refuses a batch that is already finished).
    current = build_plan(state_db, submitted["batch_id"], house_dir=house_dir,
                         include_cleared=submitted.get("include_cleared", False))
    if current["plan_sha256"] != submitted["plan_sha256"]:
        raise QuarantineReviewError("state changed since the plan was made; build a new plan")
    batch_id = submitted["batch_id"]
    done = {"replaced": [], "restored": [], "purged": []}
    error = None

    def check(key, entries):
        return lambda _managed_plan: _still_planned(state_db, house_dir, submitted, key, entries)

    try:
        for entry in submitted["replace"]:
            result = library_management.apply_preferred_copy(
                state_db, house_dir=house_dir, temp_dir=temp_dir, index_path=index_path,
                operation_id=entry["operation_id"], reference_file_id=entry["keep_file_id"],
                destination_rel=entry["destination_rel"], source_sha256=entry["discard_raw_sha256"],
                reference_sha256=entry["keep_raw_sha256"], evidence_sha256=entry["evidence_sha256"],
                note=_note(entry), confirm_plan_sha256=entry["preview_sha256"],
                # The displaced copy was judged the worse one in this approved
                # plan; its item starts cleared in the same commit.
                displaced_item_state={"state": "cleared", "reason": "user_approval:replaced_by_preferred_copy",
                                      "actor": "user_approval", "batch_id": batch_id},
                revalidate=check("replace", [entry]),
            )
            done["replaced"].append({"operation_id": entry["operation_id"], **{
                k: result[k] for k in ("restore_operation_id", "displaced_operation_id", "run_id")}})
            if progress:
                progress("replace", entry["operation_id"])
        for entry in submitted["restore"]:
            result = library_management.apply_restore(
                state_db, house_dir=house_dir, temp_dir=temp_dir, index_path=index_path,
                operation_id=entry["operation_id"], reference_file_id=entry["keep_file_id"],
                verdict=entry["relation"], note=_note(entry), confirm_count=1,
                confirm_plan_sha256=entry["preview_sha256"], destination_rel=entry["destination_rel"],
                approval={"assessment_id": entry["assessment_id"], "batch_id": batch_id,
                          "cleanup_plan_sha256": submitted["plan_sha256"]},
                revalidate=check("restore", [entry]),
            )
            done["restored"].append({"operation_id": entry["operation_id"],
                                     "decision_id": result.get("decision_id"), "run_id": result["run_id"]})
            if progress:
                progress("restore", entry["operation_id"])
        entries = submitted["purge"]
        for start in range(0, len(entries), library_management.MAX_PURGE_BATCH):
            chunk = entries[start:start + library_management.MAX_PURGE_BATCH]
            ids = [entry["operation_id"] for entry in chunk]
            preview = library_management.purge_preview(state_db, operation_ids=ids)
            if not preview["apply_available"]:
                raise QuarantineReviewError("purge revalidation blocked: " + ",".join(preview["blocked_reasons"]))
            result = library_management.apply_purge(
                state_db, house_dir=house_dir, temp_dir=temp_dir, operation_ids=ids,
                confirm_count=preview["item_count"], confirm_plan_sha256=preview["plan_sha256"],
                revalidate=check("purge", chunk),
            )
            done["purged"].extend(item["operation_id"] for item in result["purged"])
            if progress:
                progress("purge", len(done["purged"]))
    except Exception as exc:  # each managed step is atomic and journaled
        error = f"{type(exc).__name__}: {exc}"
    summary = _batch_summary(state_db, batch_id, submitted, done, error)
    if error is None:
        conn = decision_store.connect_state_db(state_db)
        try:
            with decision_store.transaction(conn):
                quarantine_pipeline.finish_batch(conn, batch_id, result=summary)
        finally:
            conn.close()
    return summary


def _batch_summary(state_db, batch_id, plan, done, error):
    conn = quarantine_review.open_readonly(state_db)
    try:
        assessments = [dict(r) for r in conn.execute(
            "SELECT verdict, read_ranges_json FROM ai_assessments WHERE batch_id = ?", (batch_id,))]
        auto = conn.execute(
            "SELECT COUNT(*) FROM quarantine_item_events WHERE batch_id = ? AND reason = 'queue:auto_clear'",
            (batch_id,)).fetchone()[0]
        batch = conn.execute("SELECT scope_json FROM review_batches WHERE batch_id = ?", (batch_id,)).fetchone()
    finally:
        conn.close()
    false_positive = sum(a["verdict"] in ("keep_direction_wrong", "both_preserve_variant", "distinct_work")
                         for a in assessments)
    return {
        "kind": "quarantine_cleanup_result", "batch_id": batch_id, "status": "failed" if error else "succeeded",
        "error": error, "plan_sha256": plan["plan_sha256"], "planned": plan["counts"],
        "done": {key: len(value) for key, value in done.items()}, "details": done,
        "auto_cleared_count": auto, "ai_read_pairs": len(assessments),
        "ai_read_chars": sum(_read_chars(json.loads(a["read_ranges_json"] or "[]")) for a in assessments),
        "false_positive_count": false_positive,
        "hold_count": len(plan["hold"]), "human_count": len(plan["human"]),
        "blocked_count": len(plan["blocked"]), "sweep_deferred_count": len(plan.get("sweep_deferred", ())),
        "scope": json.loads(batch["scope_json"]) if batch else None,
    }
