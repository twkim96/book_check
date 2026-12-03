import json
from contextlib import closing

import pytest

import decision_store
import quarantine_pipeline
import stage3_cleanup
import stage3_sweep
from quarantine_review import QuarantineReviewError
from test_stage3_sweep import _pair, library  # noqa: F401  (fixture)


def _batch(tmp_path, report, assessments, name="verdicts.json"):
    path = tmp_path / name
    path.write_text(json.dumps({"kind": "sweep_assessments", "inventory_sha256": report["inventory_sha256"],
                                "assessments": assessments}), encoding="utf-8")
    return path


def _verdict(pair, verdict, preferred=None, reason="read the gaps"):
    entry = {"left_file_id": pair["left_file_id"], "right_file_id": pair["right_file_id"],
             "left_raw_sha256": pair["left_raw_sha256"], "right_raw_sha256": pair["right_raw_sha256"],
             "verdict": verdict, "preferred_file_id": preferred, "reason": reason,
             "read_ranges": [{"chars": 1200}]}
    if verdict == "human_needed":
        entry.update(question="어느 판을 남길까요?", options=["왼쪽", "오른쪽"])
    return entry


def _roots(library):
    temp = library["house"].parent / "temp"
    temp.mkdir(exist_ok=True)
    return {"house_dir": library["house"], "temp_dir": temp}


def test_assess_rejects_verdicts_the_sweep_did_not_ask_for(library, tmp_path):
    ids = library["ids"]
    roots = _roots(library)
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    longer = _pair(report, ids, "orig", "longer")
    unrelated = _pair(report, ids, "orig", "other_volume")
    cases = [
        ([_verdict(unrelated, "distinct_work")], "not a sweep pair"),
        ([_verdict(longer, "keep_direction_wrong", ids["longer"])], "invalid file-pair verdict"),
        ([_verdict(longer, "one_copy_ok")], "must name the copy"),
        ([dict(_verdict(longer, "one_copy_ok", ids["longer"]), left_raw_sha256="0" * 64)], "SHA changed"),
    ]
    for index, (entries, message) in enumerate(cases):
        with pytest.raises(QuarantineReviewError, match=message):
            stage3_cleanup.assess(library["state_db"], library["cache"],
                                  _batch(tmp_path, report, entries, f"bad{index}.json"), **roots)
    stale = dict(report, inventory_sha256="f" * 64)
    with pytest.raises(QuarantineReviewError, match="inventory changed"):
        stage3_cleanup.assess(library["state_db"], library["cache"],
                              _batch(tmp_path, stale, [], "stale.json"), **roots)


def test_approved_sweep_quarantines_one_copy_and_holds_merges(library, tmp_path):
    ids = library["ids"]
    roots = _roots(library)
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    longer = _pair(report, ids, "orig", "longer")
    halves = _pair(report, ids, "left_half", "right_half")
    assert _pair(report, ids, "orig", "copy")["category"] == "auto_one_copy"
    result = stage3_cleanup.assess(
        library["state_db"], library["cache"],
        _batch(tmp_path, report, [_verdict(longer, "one_copy_ok", ids["longer"]),
                                  _verdict(halves, "merge_needed", ids["left_half"])]), **roots)
    assert result["assessed_count"] == 2 and result["auto_pair_count"] == 1
    batch_id = result["batch_id"]

    plan = stage3_cleanup.build_plan(library["state_db"], batch_id, **roots)
    keeps = {e["discard_file_id"]: e["keep_file_id"] for e in plan["quarantine"]}
    # The original goes into the longer edition; the automatic copy pair
    # either follows it there (keep chain) or yields to the AI verdict.
    assert keeps[ids["orig"]] == ids["longer"]
    assert set(keeps.values()) == {ids["longer"]}
    assert not [b for b in plan["blocked"] if ids["orig"] in (b["left_file_id"], b["right_file_id"])]
    assert [h["verdict"] for h in plan["hold"]] == ["merge_needed"]
    assert plan["action_count"] == len(plan["quarantine"])

    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    with pytest.raises(QuarantineReviewError, match="confirmation"):
        stage3_cleanup.apply(library["state_db"], plan_path, index_path=tmp_path / "index.json",
                             confirm_count=plan["action_count"] + 1, confirm_plan_sha256=plan["plan_sha256"], **roots)
    assert library["paths"]["orig"].exists()

    summary = stage3_cleanup.apply(library["state_db"], plan_path, index_path=tmp_path / "index.json",
                                   confirm_count=plan["action_count"], confirm_plan_sha256=plan["plan_sha256"],
                                   **roots)
    assert summary["status"] == "succeeded" and summary["done"]["quarantined"] == len(plan["quarantine"])
    assert not library["paths"]["orig"].exists()
    moved = list((roots["temp_dir"] / "trash_bin" / "sweep_one_copy").rglob("*.txt"))
    assert len(moved) == len(plan["quarantine"])

    conn = decision_store.connect_state_db(library["state_db"])
    try:
        op = conn.execute("SELECT operation_id, keep_file_id FROM operations WHERE action = 'user_quarantine' "
                          "AND file_id = ?", (ids["orig"],)).fetchone()
        assert op["keep_file_id"] == ids["longer"]
        item = conn.execute("SELECT state, state_reason FROM quarantine_items WHERE operation_id = ?",
                            (op["operation_id"],)).fetchone()
        # Cleared by the batch approval, not recorded as a direct human discard.
        assert item["state"] == "cleared" and item["state_reason"].startswith("user_approval:sweep:")
        event = conn.execute("SELECT actor FROM quarantine_item_events WHERE operation_id = ? "
                             "ORDER BY event_id DESC LIMIT 1", (op["operation_id"],)).fetchone()
        assert event["actor"] == "user_approval"
        batch = conn.execute("SELECT finished_at FROM review_batches WHERE batch_id = ?", (batch_id,)).fetchone()
        assert batch["finished_at"] is not None
        assert not decision_store.doctor_issues(conn)
    finally:
        conn.close()


def test_relation_verdicts_record_an_approval_that_a_later_sweep_may_revisit(library, tmp_path):
    ids = library["ids"]
    roots = _roots(library)
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    # Not touched by the automatic pair (orig/copy), which this batch also plans.
    pair = _pair(report, ids, "left_half", "right_half")
    assert pair["category"] == "needs_ai"
    batch_id = stage3_cleanup.assess(
        library["state_db"], library["cache"],
        _batch(tmp_path, report, [_verdict(pair, "both_preserve_variant")]), **roots)["batch_id"]
    plan = stage3_cleanup.build_plan(library["state_db"], batch_id, **roots)
    assert [e["relation"] for e in plan["relation"]] == ["same_work_distinct_variant"]
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    summary = stage3_cleanup.apply(library["state_db"], plan_path, index_path=tmp_path / "index.json",
                                   confirm_count=plan["action_count"],
                                   confirm_plan_sha256=plan["plan_sha256"], **roots)
    assert summary["status"] == "succeeded" and summary["done"]["relations"] == 1
    conn = decision_store.connect_state_db(library["state_db"])
    try:
        decision = conn.execute("SELECT * FROM decisions WHERE active = 1").fetchone()
        evidence = json.loads(decision["evidence_json"])
        assert evidence["actor"] == "user_approval" and evidence["batch_id"] == batch_id
        assert not quarantine_pipeline.is_human_decision(decision, quarantine_pipeline.pipeline_cutoff(conn))
    finally:
        conn.close()
    again = _pair(stage3_sweep.sweep_report(library["state_db"], library["cache"]), ids, "left_half", "right_half")
    assert again["category"] == "assessed" and again["verdict"] == "both_preserve_variant"


def test_plan_blocks_a_pair_whose_bytes_changed_after_the_verdict(library, tmp_path):
    ids = library["ids"]
    roots = _roots(library)
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    longer = _pair(report, ids, "orig", "longer")
    batch_id = stage3_cleanup.assess(
        library["state_db"], library["cache"],
        _batch(tmp_path, report, [_verdict(longer, "one_copy_ok", ids["longer"])]), **roots)["batch_id"]
    library["paths"]["orig"].write_text("바뀐 본문\n", encoding="utf-8")
    plan = stage3_cleanup.build_plan(library["state_db"], batch_id, **roots)
    blocked = [b for b in plan["blocked"] if b["basis"] == "ai:one_copy_ok"]
    assert blocked and {"bytes_changed", "identity_changed"} & set(blocked[0]["reasons"])
    assert not plan["quarantine"]


def test_epub_pairs_are_never_automatic(library):
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    for pair in report["pairs"]:
        if pair["category"] == "auto_one_copy":
            assert all(library["paths"][key].suffix == ".txt" for key, fid in library["ids"].items()
                       if fid in (pair["left_file_id"], pair["right_file_id"]))


def test_deferred_folder_quarantine_is_judged_by_the_sweep_and_purged_by_its_plan(library, tmp_path):
    import library_management

    ids = library["ids"]
    roots = _roots(library)
    preview = library_management.quarantine_preview(
        library["state_db"], temp_dir=roots["temp_dir"], source_file_id=ids["other_volume"],
        keep_file_id=ids["orig"])
    library_management.apply_quarantine(
        library["state_db"], index_path=tmp_path / "index.json", source_file_id=ids["other_volume"],
        keep_file_id=ids["orig"], confirm_count=1, confirm_plan_sha256=preview["plan_sha256"], **roots)
    conn = decision_store.connect_state_db(library["state_db"])
    try:
        op_id = conn.execute("SELECT operation_id FROM operations WHERE action = 'user_quarantine'").fetchone()[0]
        # Stand in for a pre-patch folder approval (decision 5): cleared by the
        # folder alone, waiting for the stage-3 AI read.
        with decision_store.transaction(conn):
            quarantine_pipeline.transition_item(conn, op_id, "pending_ai", reason="test", actor="system")
            quarantine_pipeline.transition_item(conn, op_id, "cleared",
                                                reason="backfill:user_approved_discard_folder", actor="migration")
    finally:
        conn.close()
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    deferred = [op for op in report["quarantine_ops"] if op["operation_id"] == op_id]
    assert deferred
    inv = deferred[0]["inventory"]
    entry = {"operation_id": op_id, "verdict": "one_copy_ok", "reason": "read it",
             "keep_file_id": inv["current_keep_file_id"], "discard_raw_sha256": inv["discard_raw_sha256"],
             "keep_raw_sha256": inv["current_keep_raw_sha256"], "read_ranges": [{"chars": 500}]}
    batch_id = stage3_cleanup.assess(library["state_db"], library["cache"],
                                     _batch(tmp_path, report, [entry]), **roots)["batch_id"]
    plan = stage3_cleanup.build_plan(library["state_db"], batch_id, **roots)
    assert [e["operation_id"] for e in plan["operations"]["purge"]] == [op_id]
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    summary = stage3_cleanup.apply(library["state_db"], plan_path, index_path=tmp_path / "index.json",
                                   confirm_count=plan["action_count"],
                                   confirm_plan_sha256=plan["plan_sha256"], **roots)
    assert summary["status"] == "succeeded" and summary["done"]["operations_purged"] == 1
    conn = decision_store.connect_state_db(library["state_db"])
    try:
        assert conn.execute("SELECT state FROM quarantine_items WHERE operation_id = ?",
                            (op_id,)).fetchone()[0] == "purged"
    finally:
        conn.close()


def _ingest(library, roots, name, text):
    """A real managed house intake (house_ingest journal) of one new file."""
    import content_map
    from dedup_mutations import ingest_to_house

    staged = roots["temp_dir"] / name
    staged.write_text(text, encoding="utf-8")
    conn = decision_store.connect_state_db(library["state_db"])
    try:
        backup = decision_store.backup_state_db(conn, library["state_db"].parent / f"before_{name}.sqlite3")
        decision_store.issue_actual_run_token(conn, str(backup), house_dir=roots["house_dir"],
                                              temp_dir=roots["temp_dir"])
    finally:
        conn.close()
    run_id, _ = decision_store.prepare_actual_run(library["state_db"], roots["house_dir"], roots["temp_dir"],
                                                  manifest_paths=[str(staged)])
    conn = decision_store.connect_state_db(library["state_db"])
    try:
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(conn, staged, source="temp")
        destination = roots["house_dir"] / name
        ingest_to_house(conn, source_file_id=row["file_id"], destination=str(destination), run_id=run_id)
        decision_store.finish_actual_run(conn, run_id, success=True)
    finally:
        conn.close()
    cache = content_map.connect_cache(library["cache"])
    content_map.store_map(cache, content_map.build_txt_map(destination, encoding="utf-8"))
    cache.commit()
    cache.close()
    return row["file_id"]


def _apply(library, roots, tmp_path, report, entries, name):
    batch_id = stage3_cleanup.assess(library["state_db"], library["cache"],
                                     _batch(tmp_path, report, entries, f"{name}.json"), **roots)["batch_id"]
    plan = stage3_cleanup.build_plan(library["state_db"], batch_id, **roots)
    plan_path = tmp_path / f"{name}_plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    return batch_id, stage3_cleanup.apply(library["state_db"], plan_path, index_path=tmp_path / "index.json",
                                          confirm_count=plan["action_count"],
                                          confirm_plan_sha256=plan["plan_sha256"], **roots)


def _map_file(library, key):
    import content_map

    cache = content_map.connect_cache(library["cache"])
    content_map.store_map(cache, content_map.build_txt_map(library["paths"][key], encoding="utf-8"))
    cache.commit()
    cache.close()


def test_finished_sweep_sets_watermarks_and_recall_reads_only_new_ingests(library, tmp_path):
    roots = _roots(library)
    with pytest.raises(QuarantineReviewError, match="full sweep"):
        stage3_sweep.sweep_report(library["state_db"], library["cache"], recall=True)
    # Unmapped files and unjudged pairs remain: the batch finishes, the
    # watermark does not move (review finding 6).
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    _batch_id, summary = _apply(library, roots, tmp_path, report, [], "partial")
    assert summary["status"] == "succeeded" and summary["watermarks"] == []
    assert {"unjudged_pairs", "unmapped_files", "blocked_pairs"} <= set(summary["watermark_residue"])
    with pytest.raises(QuarantineReviewError, match="full sweep"):
        stage3_sweep.sweep_report(library["state_db"], library["cache"], recall=True)

    _map_file(library, "unmapped")
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    judged = [_verdict(p, "human_needed") for p in report["pairs"]
              if p["category"] in ("needs_ai", "auto_one_copy")]
    batch_id, summary = _apply(library, roots, tmp_path, report, judged, "complete")
    assert summary["watermarks"] == ["full_sweep", "incremental_recall"], summary["watermark_residue"]
    conn = decision_store.connect_state_db(library["state_db"])
    try:
        marks = {r["scope"]: dict(r) for r in conn.execute("SELECT * FROM recall_watermarks")}
    finally:
        conn.close()
    assert marks["full_sweep"]["detection_policy_version"] == report["policy"]["detection_policy_id"]
    assert marks["full_sweep"]["last_batch_id"] == batch_id
    with closing(decision_store.connect_state_db_readonly(library["state_db"])) as conn:
        stored = conn.execute("SELECT result_json FROM review_batches WHERE batch_id = ?", (batch_id,)).fetchone()[0]
    assert json.loads(stored)["watermarks"] == summary["watermarks"]

    recall = stage3_sweep.sweep_report(library["state_db"], library["cache"], recall=True)
    assert recall["kind"] == "stage2_recall_inventory" and recall["pairs"] == []
    new_id = _ingest(library, roots, "새 이름의 사본.txt",
                     library["paths"]["left_half"].read_text(encoding="utf-8"))
    recall = stage3_sweep.sweep_report(library["state_db"], library["cache"], recall=True)
    assert recall["watermark"]["new_file_count"] == 1
    assert recall["pairs"] and all(new_id in (p["left_file_id"], p["right_file_id"]) for p in recall["pairs"])
    assert recall["quarantine_ops"] == []


# ---- external review 2026-12-01

def test_a_swapped_nested_plan_cannot_ride_on_the_outer_approval(library, tmp_path):
    ids = library["ids"]
    roots = _roots(library)
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    longer = _pair(report, ids, "orig", "longer")
    batch_id = stage3_cleanup.assess(library["state_db"], library["cache"],
                                     _batch(tmp_path, report, [_verdict(longer, "human_needed")]),
                                     **roots)["batch_id"]
    plan = stage3_cleanup.build_plan(library["state_db"], batch_id, **roots)
    forged = json.loads(json.dumps(plan))
    forged["operations"]["purge"] = [{"operation_id": 1, "discard_file_id": "x"}]   # stated SHA kept
    path = tmp_path / "forged.json"
    path.write_text(json.dumps(forged), encoding="utf-8")
    with pytest.raises(QuarantineReviewError, match="SHA"):
        stage3_cleanup.apply(library["state_db"], path, index_path=tmp_path / "i.json",
                             confirm_count=plan["action_count"], confirm_plan_sha256=plan["plan_sha256"], **roots)
    forged = json.loads(json.dumps(plan))
    forged["operations"]["batch_id"] = "quarantine_cleanup-other"
    path.write_text(json.dumps(forged), encoding="utf-8")
    with pytest.raises(QuarantineReviewError, match="another batch"):
        stage3_cleanup.apply(library["state_db"], path, index_path=tmp_path / "i.json",
                             confirm_count=plan["action_count"], confirm_plan_sha256=plan["plan_sha256"], **roots)


def test_a_relation_recorded_after_the_final_check_stops_the_quarantine(library, tmp_path, monkeypatch):
    import library_management

    ids = library["ids"]
    roots = _roots(library)
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    longer = _pair(report, ids, "orig", "longer")
    batch_id = stage3_cleanup.assess(library["state_db"], library["cache"],
                                     _batch(tmp_path, report, [_verdict(longer, "one_copy_ok", ids["longer"])]),
                                     **roots)["batch_id"]
    plan = stage3_cleanup.build_plan(library["state_db"], batch_id, **roots)
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    original = stage3_cleanup.build_plan

    def plan_then_person_decides(*args, **kwargs):
        result = original(*args, **kwargs)
        preview = library_management.relationship_preview(
            library["state_db"], left_file_id=ids["orig"], right_file_id=ids["longer"], verdict="distinct_work")
        library_management.apply_relationship(
            library["state_db"], left_file_id=ids["orig"], right_file_id=ids["longer"], verdict="distinct_work",
            variant_kind="other", note="", confirm_count=2, confirm_plan_sha256=preview["plan_sha256"], **roots)
        return result

    monkeypatch.setattr(stage3_cleanup, "build_plan", plan_then_person_decides)
    summary = stage3_cleanup.apply(library["state_db"], path, index_path=tmp_path / "i.json",
                                   confirm_count=plan["action_count"], confirm_plan_sha256=plan["plan_sha256"], **roots)
    assert summary["status"] == "failed" and "relation" in summary["error"]
    assert library["paths"]["orig"].exists()


def test_identical_short_copies_are_proved_by_their_hashes(library, tmp_path):
    import content_map
    from test_stage3_sweep import _register

    roots = _roots(library)
    body = "".join(f"짧은 외전의 {n}번째 문장이다.\n" for n in range(150))
    # Same title in two folders: found by title, so no reading is needed.
    paths = [library["house"] / "a" / "외전 한 편.txt", library["house"] / "b" / "외전 한 편.txt"]
    for path in paths:
        path.parent.mkdir()
        path.write_text(body, encoding="utf-8")
    conn = decision_store.connect_state_db(library["state_db"])
    try:
        short_ids = [_register(conn, path) for path in paths]
    finally:
        conn.close()
    cache = content_map.connect_cache(library["cache"])
    content_map.store_map(cache, content_map.build_txt_map(paths[0], encoding="utf-8"))
    cache.commit()
    cache.close()
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    pair = [p for p in report["pairs"] if {p["left_file_id"], p["right_file_id"]} == set(short_ids)][0]
    assert pair["category"] == "auto_one_copy"
    batch_id = stage3_cleanup.assess(library["state_db"], library["cache"], _batch(tmp_path, report, []),
                                     **roots)["batch_id"]
    plan = stage3_cleanup.build_plan(library["state_db"], batch_id, **roots)
    assert any(e["discard_file_id"] in short_ids for e in plan["quarantine"])
    assert not any(set(short_ids) <= {b["left_file_id"], b["right_file_id"]} for b in plan["blocked"])


def test_relation_correction_that_the_executor_would_refuse_is_blocked_in_the_plan(library, tmp_path):
    from test_stage3_sweep import _decide

    ids = library["ids"]
    roots = _roots(library)
    conn = decision_store.connect_state_db(library["state_db"])
    try:
        _decide(conn, ids, "left_half", "right_half", "distinct_work")
        last = _decide(conn, ids, "left_half", "orig", "distinct_work")
        with decision_store.transaction(conn):
            conn.execute("UPDATE settings SET value = ? WHERE key = ?",
                         (json.dumps({"decision_id": last, "operation_id": 0}), quarantine_pipeline.CUTOFF_SETTING))
    finally:
        conn.close()
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    halves = _pair(report, ids, "left_half", "right_half")
    batch_id = stage3_cleanup.assess(library["state_db"], library["cache"],
                                     _batch(tmp_path, report, [_verdict(halves, "both_preserve_variant")]),
                                     **roots)["batch_id"]
    plan = stage3_cleanup.build_plan(library["state_db"], batch_id, **roots)
    assert not plan["relation"]
    assert any("preview:correction_not_isolated" in b["reasons"] for b in plan["blocked"])


def test_failed_index_refresh_is_needs_review_and_holds_the_watermark(library, tmp_path, monkeypatch):
    import library_review

    ids = library["ids"]
    roots = _roots(library)
    _map_file(library, "unmapped")
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    judged = [_verdict(p, "one_copy_ok", ids["longer"]) if {p["left_file_id"], p["right_file_id"]} ==
              {ids["orig"], ids["longer"]} else _verdict(p, "human_needed")
              for p in report["pairs"] if p["category"] in ("needs_ai", "auto_one_copy")]

    def disk_full(**_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(library_review, "_refresh_review_index", disk_full)
    _batch_id, summary = _apply(library, roots, tmp_path, report, judged, "indexfail")
    assert summary["status"] == "needs_review" and "index_refresh_failed" in summary["problems"]
    assert summary["watermarks"] == []


def test_outer_quarantine_never_removes_the_keep_of_a_nested_operation(library, tmp_path):
    import library_management

    ids = library["ids"]
    roots = _roots(library)
    preview = library_management.quarantine_preview(
        library["state_db"], temp_dir=roots["temp_dir"], source_file_id=ids["other_volume"], keep_file_id=ids["orig"])
    library_management.apply_quarantine(
        library["state_db"], index_path=tmp_path / "index.json", source_file_id=ids["other_volume"],
        keep_file_id=ids["orig"], confirm_count=1, confirm_plan_sha256=preview["plan_sha256"], **roots)
    conn = decision_store.connect_state_db(library["state_db"])
    try:
        op_id = conn.execute("SELECT operation_id FROM operations WHERE action = 'user_quarantine'").fetchone()[0]
        with decision_store.transaction(conn):
            quarantine_pipeline.transition_item(conn, op_id, "pending_ai", reason="test", actor="system")
            quarantine_pipeline.transition_item(conn, op_id, "cleared",
                                                reason="backfill:user_approved_discard_folder", actor="migration")
    finally:
        conn.close()
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    inv = [op for op in report["quarantine_ops"] if op["operation_id"] == op_id][0]["inventory"]
    longer = _pair(report, ids, "orig", "longer")
    entries = [_verdict(longer, "one_copy_ok", ids["longer"]),
               {"operation_id": op_id, "verdict": "one_copy_ok", "reason": "read",
                "keep_file_id": inv["current_keep_file_id"], "discard_raw_sha256": inv["discard_raw_sha256"],
                "keep_raw_sha256": inv["current_keep_raw_sha256"]}]
    batch_id = stage3_cleanup.assess(library["state_db"], library["cache"], _batch(tmp_path, report, entries),
                                     **roots)["batch_id"]
    plan = stage3_cleanup.build_plan(library["state_db"], batch_id, **roots)
    assert [e["operation_id"] for e in plan["operations"]["purge"]] == [op_id]
    assert ids["orig"] not in {e["discard_file_id"] for e in plan["quarantine"]}
    assert any("keep_of_planned_operation" in b["reasons"] for b in plan["blocked"])


def test_sweep_can_resume_a_nested_replacement_after_temporary_drift(tmp_path, monkeypatch):
    import os
    from pathlib import Path

    import content_map
    import library_management
    from test_quarantine_cleanup import _setup

    state_db, _, ops, paths, house, temp = _setup(tmp_path)
    with closing(decision_store.connect_state_db(state_db)) as conn, decision_store.transaction(conn):
        quarantine_pipeline.transition_item(
            conn, ops["body"], "cleared",
            reason="backfill:user_approved_discard_folder", actor="migration")
    cache = tmp_path / "maps.sqlite3"
    content_map.connect_cache(cache).close()
    report = stage3_sweep.sweep_report(state_db, cache, house_dir=house)
    [deferred] = report["quarantine_ops"]
    entry = {
        **deferred["inventory"],
        "verdict": "keep_direction_wrong",
        "reason": "read both copies",
        "keep_file_id": deferred["inventory"]["current_keep_file_id"],
        "keep_raw_sha256": deferred["inventory"]["current_keep_raw_sha256"],
        "evidence_sha256": "f" * 64,
    }
    batch = stage3_cleanup.assess(
        state_db, cache, _batch(tmp_path, report, [entry]), house_dir=house, temp_dir=temp)
    batch_id = batch["batch_id"]

    def apply_current_plan():
        plan = stage3_cleanup.build_plan(state_db, batch_id, house_dir=house, temp_dir=temp)
        path = tmp_path / "plan.json"
        path.write_text(json.dumps(plan), encoding="utf-8")
        return plan, stage3_cleanup.apply(
            state_db, path, house_dir=house, temp_dir=temp, index_path=tmp_path / "index.json",
            confirm_count=plan["action_count"], confirm_plan_sha256=plan["plan_sha256"])

    def stop_before_displacing(*_args, **_kwargs):
        raise RuntimeError("interrupted replacement")

    with monkeypatch.context() as patch:
        patch.setattr(library_management, "user_quarantine", stop_before_displacing)
        _, interrupted = apply_current_plan()
        assert interrupted["status"] == "failed"
        assert interrupted["watermarks"] == []
        assert "interrupted replacement" in interrupted["error"]

    keep = Path(paths["keep"])
    original, before = keep.read_bytes(), keep.stat()
    keep.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    os.utime(keep, ns=(before.st_atime_ns, before.st_mtime_ns))
    blocked, summary = apply_current_plan()
    assert not blocked["operations"]["resume_replace"]
    assert summary["status"] == "needs_review"
    assert summary["watermarks"] == []
    with closing(decision_store.connect_state_db_readonly(state_db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM recall_watermarks").fetchone()[0] == 0
    assert f"replacement_resume_pending:{ops['body']}" in summary["problems"]

    keep.write_bytes(original)
    os.utime(keep, ns=(before.st_atime_ns, before.st_mtime_ns))
    _, resumed = apply_current_plan()
    assert resumed["status"] == "succeeded", resumed["error"]
    assert resumed["done"]["operations_resumed"] == 1


def test_sweep_hold_opens_review_relations_for_stage_2_and_moves_nothing(library, tmp_path):
    import quarantine_review
    import review_evidence
    import stage3_hold

    ids = library["ids"]
    roots = _roots(library)
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    report_path = tmp_path / "sweep.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    actionable = {(p["left_file_id"], p["right_file_id"]) for p in report["pairs"]
                  if p["category"] in stage3_hold.HOLD_CATEGORIES}
    assert actionable
    files_before = sorted(p.name for p in library["house"].rglob("*") if p.is_file())

    preview = stage3_hold.hold(library["state_db"], report_path, dry_run=True, **roots)
    assert preview["counts"]["open"] == len(actionable)
    result = stage3_hold.hold(library["state_db"], report_path, **roots)
    assert len(result["review_ids"]) == len(actionable) and result["backup_path"]
    assert sorted(p.name for p in library["house"].rglob("*") if p.is_file()) == files_before

    with closing(decision_store.connect_state_db_readonly(library["state_db"])) as conn:
        rows = conn.execute("SELECT * FROM review_items WHERE classification = 'sweep_candidate'").fetchall()
        assert {(r["candidate_file_id"], r["reference_file_id"]) for r in rows} == actionable
        assert {r["state"] for r in rows} == {"pending"}
        assert not conn.execute("SELECT 1 FROM operations WHERE action LIKE '%quarantine%'").fetchone()
        # Unassessed relations are the stage-2 AI's backlog.
        assert {item["review_id"] for item in review_evidence.gather(conn)["items"]} >= set(result["review_ids"])

    # A second run opens nothing; a file changed since the sweep is skipped.
    again = stage3_hold.hold(library["state_db"], report_path, **roots)
    assert again["review_ids"] == [] and {s["reason"] for s in again["skipped"]} == {"open_relation_exists"}
    stale = dict(report, pairs=[dict(p, left_raw_sha256="0" * 64) for p in report["pairs"]])
    stale_path = tmp_path / "stale.json"
    stale_path.write_text(json.dumps(stale), encoding="utf-8")
    assert all(s["reason"].startswith("changed_since_sweep")
               for s in stage3_hold.hold(library["state_db"], stale_path, dry_run=True, **roots)["skipped"])
    with pytest.raises(quarantine_review.QuarantineReviewError, match="pairs"):
        summary = dict(report)
        summary.pop("pairs")
        (tmp_path / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
        stage3_hold.hold(library["state_db"], tmp_path / "summary.json", dry_run=True, **roots)
