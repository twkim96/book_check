"""Stage-2 cleanup: assess (DB only), plan (read-only), apply (managed paths only)."""
import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pytest

import decision_store
import quarantine_cleanup
import quarantine_review
from dedup_mutations import _ensure_intake_fingerprint, _file_state
from test_quarantine_review import _quarantine_fixture


def _rows(state_db, sql, params=()):
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def _state(state_db, operation_id):
    return _rows(state_db, "SELECT state FROM quarantine_items WHERE operation_id = ?", (operation_id,))[0]["state"]


def _setup(tmp_path):
    state_db, ids, ops, paths, inserted = _quarantine_fixture(tmp_path)
    return state_db, ids, ops, paths, tmp_path / "house", tmp_path / "temp"


def _batch_file(tmp_path, state_db, verdicts, *, name="assess.json", extra=None):
    extra = extra or {}
    report = quarantine_review.queue_report(state_db)
    inventory = {row["operation_id"]: row for row in report["inventory"]}
    entries = []
    for operation_id, verdict in verdicts.items():
        row = inventory[operation_id]
        entries.append({
            "operation_id": operation_id, "verdict": verdict, "reason": f"{verdict} 판정",
            "keep_file_id": row["current_keep_file_id"],
            "discard_raw_sha256": row["discard_raw_sha256"],
            "keep_raw_sha256": row["current_keep_raw_sha256"],
            "read_ranges": [{"file": "discard", "lines": [1, 40], "chars": 1200}],
            **extra.get(operation_id, {}),
        })
    path = tmp_path / name
    path.write_text(json.dumps({"kind": "quarantine_assessments", "inventory_sha256": report["inventory_sha256"],
                                "assessments": entries}, ensure_ascii=False), encoding="utf-8")
    return path


def _assess(tmp_path, state_db, house, temp, verdicts, extra=None):
    return quarantine_cleanup.assess(state_db, _batch_file(tmp_path, state_db, verdicts, extra=extra),
                                     house_dir=house, temp_dir=temp)


def _plan(tmp_path, state_db, house, batch_id, name="plan.json", **kwargs):
    plan = quarantine_cleanup.build_plan(state_db, batch_id, house_dir=house, **kwargs)
    path = tmp_path / name
    path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    return plan, path


def _apply(state_db, plan, path, house, temp, tmp_path, **kwargs):
    return quarantine_cleanup.apply(
        state_db, path, house_dir=house, temp_dir=temp, index_path=tmp_path / "index.json",
        confirm_count=kwargs.get("count", plan["action_count"]),
        confirm_plan_sha256=kwargs.get("sha", plan["plan_sha256"]),
    )


def test_assess_records_verdicts_and_clears_machine_proved_items(tmp_path):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)

    result = _assess(tmp_path, state_db, house, temp, {
        ops["body"]: "both_preserve_variant", ops["old_keep"]: "one_copy_ok", ops["chained"]: "merge_needed"})

    assert result["assessed_count"] == 3 and result["auto_cleared"] == [ops["exact"]]
    assert result["ai_read_chars"] == 3600
    assert Path(result["backup_path"]).is_file()
    assert [_state(state_db, ops[k]) for k in ("exact", "body", "old_keep", "chained")] == [
        "cleared", "restore_planned", "cleared", "hold_merge"]
    rows = _rows(state_db, "SELECT * FROM ai_assessments ORDER BY assessment_id")
    assert {r["verdict"] for r in rows} == {"both_preserve_variant", "one_copy_ok", "merge_needed"}
    assert all(r["batch_id"] == result["batch_id"] and r["policy_version"] == quarantine_review.POLICY_VERSION
               for r in rows)
    # AI opinions never become human relations by themselves.
    assert _rows(state_db, "SELECT COUNT(*) AS n FROM decisions")[0]["n"] == 0


def test_assess_rejects_whole_batch_when_bytes_changed(tmp_path):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    batch = _batch_file(tmp_path, state_db, {ops["body"]: "one_copy_ok", ops["old_keep"]: "one_copy_ok"})
    payload = json.loads(batch.read_text(encoding="utf-8"))
    payload["assessments"][1]["keep_raw_sha256"] = "0" * 64
    batch.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(quarantine_review.QuarantineReviewError, match="SHA changed"):
        quarantine_cleanup.assess(state_db, batch, house_dir=house, temp_dir=temp)
    assert _rows(state_db, "SELECT COUNT(*) AS n FROM ai_assessments")[0]["n"] == 0
    assert _rows(state_db, "SELECT COUNT(*) AS n FROM review_batches WHERE kind = 'quarantine_cleanup'")[0]["n"] == 0
    assert _state(state_db, ops["body"]) == "pending_ai"


def test_same_sha_verdict_is_reused_and_a_changed_keep_is_not(tmp_path):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    _assess(tmp_path, state_db, house, temp, {ops["body"]: "merge_needed", ops["chained"]: "merge_needed"})
    items = {i["operation_id"]: i for i in quarantine_review.queue_report(state_db)["items"]}
    assert items[ops["body"]]["category"] == "assessed"
    assert items[ops["body"]]["assessment"]["verdict"] == "merge_needed"

    # The chained item's current keep gets new bytes (re-fingerprinted).
    Path(paths["new_keep"]).write_text("새 판본 본문\n", encoding="utf-8")
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            decision_store.reconcile_file_metadata(conn, Path(paths["new_keep"]), source="house")
        _ensure_intake_fingerprint(conn, _file_state(conn, ids["new_keep"]))
    finally:
        conn.close()
    items = {i["operation_id"]: i for i in quarantine_review.queue_report(state_db)["items"]}
    assert items[ops["chained"]]["category"] != "assessed"
    assert "assessment_stale" in items[ops["chained"]]["reasons"]
    assert items[ops["body"]]["category"] == "assessed"


def test_plan_apply_purges_restores_with_relation_and_finishes_batch(tmp_path):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    result = _assess(tmp_path, state_db, house, temp, {
        ops["body"]: "both_preserve_variant", ops["old_keep"]: "one_copy_ok", ops["chained"]: "merge_needed"})
    before = Path(paths["exact"]).read_bytes()
    plan, path = _plan(tmp_path, state_db, house, result["batch_id"])

    assert [e["operation_id"] for e in plan["purge"]] == [ops["exact"]]
    assert [e["operation_id"] for e in plan["restore"]] == [ops["body"]]
    assert [e["operation_id"] for e in plan["hold"]] == [ops["chained"]]
    # old_keep is still the keep of the held chained item: never purged here.
    [blocked] = plan["blocked"]
    assert blocked["operation_id"] == ops["old_keep"]
    assert blocked["blocked_reasons"] == [f"keep_of_unresolved:{ops['chained']}"]
    assert plan["action_count"] == 2 and plan["purge_bytes"] == len(before)

    with pytest.raises(quarantine_review.QuarantineReviewError, match="confirmation"):
        _apply(state_db, plan, path, house, temp, tmp_path, sha="0" * 64)
    with pytest.raises(quarantine_review.QuarantineReviewError, match="confirmation"):
        _apply(state_db, plan, path, house, temp, tmp_path, count=1)
    assert Path(paths["exact"]).read_bytes() == before
    assert _state(state_db, ops["exact"]) == "cleared"

    summary = _apply(state_db, plan, path, house, temp, tmp_path)

    assert summary["status"] == "succeeded", summary["error"]
    assert summary["done"] == {"resumed": 0, "replaced": 0, "restored": 1, "purged": 1, "revalidated": 0}
    assert summary["false_positive_count"] == 1 and summary["auto_cleared_count"] == 1
    assert summary["ai_read_pairs"] == 3
    assert not Path(paths["exact"]).exists()
    assert _state(state_db, ops["exact"]) == "purged" and _state(state_db, ops["body"]) == "restored"
    [decision] = _rows(state_db, "SELECT * FROM decisions WHERE active = 1")
    assert decision["verdict"] == "same_work_distinct_variant"
    evidence = json.loads(decision["evidence_json"])
    assert evidence["actor"] == "user_approval"
    assert evidence["batch_id"] == result["batch_id"]
    assert evidence["cleanup_plan_sha256"] == plan["plan_sha256"]
    assert evidence["assessment_id"] == plan["restore"][0]["assessment_id"]
    # Every file change stays on the existing journal.
    actions = {r["action"] for r in _rows(state_db, "SELECT action FROM operations WHERE operation_id > ?",
                                          (max(ops.values()),))}
    assert actions == {"quarantine_purge", "user_quarantine_restore"}
    [batch] = _rows(state_db, "SELECT * FROM review_batches WHERE batch_id = ?", (result["batch_id"],))
    assert batch["finished_at"] and json.loads(batch["result_json"])["done"]["purged"] == 1


@pytest.mark.parametrize("change_at", ["before_backup", "after_claim", "after_claim_ordinary", "before_consume"])
def test_restore_keeps_approved_reference_bytes_pinned(tmp_path, monkeypatch, change_at):
    import mutation_io

    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    result = _assess(tmp_path, state_db, house, temp, {ops["body"]: "both_preserve_variant"})
    plan, path = _plan(tmp_path, state_db, house, result["batch_id"])
    keep = Path(paths["keep"])
    original = house / plan["restore"][0]["destination_rel"]
    source = Path(paths["body"])
    source_bytes = source.read_bytes()
    keep_bytes, before = keep.read_bytes(), keep.stat()
    run_count = _rows(state_db, "SELECT COUNT(*) AS n FROM actual_runs")[0]["n"]
    changes = []

    def change_keep():
        changes.append(change_at)
        if change_at == "after_claim_ordinary":
            keep.write_bytes(keep_bytes + b"ordinary edit")
        else:
            keep.write_bytes(bytes([keep_bytes[0] ^ 1]) + keep_bytes[1:])
            os.utime(keep, ns=(before.st_atime_ns, before.st_mtime_ns))
            after = keep.stat()
            assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
                before.st_ino, before.st_size, before.st_mtime_ns)

    if change_at == "before_backup":
        still_planned = quarantine_cleanup._still_planned

        def revalidate(*args, **kwargs):
            still_planned(*args, **kwargs)
            change_keep()

        monkeypatch.setattr(quarantine_cleanup, "_still_planned", revalidate)
    elif change_at.startswith("after_claim"):
        prepare = decision_store.prepare_actual_run

        def change_after_claim(step):
            if step == "claim_committed":
                change_keep()

        def prepare_with_change(*args, **kwargs):
            return prepare(*args, **kwargs, _test_failpoint=change_after_claim)

        monkeypatch.setattr(decision_store, "prepare_actual_run", prepare_with_change)
    else:
        consume = mutation_io.consume_copied_source

        def change_before_consume(*args, **kwargs):
            change_keep()
            return consume(*args, **kwargs)

        monkeypatch.setattr(mutation_io, "consume_copied_source", change_before_consume)

    summary = _apply(state_db, plan, path, house, temp, tmp_path)

    assert changes == [change_at]
    assert summary["status"] == "failed" and summary["done"]["restored"] == 0
    assert _state(state_db, ops["body"]) == "restore_planned"
    assert source.read_bytes() == source_bytes and not original.exists()
    assert _rows(state_db, "SELECT verdict FROM decisions WHERE active = 1") == []
    journal = _rows(state_db, "SELECT state FROM operations WHERE action = 'user_quarantine_restore'")
    if change_at == "before_consume":
        assert "restore reference changed before consume" in summary["error"]
        assert journal == [{"state": "failed"}]
    else:
        assert "restore approved reference changed" in summary["error"]
        assert journal == []
    if change_at == "before_backup":
        assert _rows(state_db, "SELECT COUNT(*) AS n FROM actual_runs")[0]["n"] == run_count


def test_restore_does_not_redirect_into_dangling_symlink_target(tmp_path):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    result = _assess(tmp_path, state_db, house, temp, {ops["body"]: "both_preserve_variant"})
    source = Path(paths["body"])
    original = Path(_rows(state_db, "SELECT source_path FROM operations WHERE operation_id = ?",
                          (ops["body"],))[0]["source_path"])
    target = house / "unrelated-missing-file.txt"
    original.symlink_to(target)

    plan, path = _plan(tmp_path, state_db, house, result["batch_id"])

    assert plan["restore"] == []
    blocked = next(entry for entry in plan["blocked"] if entry["operation_id"] == ops["body"])
    assert blocked["blocked_reasons"] == ["restore_destination_occupied"]
    summary = _apply(state_db, plan, path, house, temp, tmp_path)
    assert summary["done"]["restored"] == 0
    assert _state(state_db, ops["body"]) == "restore_planned"
    assert original.is_symlink() and original.readlink() == target and not target.exists()
    assert source.is_file()


def test_apply_refuses_a_plan_whose_state_moved(tmp_path):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    result = _assess(tmp_path, state_db, house, temp, {ops["body"]: "one_copy_ok"})
    plan, path = _plan(tmp_path, state_db, house, result["batch_id"])
    Path(paths["keep"]).write_text("보관본이 바뀌었다", encoding="utf-8")

    with pytest.raises(quarantine_review.QuarantineReviewError, match="state changed"):
        _apply(state_db, plan, path, house, temp, tmp_path)
    assert Path(paths["exact"]).exists() and Path(paths["body"]).exists()
    assert _rows(state_db, "SELECT COUNT(*) AS n FROM operations WHERE action = 'quarantine_purge'")[0]["n"] == 0

    tampered = json.loads(path.read_text(encoding="utf-8"))
    tampered["purge"] = tampered["purge"][:1]
    path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(quarantine_review.QuarantineReviewError, match="plan SHA"):
        _apply(state_db, plan, path, house, temp, tmp_path)


def test_keep_direction_wrong_replaces_through_preferred_copy(tmp_path):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    evidence = tmp_path / "audit" / "body.json"
    evidence.parent.mkdir()
    evidence.write_text('{"read": "격리본에 더 많은 회차"}', encoding="utf-8")
    digest = hashlib.sha256(evidence.read_bytes()).hexdigest()
    keep_bytes = Path(paths["keep"]).read_bytes()
    body_bytes = Path(paths["body"]).read_bytes()
    result = _assess(tmp_path, state_db, house, temp, {ops["body"]: "keep_direction_wrong"},
                     extra={ops["body"]: {"evidence_path": str(evidence), "evidence_sha256": digest}})
    plan, path = _plan(tmp_path, state_db, house, result["batch_id"])
    assert [e["operation_id"] for e in plan["replace"]] == [ops["body"]]
    # The exact copy defers to the keep this replacement displaces.
    assert {e["operation_id"]: e["blocked_reasons"] for e in plan["blocked"]}[ops["exact"]] == [
        "keep_replaced_in_plan"]
    assert plan["purge"] == []

    summary = _apply(state_db, plan, path, house, temp, tmp_path)

    assert summary["status"] == "succeeded", summary["error"]
    [replaced] = summary["details"]["replaced"]
    assert _state(state_db, ops["body"]) == "restored"
    assert _state(state_db, replaced["displaced_operation_id"]) == "cleared"
    restored = _rows(state_db, "SELECT canonical_path, active FROM files WHERE file_id = ?", (ids["body"],))[0]
    displaced = _rows(state_db, "SELECT canonical_path, active FROM files WHERE file_id = ?", (ids["keep"],))[0]
    assert restored["active"] == 1 and Path(restored["canonical_path"]).read_bytes() == body_bytes
    assert displaced["active"] == 0 and Path(displaced["canonical_path"]).read_bytes() == keep_bytes
    assert "replaced_after_ai_audit" in displaced["canonical_path"]
    # A replacement keeps one copy: no relation decision.
    assert _rows(state_db, "SELECT COUNT(*) AS n FROM decisions")[0]["n"] == 0


def test_restored_both_preserve_pair_is_vetoed_for_stage_1(tmp_path):
    """Stage 1 skips a pair with an active distinct/variant decision
    (``active_distinct_decision_for_pair``, consulted by the auditor before it
    creates the review that drives automatic quarantine)."""
    from test_ordered_body_dedup_1_4_1 import _assert_ordered_quarantine, _lines, _prepare_managed_reference, _run

    base = _lines()
    house, temp, state_db, index, _old = _prepare_managed_reference(tmp_path, "합성동일 1-150화.txt", base)
    (temp / "합성동일 1-150화 완결.txt").write_text(_lines(changed=range(0, 5_000, 25)), encoding="utf-8")
    _assert_ordered_quarantine(_run(house, temp, state_db, index), temp)
    [op] = _rows(state_db, "SELECT operation_id, file_id, keep_file_id FROM operations "
                           "WHERE action = 'user_quarantine' AND state = 'committed'")
    conn = decision_store.connect_state_db(state_db)
    try:
        # Control: before the approved restore nothing vetoes the pair.
        assert decision_store.active_distinct_decision_for_pair(conn, op["file_id"], op["keep_file_id"]) is None
    finally:
        conn.close()

    result = _assess(tmp_path, state_db, house, temp, {op["operation_id"]: "both_preserve_variant"})
    plan, path = _plan(tmp_path, state_db, house, result["batch_id"])
    assert [e["operation_id"] for e in plan["restore"]] == [op["operation_id"]]
    summary = quarantine_cleanup.apply(
        state_db, path, house_dir=house, temp_dir=temp, index_path=index,
        confirm_count=plan["action_count"], confirm_plan_sha256=plan["plan_sha256"])
    assert summary["status"] == "succeeded", summary["error"]

    conn = decision_store.connect_state_db(state_db)
    try:
        for left, right in ((op["file_id"], op["keep_file_id"]), (op["keep_file_id"], op["file_id"])):
            veto = decision_store.active_distinct_decision_for_pair(conn, left, right)
            assert veto is not None and veto["verdict"] == "same_work_distinct_variant"
    finally:
        conn.close()
    restored = _rows(state_db, "SELECT active, source FROM files WHERE file_id = ?", (op["file_id"],))[0]
    assert (restored["active"], restored["source"]) == (1, "house")


def _folder_quarantine(state_db, ids, paths, house, temp, tmp_path, name):
    from dedup_mutations import user_quarantine

    approved = house / name
    approved.write_text(Path(paths["keep"]).read_text(encoding="utf-8") + "끝\n", encoding="utf-8")
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(conn, approved, source="house")
        _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
        backup = decision_store.backup_state_db(conn, tmp_path / f"before-{name}.sqlite3")
        decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
    finally:
        conn.close()
    run_id, _ = decision_store.prepare_actual_run(state_db, house, temp, manifest_paths=[approved, paths["keep"]])
    conn = decision_store.connect_state_db(state_db)
    try:
        op = user_quarantine(conn, source_file_id=row["file_id"], keep_file_id=ids["keep"],
                             quarantine_dir=temp / "trash_bin" / "user_approved_discard",
                             run_id=run_id)["operation_id"]
        decision_store.finish_actual_run(conn, run_id, success=True)
    finally:
        conn.close()
    return op


def test_user_approved_discard_folder_waits_for_the_stage_3_sweep(tmp_path):
    """Pre-patch folder approvals (backfilled) are read by the stage-3 sweep."""
    import migrate_quarantine_pipeline
    from test_quarantine_pipeline_migration import _downgrade_to_schema_19

    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    folder_op = _folder_quarantine(state_db, ids, paths, house, temp, tmp_path, "작품 1-400 승인 폐기.txt")
    _downgrade_to_schema_19(state_db)
    migrate_quarantine_pipeline.apply_migration(state_db, house_dir=house, temp_dir=temp, allow_dirty=True)
    assert _state(state_db, folder_op) == "cleared"

    result = _assess(tmp_path, state_db, house, temp, {})
    plan, _ = _plan(tmp_path, state_db, house, result["batch_id"], include_cleared=True)
    assert folder_op in [e["operation_id"] for e in plan["sweep_deferred"]]
    assert folder_op not in [e["operation_id"] for e in plan["purge"]]

    # Stage 2 neither lists it for an AI read nor accepts a verdict on it.
    items = {i["operation_id"]: i for i in quarantine_review.queue_report(state_db)["items"]}
    assert items[folder_op]["category"] == "sweep_deferred"
    with pytest.raises(quarantine_review.QuarantineReviewError, match="stage-3 sweep"):
        _assess(tmp_path, state_db, house, temp, {folder_op: "one_copy_ok"})

    # Once a stage-3 sweep opinion is recorded for the same bytes, it is purgeable.
    import quarantine_pipeline
    inv = {r["operation_id"]: r for r in quarantine_review.queue_report(state_db)["inventory"]}[folder_op]
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            sweep = quarantine_pipeline.create_batch(
                conn, kind="periodic_sweep", tool_version="test", policy_version=quarantine_review.POLICY_VERSION)
            opinion = quarantine_pipeline.insert_assessment(
                conn, batch_id=sweep, subject_kind="quarantine_op", operation_id=folder_op,
                left_file_id=inv["discard_file_id"], right_file_id=inv["current_keep_file_id"],
                left_raw_sha256=inv["discard_raw_sha256"], right_raw_sha256=inv["current_keep_raw_sha256"],
                verdict="one_copy_ok", reason="sweep read", policy_version=quarantine_review.POLICY_VERSION,
                tool_version="test")
            quarantine_pipeline.transition_item(conn, folder_op, "cleared", reason="ai:one_copy_ok",
                                                actor="ai_assessment", batch_id=sweep, assessment_id=opinion)
    finally:
        conn.close()
    plan, _ = _plan(tmp_path, state_db, house, result["batch_id"], name="plan2.json", include_cleared=True)
    assert folder_op in [e["operation_id"] for e in plan["purge"]]


def test_post_patch_human_discard_is_purged_without_ai_and_never_overridden(tmp_path):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    folder_op = _folder_quarantine(state_db, ids, paths, house, temp, tmp_path, "작품 사람이 지움.txt")
    assert _state(state_db, folder_op) == "cleared"
    items = {i["operation_id"]: i for i in quarantine_review.queue_report(state_db)["items"]}
    assert items[folder_op]["category"] == "human_decided"
    with pytest.raises(quarantine_review.QuarantineReviewError, match="human decision takes precedence"):
        _assess(tmp_path, state_db, house, temp, {folder_op: "both_preserve_variant"})
    result = _assess(tmp_path, state_db, house, temp, {})
    plan, _ = _plan(tmp_path, state_db, house, result["batch_id"], include_cleared=True)
    assert folder_op in [e["operation_id"] for e in plan["purge"]]
    assert folder_op in plan["human_decided"]


def test_chained_keeps_and_managed_rejections_are_blocked_in_the_plan(tmp_path):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    result = _assess(tmp_path, state_db, house, temp, {
        ops["chained"]: "one_copy_ok", ops["old_keep"]: "one_copy_ok"})
    plan, path = _plan(tmp_path, state_db, house, result["batch_id"])

    blocked = {e["operation_id"]: e["blocked_reasons"] for e in plan["blocked"]}
    # old_keep is still the keep of the unresolved chained item, even though
    # chained is itself a purge candidate.
    assert f"keep_of_unresolved:{ops['chained']}" in blocked[ops["old_keep"]]
    # chained defers to an inactive recorded keep. Its verdict is against the
    # current keep, so the plan binds it there first, then purges it (no
    # quarantine is left behind because its keep was replaced).
    assert ops["chained"] not in blocked
    moved = [e for e in plan["revalidate_purge"] if e["operation_id"] == ops["chained"]]
    assert moved and moved[0]["keep_file_id"] == ids["new_keep"]
    assert [e["operation_id"] for e in plan["purge"]] == [ops["exact"]]
    summary = _apply(state_db, plan, path, house, temp, tmp_path)
    assert summary["status"] == "succeeded", summary
    assert summary["done"]["revalidated"] == 1 and summary["done"]["purged"] == 2
    conn = decision_store.connect_state_db(state_db)
    try:
        assert conn.execute("SELECT state FROM quarantine_items WHERE operation_id = ?",
                            (ops["chained"],)).fetchone()[0] == "purged"
        group = conn.execute("SELECT action, state FROM operation_groups WHERE action = "
                             "'stage2_lineage_revalidation'").fetchone()
        assert tuple(group) == ("stage2_lineage_revalidation", "committed")
        assert not decision_store.doctor_issues(conn)
    finally:
        conn.close()


def test_auto_clear_that_no_longer_holds_is_not_purged(tmp_path):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    result = _assess(tmp_path, state_db, house, temp, {})
    assert result["auto_cleared"] == [ops["exact"]]
    Path(paths["keep"]).write_text("보관본이 새 판본으로 바뀜\n", encoding="utf-8")
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            decision_store.reconcile_file_metadata(conn, Path(paths["keep"]), source="house")
        _ensure_intake_fingerprint(conn, _file_state(conn, ids["keep"]))
    finally:
        conn.close()
    plan, _ = _plan(tmp_path, state_db, house, result["batch_id"])
    blocked = {e["operation_id"]: e["blocked_reasons"] for e in plan["blocked"]}
    assert "auto_clear_stale" in blocked[ops["exact"]]
    assert plan["purge"] == []


def test_displaced_copy_starts_cleared_in_the_replacement_commit(tmp_path):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    evidence = tmp_path / "audit.json"
    evidence.write_text("{}", encoding="utf-8")
    digest = hashlib.sha256(evidence.read_bytes()).hexdigest()
    result = _assess(tmp_path, state_db, house, temp, {ops["body"]: "keep_direction_wrong"},
                     extra={ops["body"]: {"evidence_path": str(evidence), "evidence_sha256": digest}})
    plan, path = _plan(tmp_path, state_db, house, result["batch_id"])
    summary = _apply(state_db, plan, path, house, temp, tmp_path)
    assert summary["status"] == "succeeded", summary["error"]
    displaced = summary["details"]["replaced"][0]["displaced_operation_id"]
    events = _rows(state_db, "SELECT from_state, to_state, actor, batch_id, assessment_id "
                             "FROM quarantine_item_events WHERE operation_id = ?", (displaced,))
    assert [(e["from_state"], e["to_state"], e["actor"]) for e in events] == [(None, "cleared", "user_approval")]
    assert events[0]["batch_id"] == result["batch_id"] and events[0]["assessment_id"] is None
    # A later plan never marks it stale against the reversed original opinion.
    again = _assess(tmp_path, state_db, house, temp, {})
    later, _ = _plan(tmp_path, state_db, house, again["batch_id"], name="plan-later.json", include_cleared=True)
    reasons = {e["operation_id"]: e["blocked_reasons"] for e in later["blocked"]}
    assert "assessment_stale" not in reasons.get(displaced, [])


def test_finished_batch_and_in_lock_changes_stop_apply(tmp_path, monkeypatch):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    result = _assess(tmp_path, state_db, house, temp, {ops["body"]: "both_preserve_variant"})
    plan, path = _plan(tmp_path, state_db, house, result["batch_id"])
    keep_before = Path(paths["keep"]).read_bytes()

    # The keep changes after apply's own pre-check but before the managed lock
    # runs the restore: the in-lock re-check refuses it.
    real = quarantine_cleanup.build_plan
    calls = {"n": 0}

    def changing(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            Path(paths["keep"]).write_text("바뀐 보관본", encoding="utf-8")
        return real(*args, **kwargs)
    monkeypatch.setattr(quarantine_cleanup, "build_plan", changing)
    summary = _apply(state_db, plan, path, house, temp, tmp_path)
    assert summary["status"] == "failed" and summary["done"]["restored"] == 0
    assert _state(state_db, ops["body"]) == "restore_planned"
    assert _rows(state_db, "SELECT COUNT(*) AS n FROM decisions")[0]["n"] == 0
    Path(paths["keep"]).write_bytes(keep_before)
    monkeypatch.setattr(quarantine_cleanup, "build_plan", real)
    # The old plan no longer matches the files (new keep mtime): a fresh plan is required.
    with pytest.raises(quarantine_review.QuarantineReviewError, match="state changed"):
        _apply(state_db, plan, path, house, temp, tmp_path)
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            decision_store.reconcile_file_metadata(conn, Path(paths["keep"]), source="house")
        _ensure_intake_fingerprint(conn, _file_state(conn, ids["keep"]))
    finally:
        conn.close()
    plan, path = _plan(tmp_path, state_db, house, result["batch_id"], name="plan-fresh.json")
    assert [e["operation_id"] for e in plan["restore"]] == [ops["body"]]
    summary = _apply(state_db, plan, path, house, temp, tmp_path)
    assert summary["status"] == "succeeded", summary["error"]
    with pytest.raises(quarantine_review.QuarantineReviewError, match="already finished"):
        quarantine_cleanup.build_plan(state_db, result["batch_id"], house_dir=house)


def test_assess_refuses_a_changed_inventory(tmp_path):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    batch = _batch_file(tmp_path, state_db, {ops["body"]: "merge_needed"})
    payload = json.loads(batch.read_text(encoding="utf-8"))
    payload["inventory_sha256"] = "0" * 64
    batch.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(quarantine_review.QuarantineReviewError, match="inventory changed"):
        quarantine_cleanup.assess(state_db, batch, house_dir=house, temp_dir=temp)


def test_interrupted_replacement_is_finished_by_the_next_plan(tmp_path, monkeypatch):
    import library_management

    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    evidence = tmp_path / "audit.json"
    evidence.write_text("{}", encoding="utf-8")
    digest = hashlib.sha256(evidence.read_bytes()).hexdigest()
    keep_bytes = Path(paths["keep"]).read_bytes()
    result = _assess(tmp_path, state_db, house, temp, {ops["body"]: "keep_direction_wrong"},
                     extra={ops["body"]: {"evidence_path": str(evidence), "evidence_sha256": digest}})
    plan, path = _plan(tmp_path, state_db, house, result["batch_id"])

    def crash(*_args, **_kwargs):
        raise RuntimeError("crash between the two moves")
    monkeypatch.setattr(library_management, "user_quarantine", crash)
    summary = _apply(state_db, plan, path, house, temp, tmp_path)
    assert summary["status"] == "failed"
    assert _state(state_db, ops["body"]) == "restored"
    assert _rows(state_db, "SELECT active FROM files WHERE file_id = ?", (ids["keep"],))[0]["active"] == 1
    monkeypatch.undo()

    resume, resume_path = _plan(tmp_path, state_db, house, result["batch_id"], name="plan-resume.json")
    assert [e["operation_id"] for e in resume["resume_replace"]] == [ops["body"]]
    summary = _apply(state_db, resume, resume_path, house, temp, tmp_path)
    assert summary["status"] == "succeeded", summary["error"]
    displaced = summary["details"]["resumed"][0]["displaced_operation_id"]
    assert _state(state_db, displaced) == "cleared"
    moved = _rows(state_db, "SELECT canonical_path, active FROM files WHERE file_id = ?", (ids["keep"],))[0]
    assert moved["active"] == 0 and Path(moved["canonical_path"]).read_bytes() == keep_bytes


def _large_pair(tmp_path, quarantine_evidence=None):
    """House keep + quarantined copy differing by one line, >100k chars."""
    from dedup_mutations import user_quarantine

    house, temp = tmp_path / "house", tmp_path / "temp"
    house.mkdir()
    (temp / "trash_bin").mkdir(parents=True)
    lines = [f"{n}화 대용량 본문 {n} 번째 줄은 각자 다른 문장으로 길게 이어진다 {n * 7919 % 100003}\n" for n in range(1, 5001)]
    keep, copy = house / "대용량 1-5000 완.txt", house / "대용량 1-5000.txt"
    keep.write_text("".join(lines), encoding="utf-8")
    lines[2500] = "2501화 한 줄만 고친 판본\n"
    copy.write_text("".join(lines), encoding="utf-8")
    state_db = tmp_path / ".state" / "dedup.sqlite3"
    conn = decision_store.initialize_state_db(state_db)
    try:
        keep_id = _register(conn, keep)
        copy_id = _register(conn, copy)
        backup = decision_store.backup_state_db(conn, state_db.parent / "b.sqlite3")
        decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
    finally:
        conn.close()
    run_id, _ = decision_store.prepare_actual_run(state_db, house, temp, manifest_paths=[keep, copy])
    conn = decision_store.connect_state_db(state_db)
    try:
        op = user_quarantine(conn, source_file_id=copy_id, keep_file_id=keep_id,
                             quarantine_dir=temp / "trash_bin" / "ordered_body_duplicates", run_id=run_id,
                             quarantine_evidence=quarantine_evidence)
        decision_store.finish_actual_run(conn, run_id, success=True)
    finally:
        conn.close()
    return state_db, house, temp, op["operation_id"]


def _register(conn, path):
    with decision_store.transaction(conn):
        row = decision_store.reconcile_file_metadata(conn, path, source="house")
    _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
    return row["file_id"]


def test_computed_auto_clear_stays_clear_in_the_plan(tmp_path):
    state_db, house, temp, op = _large_pair(tmp_path)
    batch = tmp_path / "empty.json"
    batch.write_text('{"kind": "quarantine_assessments", "assessments": []}', encoding="utf-8")
    result = quarantine_cleanup.assess(state_db, batch, house_dir=house, temp_dir=temp, compute_copy_selection=True)
    assert result["auto_cleared"] == [op]
    plan = quarantine_cleanup.build_plan(state_db, result["batch_id"], house_dir=house)
    assert [e["operation_id"] for e in plan["purge"]] == [op]
    assert len(plan["purge_preview_sha256"]) == 1


def _human_decision(state_db, left, right, verdict):
    """Insert an active post-patch human decision (fresh DB: cutoff 0)."""
    conn = sqlite3.connect(str(state_db))
    try:
        ids = sorted((left, right))
        fps = [conn.execute("SELECT current_fingerprint_id FROM files WHERE file_id = ?", (f,)).fetchone()[0]
               for f in ids]
        works = [conn.execute("INSERT INTO works(display_title) VALUES ('w')").lastrowid for _ in ids]
        variants = [conn.execute("INSERT INTO variants(work_bucket_id) VALUES (?)", (w,)).lastrowid for w in works]
        conn.execute(
            "INSERT INTO decisions(left_work_id, left_variant_id, right_work_id, right_variant_id, "
            "left_file_id, right_file_id, left_fingerprint_id, right_fingerprint_id, verdict, evidence_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (works[0], variants[0], works[1], variants[1], ids[0], ids[1], fps[0], fps[1], verdict,
             '{"actor": "local_user"}'))
        conn.commit()
    finally:
        conn.close()


def test_post_patch_human_relation_blocks_restores_and_ai_rejudging(tmp_path):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    result = _assess(tmp_path, state_db, house, temp, {ops["body"]: "both_preserve_variant"})
    _human_decision(state_db, ids["body"], ids["keep"], "distinct_work")
    plan, _ = _plan(tmp_path, state_db, house, result["batch_id"])
    blocked = {e["operation_id"]: e["blocked_reasons"] for e in plan["blocked"]}
    assert "human_relation_conflict" in blocked[ops["body"]]
    assert plan["restore"] == []
    with pytest.raises(quarantine_review.QuarantineReviewError, match="human decision takes precedence"):
        _assess(tmp_path, state_db, house, temp, {ops["body"]: "one_copy_ok"}, extra=None)


def test_human_discard_with_matching_same_content_and_old_ai_hold_is_purged(tmp_path):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    folder_op = _folder_quarantine(state_db, ids, paths, house, temp, tmp_path, "사람 확인 폐기.txt")
    discard = _rows(state_db, "SELECT file_id FROM operations WHERE operation_id = ?", (folder_op,))[0]["file_id"]
    _human_decision(state_db, discard, ids["keep"], "same_content")
    inv = {r["operation_id"]: r for r in quarantine_review.queue_report(state_db)["inventory"]}[folder_op]
    conn = sqlite3.connect(str(state_db))
    try:   # an old AI "preserve" opinion for these exact bytes
        fps = [conn.execute("SELECT current_fingerprint_id FROM files WHERE file_id = ?", (f,)).fetchone()[0]
               for f in (discard, ids["keep"])]
        assessment = {"version": 1, "actor": "ai", "disposition": "preserve", "classification": "x",
                      "reason": "old", "evidence_path": "/x", "evidence_sha256": "0" * 64, "run_id": "r",
                      "raw_sha256_by_file_id": {discard: inv["discard_raw_sha256"],
                                                ids["keep"]: inv["current_keep_raw_sha256"]}}
        conn.execute("INSERT INTO review_items(candidate_file_id, reference_file_id, left_fingerprint_id, "
                     "right_fingerprint_id, classification, state, evidence_json) VALUES (?,?,?,?,?,?,?)",
                     (discard, ids["keep"], fps[0], fps[1], "x", "superseded",
                      json.dumps({"ai_review_assessment": assessment})))
        conn.commit()
    finally:
        conn.close()
    item = {i["operation_id"]: i for i in quarantine_review.queue_report(state_db)["items"]}[folder_op]
    assert item["category"] == "human_decided"
    assert "prior_ai_hold" in item["reasons"]
    assert not {"human_relation_conflict", "human_relation_linked"} & set(item["reasons"])
    result = _assess(tmp_path, state_db, house, temp, {})
    plan, _ = _plan(tmp_path, state_db, house, result["batch_id"], include_cleared=True)
    assert folder_op in [e["operation_id"] for e in plan["purge"]]


def test_replacement_failing_before_its_first_move_leaves_nothing_to_resume(tmp_path, monkeypatch):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    evidence = tmp_path / "audit.json"
    evidence.write_text("{}", encoding="utf-8")
    digest = hashlib.sha256(evidence.read_bytes()).hexdigest()
    result = _assess(tmp_path, state_db, house, temp, {ops["body"]: "keep_direction_wrong"},
                     extra={ops["body"]: {"evidence_path": str(evidence), "evidence_sha256": digest}})
    plan, path = _plan(tmp_path, state_db, house, result["batch_id"])

    def refuse(*_args, **_kwargs):
        raise quarantine_review.QuarantineReviewError("re-check failed in the lock")
    monkeypatch.setattr(quarantine_cleanup, "_still_planned", refuse)
    assert _apply(state_db, plan, path, house, temp, tmp_path)["status"] == "failed"
    monkeypatch.undo()
    assert _rows(state_db, "SELECT COUNT(*) AS n FROM quarantine_intents WHERE kind = 'replacement'")[0]["n"] == 0
    again, _ = _plan(tmp_path, state_db, house, result["batch_id"], name="plan-again.json")
    assert again["resume_replace"] == [] and [e["operation_id"] for e in again["replace"]] == [ops["body"]]


def test_resume_is_blocked_when_the_displaced_copy_changed_on_disk(tmp_path, monkeypatch):
    import library_management

    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    evidence = tmp_path / "audit.json"
    evidence.write_text("{}", encoding="utf-8")
    digest = hashlib.sha256(evidence.read_bytes()).hexdigest()
    result = _assess(tmp_path, state_db, house, temp, {
        ops["body"]: "keep_direction_wrong", ops["old_keep"]: "distinct_work"},
                     extra={ops["body"]: {"evidence_path": str(evidence), "evidence_sha256": digest}})
    plan, path = _plan(tmp_path, state_db, house, result["batch_id"])
    monkeypatch.setattr(library_management, "user_quarantine",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash")))
    assert _apply(state_db, plan, path, house, temp, tmp_path)["status"] == "failed"
    monkeypatch.undo()
    keep = Path(paths["keep"])
    original, before = keep.read_bytes(), keep.stat()
    keep.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    os.utime(keep, ns=(before.st_atime_ns, before.st_mtime_ns))
    resume, resume_path = _plan(tmp_path, state_db, house, result["batch_id"], name="plan-resume.json")
    assert resume["resume_replace"] == []
    blocked = next(entry for entry in resume["blocked"] if entry["operation_id"] == ops["body"])
    assert blocked["blocked_reasons"] == ["resume_displaced_changed"]
    summary = _apply(state_db, resume, resume_path, house, temp, tmp_path)
    assert summary["status"] == "needs_review", summary["error"]
    assert summary["problems"] == [f"replacement_resume_pending:{ops['body']}"]
    assert [entry["operation_id"] for entry in summary["details"]["restored"]] == [ops["old_keep"]]
    [batch] = _rows(state_db, "SELECT finished_at FROM review_batches WHERE batch_id = ?", (result["batch_id"],))
    assert batch["finished_at"] is None

    keep.write_bytes(original)
    os.utime(keep, ns=(before.st_atime_ns, before.st_mtime_ns))
    retry, retry_path = _plan(tmp_path, state_db, house, result["batch_id"], name="plan-retry.json")
    assert [entry["operation_id"] for entry in retry["resume_replace"]] == [ops["body"]]
    summary = _apply(state_db, retry, retry_path, house, temp, tmp_path)
    assert summary["status"] == "succeeded", summary["error"]
    assert summary["done"]["resumed"] == 1 and summary["done"]["restored"] == 0
    [batch] = _rows(state_db, "SELECT finished_at FROM review_batches WHERE batch_id = ?", (result["batch_id"],))
    assert batch["finished_at"]


def test_commit_evidence_keeps_status_and_lengths():
    import quarantine_pipeline

    op = {"operation_id": 1, "action": "user_quarantine", "file_id": "D", "keep_file_id": "K",
          "expected_fingerprint_id": 1, "expected_keep_fingerprint_id": 2, "source_sha256": "d" * 64}

    def round_trip(copy):
        summary = quarantine_review.summarize_evidence({"copy_selection": copy}, discard_side="left", source="commit")
        row = quarantine_pipeline.evidence_row(op, keep_raw_sha256="k" * 64, summary=summary,
                                               source="commit", completeness="auto")
        restored = quarantine_review.summary_from_evidence_row(
            {**row, "evidence_sha256": "e" * 64, "copy_selection_preferred_role": row["copy_selection_preferred_role"]})
        return row, quarantine_review._evidence_reasons(restored)

    ok = {"coverage_ppm": 990_000, "source_chars": 200_000, "max_unmatched_chars": 100}
    uncompared = {"version": "copy-selection-v2", "action": "policy_default", "status": "character_refinement_only",
                  "left_to_right": ok, "right_to_left": ok}
    row, reasons = round_trip(uncompared)
    assert row["completeness"] != "full" and "copy_selection_uncompared" in reasons
    wide_reverse = {"version": "copy-selection-v2", "action": "prefer_copy", "preferred_side": "right",
                    "status": "compared", "left_to_right": ok,
                    "right_to_left": {"coverage_ppm": 960_000, "source_chars": 200_000, "max_unmatched_chars": 8_000}}
    row, reasons = round_trip(wide_reverse)
    assert row["completeness"] == "one_direction" and "one_direction_evidence" in reasons


def test_post_patch_human_same_content_forbids_ai_restore(tmp_path):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    # The AI asked for a restore before the person decided.
    result = _assess(tmp_path, state_db, house, temp, {ops["body"]: "both_preserve_variant"})
    _human_decision(state_db, ids["body"], ids["keep"], "same_content")
    item = {i["operation_id"]: i for i in quarantine_review.queue_report(state_db)["items"]}[ops["body"]]
    assert item["human_same_content"]
    assert not {"human_relation_conflict", "human_relation_linked"} & set(item["reasons"])
    plan, _ = _plan(tmp_path, state_db, house, result["batch_id"])
    blocked = {e["operation_id"]: e["blocked_reasons"] for e in plan["blocked"]}
    assert "human_same_content" in blocked[ops["body"]]
    assert plan["restore"] == [] and plan["replace"] == []
    for verdict in ("both_preserve_variant", "distinct_work", "keep_direction_wrong"):
        with pytest.raises(quarantine_review.QuarantineReviewError, match="forbids"):
            _assess(tmp_path, state_db, house, temp, {ops["body"]: verdict},
                    extra={ops["body"]: {"evidence_path": "/x", "evidence_sha256": "0" * 64}})
    # Keeping one copy agrees with the person.
    agreed = _assess(tmp_path, state_db, house, temp, {ops["body"]: "one_copy_ok"})
    assert _state(state_db, ops["body"]) == "cleared"
    plan, _ = _plan(tmp_path, state_db, house, agreed["batch_id"], name="plan-agreed.json")
    assert ops["body"] in [e["operation_id"] for e in plan["purge"]]


def test_resume_follows_only_the_latest_intent_and_its_own_restore(tmp_path, monkeypatch):
    import library_management

    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    evidence = tmp_path / "audit.json"
    evidence.write_text("{}", encoding="utf-8")
    digest = hashlib.sha256(evidence.read_bytes()).hexdigest()
    result = _assess(tmp_path, state_db, house, temp, {ops["body"]: "keep_direction_wrong"},
                     extra={ops["body"]: {"evidence_path": str(evidence), "evidence_sha256": digest}})
    plan, path = _plan(tmp_path, state_db, house, result["batch_id"])
    monkeypatch.setattr(library_management, "user_quarantine",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash")))
    assert _apply(state_db, plan, path, house, temp, tmp_path)["status"] == "failed"
    monkeypatch.undo()
    control, _ = _plan(tmp_path, state_db, house, result["batch_id"], name="plan-control.json")
    assert [e["operation_id"] for e in control["resume_replace"]] == [ops["body"]]
    # A newer intent whose restore is not this replacement's own (e.g. the
    # item was later restored by hand) supersedes the old one: no resume.
    conn = sqlite3.connect(str(state_db))
    try:
        row = conn.execute("SELECT batch_id, assessment_id, payload_json FROM quarantine_intents "
                           "WHERE kind = 'replacement' ORDER BY intent_id DESC LIMIT 1").fetchone()
        payload = {**json.loads(row[2]), "restore_operation_id": ops["body"]}
        conn.execute("INSERT INTO quarantine_intents(kind, operation_id, batch_id, assessment_id, payload_json) "
                     "VALUES ('replacement', ?, ?, ?, ?)", (ops["body"], row[0], row[1], json.dumps(payload)))
        conn.commit()
    finally:
        conn.close()
    again, _ = _plan(tmp_path, state_db, house, result["batch_id"], name="plan-again.json")
    assert again["resume_replace"] == []


def test_replace_aimed_at_a_resumed_keep_is_blocked():
    entry = {"operation_id": 2, "discard_file_id": "B", "keep_file_id": "K", "destination_rel": "b.txt"}
    plan = {"replace": [entry], "restore": [], "purge": [], "blocked": [],
            "resume_replace": [{"operation_id": 1, "displaced_file_id": "K"}]}
    quarantine_cleanup._cross_item_rules(plan, {})
    assert plan["replace"] == []
    assert plan["blocked"][0]["blocked_reasons"] == ["keep_replaced_in_plan"]


def test_uncompared_commit_proof_survives_sqlite_and_is_not_auto_cleared(tmp_path):
    ok = {"coverage_ppm": 990_000, "source_chars": 200_000, "max_unmatched_chars": 100}
    summary = quarantine_review.summarize_evidence(
        {"copy_selection": {"version": "copy-selection-v2", "action": "policy_default",
                            "status": "character_refinement_only", "left_to_right": ok, "right_to_left": ok}},
        discard_side="left", source="commit")
    state_db, house, temp, op_id = _large_pair(tmp_path, quarantine_evidence=summary)
    row = _rows(state_db, "SELECT evidence_source, completeness, copy_selection_status, forward_source_chars, "
                          "reverse_source_chars FROM quarantine_evidence WHERE operation_id = ?", (op_id,))[0]
    assert row["evidence_source"] == "commit" and row["completeness"] != "full"
    assert row["copy_selection_status"] == "character_refinement_only"
    assert row["forward_source_chars"] == 200_000 and row["reverse_source_chars"] == 200_000
    item = {i["operation_id"]: i for i in quarantine_review.queue_report(state_db)["items"]}[op_id]
    assert item["category"] == "needs_ai" and "copy_selection_uncompared" in item["reasons"]
