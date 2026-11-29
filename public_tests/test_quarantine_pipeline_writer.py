"""Schema-20 writers: quarantine commits record evidence/items; purge/restore move state."""
import sqlite3

import pytest

import decision_store
import quarantine_pipeline
import quarantine_review
from dedup_mutations import _ensure_intake_fingerprint, _file_state, user_quarantine
from library_management import apply_purge, apply_restore, purge_preview, restore_preview
from test_quarantine_review import _quarantine_fixture


def _rows(state_db, sql, params=()):
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def _item(state_db, operation_id):
    rows = _rows(state_db, "SELECT * FROM quarantine_items WHERE operation_id = ?", (operation_id,))
    return rows[0] if rows else None


def _evidence(state_db, operation_id):
    rows = _rows(state_db, "SELECT * FROM quarantine_evidence WHERE operation_id = ?", (operation_id,))
    return rows[0] if rows else None


def test_every_quarantine_commit_records_evidence_and_item(tmp_path):
    state_db, ids, ops, paths, _ = _quarantine_fixture(tmp_path)

    committed = _rows(state_db, "SELECT operation_id FROM operations WHERE state = 'committed' "
                                "AND action IN ('user_quarantine', 'exact_quarantine')")
    assert {r["operation_id"] for r in committed} == set(ops.values())
    for operation_id in ops.values():
        item = _item(state_db, operation_id)
        assert item["state"] == "pending_ai"
        events = _rows(state_db, "SELECT * FROM quarantine_item_events WHERE operation_id = ?", (operation_id,))
        assert [(e["from_state"], e["to_state"], e["actor"]) for e in events] == [(None, "pending_ai", "writer")]
    exact = _evidence(state_db, ops["exact"])
    assert (exact["evidence_source"], exact["completeness"], exact["classification"]) == (
        "commit", "full", "exact_raw_sha256")
    assert exact["discard_raw_sha256"] == exact["keep_raw_sha256"]
    body = _evidence(state_db, ops["body"])
    assert (body["evidence_source"], body["completeness"]) == ("none", "missing")
    # The chained item's keep was quarantined afterwards: its projection now
    # points at the keep that file deferred to.
    assert _item(state_db, ops["chained"])["current_keep_file_id"] == ids["new_keep"]


def test_caller_proof_is_stored_as_commit_evidence(tmp_path):
    state_db, ids, ops, paths, _ = _quarantine_fixture(tmp_path)
    house, temp = tmp_path / "house", tmp_path / "temp"
    extra = house / "작품 또 다른 사본.txt"
    extra.write_text("같은 본문\n" * 10, encoding="utf-8")
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(conn, extra, source="house")
        _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
        backup = decision_store.backup_state_db(conn, state_db.parent / "before-extra.sqlite3")
        decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
    finally:
        conn.close()
    run_id, _ = decision_store.prepare_actual_run(
        state_db, house, temp, manifest_paths=[extra, paths["keep"]])
    proof = quarantine_review.summarize_evidence({
        "copy_selection": {
            "version": "copy-selection-v2", "action": "policy_default", "preferred_side": None,
            "left_to_right": {"coverage_ppm": 990_000, "max_unmatched_chars": 3},
            "right_to_left": {"coverage_ppm": 970_000, "max_unmatched_chars": 40},
            "gaps": [{"side": "right", "normalized_range": [10, 900], "kind": "unique_or_revised"}],
        },
        "classification": "ordered_body_match",
    }, discard_side="left", source="commit")
    conn = decision_store.connect_state_db(state_db)
    try:
        result = user_quarantine(
            conn, source_file_id=row["file_id"], keep_file_id=ids["keep"],
            quarantine_dir=temp / "trash_bin" / "ordered_body_duplicates", run_id=run_id,
            quarantine_evidence=proof,
        )
        decision_store.finish_actual_run(conn, run_id, success=True)
    finally:
        conn.close()
    evidence = _evidence(state_db, result["operation_id"])
    assert (evidence["evidence_source"], evidence["completeness"]) == ("commit", "full")
    assert (evidence["forward_coverage_ppm"], evidence["reverse_coverage_ppm"]) == (990_000, 970_000)
    assert evidence["copy_selection_action"] == "policy_default"
    assert '"role": "keep"' in evidence["gaps_json"]


def test_failed_evidence_write_keeps_the_operation_uncommitted_and_resume_records_it(tmp_path, monkeypatch):
    state_db, ids, ops, paths, _ = _quarantine_fixture(tmp_path)
    house, temp = tmp_path / "house", tmp_path / "temp"
    loose = house / "단독 사본.txt"
    loose.write_text("단독 본문", encoding="utf-8")
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(conn, loose, source="house")
        _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
        backup = decision_store.backup_state_db(conn, state_db.parent / "before-loose.sqlite3")
        decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
    finally:
        conn.close()
    run_id, _ = decision_store.prepare_actual_run(
        state_db, house, temp, manifest_paths=[loose, paths["keep"]])

    def broken(*_args, **_kwargs):
        raise RuntimeError("evidence store unavailable")
    monkeypatch.setattr(quarantine_pipeline, "record_evidence", broken)
    conn = decision_store.connect_state_db(state_db)
    try:
        with pytest.raises(RuntimeError, match="evidence store unavailable"):
            user_quarantine(
                conn, source_file_id=row["file_id"], keep_file_id=ids["keep"],
                quarantine_dir=temp / "trash_bin" / "user_discard_quarantine", run_id=run_id,
            )
        [op] = conn.execute(
            "SELECT operation_id, state FROM operations WHERE file_id = ? AND action = 'user_quarantine'",
            (row["file_id"],)).fetchall()
        assert op["state"] == "db_done"
        assert _item(state_db, op["operation_id"]) is None
        monkeypatch.undo()
        # Recovery resumes db_done -> committed through the same transition.
        with decision_store.transaction(conn):
            decision_store.transition_operation(conn, op["operation_id"], "committed")
        decision_store.finish_actual_run(conn, run_id, success=True)
    finally:
        conn.close()
    assert _item(state_db, op["operation_id"])["state"] == "pending_ai"
    assert _evidence(state_db, op["operation_id"]) is not None


def test_managed_purge_and_restore_move_item_state(tmp_path):
    state_db, ids, ops, paths, _ = _quarantine_fixture(tmp_path)
    house, temp = tmp_path / "house", tmp_path / "temp"
    plan = purge_preview(state_db, operation_ids=[ops["exact"]])
    assert plan["apply_available"], plan["blocked_reasons"]
    apply_purge(state_db, house_dir=house, temp_dir=temp, operation_ids=[ops["exact"]],
                confirm_count=1, confirm_plan_sha256=plan["plan_sha256"])
    assert _item(state_db, ops["exact"])["state"] == "purged"

    restore = restore_preview(state_db, house_dir=house, operation_id=ops["body"],
                              reference_file_id=ids["keep"], verdict="same_work_distinct_variant",
                              note="둘 다 보존")
    assert restore["apply_available"], restore["blocked_reasons"]
    apply_restore(state_db, house_dir=house, temp_dir=temp, index_path=tmp_path / "index.json",
                  operation_id=ops["body"], reference_file_id=ids["keep"],
                  verdict="same_work_distinct_variant", note="둘 다 보존",
                  confirm_count=1, confirm_plan_sha256=restore["plan_sha256"])
    item = _item(state_db, ops["body"])
    assert item["state"] == "restored"
    events = _rows(state_db, "SELECT from_state, to_state, actor, related_operation_id "
                             "FROM quarantine_item_events WHERE operation_id = ? ORDER BY event_id",
                   (ops["body"],))
    assert [(e["from_state"], e["to_state"], e["actor"]) for e in events] == [
        (None, "pending_ai", "writer"), ("pending_ai", "restored", "writer")]
    assert events[-1]["related_operation_id"] is not None
    # The queue no longer lists disposed items.
    report = quarantine_review.queue_report(state_db, hash_files=False)
    assert {i["operation_id"] for i in report["items"]} == {ops["chained"], ops["old_keep"]}


def test_hold_folder_and_keepless_discards_start_in_their_state():
    base = {"keep_file_id": "k", "quarantine_path": "/t/trash_bin/AI_followup_originals/a.txt"}
    assert quarantine_pipeline.initial_state(base)[0] == "hold_merge"
    base["quarantine_path"] = "/t/trash_bin/user_approved_discard/a.txt"
    assert quarantine_pipeline.initial_state(base)[0] == "cleared"
    assert quarantine_pipeline.initial_state(
        {"keep_file_id": None, "quarantine_path": "/t/trash_bin/user_discard_quarantine/a.txt"}
    ) == ("cleared", "user_discard_without_keep")
    assert quarantine_pipeline.initial_state(
        {"keep_file_id": "k", "quarantine_path": "/t/trash_bin/ordered_body_duplicates/a.txt"}
    )[0] == "pending_ai"


def test_ordered_body_auto_quarantine_stores_its_pinned_proof(tmp_path):
    from test_ordered_body_dedup_1_4_1 import _assert_ordered_quarantine, _lines, _prepare_managed_reference, _run

    base = _lines()
    changed = _lines(changed=range(0, 5_000, 25))
    house, temp, state_db, index, _old = _prepare_managed_reference(tmp_path, "합성동일 1-150화.txt", base)
    (temp / "합성동일 1-150화 완결.txt").write_text(changed, encoding="utf-8")

    _assert_ordered_quarantine(_run(house, temp, state_db, index), temp)

    [op] = _rows(state_db, "SELECT operation_id FROM operations WHERE action = 'user_quarantine' "
                           "AND state = 'committed' AND quarantine_path LIKE '%ordered_body_duplicates%'")
    evidence = _evidence(state_db, op["operation_id"])
    assert evidence["evidence_source"] == "commit"
    assert evidence["forward_coverage_ppm"] >= 950_000
    assert evidence["copy_selection_version"] == "copy-selection-v2"
    assert evidence["coordinate_mode"] == "same_coordinates"
    assert evidence["pair_policy_version"]
    assert evidence["completeness"] in ("full", "one_direction")
    assert _item(state_db, op["operation_id"])["state"] == "pending_ai"
