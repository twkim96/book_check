"""Stage-2 cleanup: assess (DB only), plan (read-only), apply (managed paths only)."""
import hashlib
import json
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
    assert summary["done"] == {"replaced": 0, "restored": 1, "purged": 1}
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


def test_user_approved_discard_folder_waits_for_the_stage_3_sweep(tmp_path):
    from dedup_mutations import user_quarantine

    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    approved = house / "작품 1-400 승인 폐기.txt"
    approved.write_text(Path(paths["keep"]).read_text(encoding="utf-8") + "끝\n", encoding="utf-8")
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(conn, approved, source="house")
        _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
        backup = decision_store.backup_state_db(conn, tmp_path / "before-approved.sqlite3")
        decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
    finally:
        conn.close()
    run_id, _ = decision_store.prepare_actual_run(state_db, house, temp, manifest_paths=[approved, paths["keep"]])
    conn = decision_store.connect_state_db(state_db)
    try:
        folder_op = user_quarantine(conn, source_file_id=row["file_id"], keep_file_id=ids["keep"],
                                    quarantine_dir=temp / "trash_bin" / "user_approved_discard",
                                    run_id=run_id)["operation_id"]
        decision_store.finish_actual_run(conn, run_id, success=True)
    finally:
        conn.close()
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


def test_chained_keeps_and_managed_rejections_are_blocked_in_the_plan(tmp_path):
    state_db, ids, ops, paths, house, temp = _setup(tmp_path)
    result = _assess(tmp_path, state_db, house, temp, {
        ops["chained"]: "one_copy_ok", ops["old_keep"]: "one_copy_ok"})
    plan, _ = _plan(tmp_path, state_db, house, result["batch_id"])

    blocked = {e["operation_id"]: e["blocked_reasons"] for e in plan["blocked"]}
    # old_keep is still the keep of the unresolved chained item, even though
    # chained is itself a purge candidate.
    assert f"keep_of_unresolved:{ops['chained']}" in blocked[ops["old_keep"]]
    # chained defers to an inactive recorded keep: the managed purge would refuse it.
    assert any(r.startswith("preview:") for r in blocked[ops["chained"]])
    assert [e["operation_id"] for e in plan["purge"]] == [ops["exact"]]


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
