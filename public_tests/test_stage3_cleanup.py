import json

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
    return {"left_file_id": pair["left_file_id"], "right_file_id": pair["right_file_id"],
            "left_raw_sha256": pair["left_raw_sha256"], "right_raw_sha256": pair["right_raw_sha256"],
            "verdict": verdict, "preferred_file_id": preferred, "reason": reason,
            "read_ranges": [{"chars": 1200}]}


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
    assert [e["discard_file_id"] for e in plan["quarantine"]] == [ids["orig"]]
    assert plan["quarantine"][0]["keep_file_id"] == ids["longer"]
    # The automatic pair also touches the original: one disposal per file.
    auto = [b for b in plan["blocked"] if b["basis"] == "auto_one_copy"]
    assert len(auto) == 1 and {"discard_twice", "keep_discarded_in_plan"} & set(auto[0]["reasons"])
    assert [h["verdict"] for h in plan["hold"]] == ["merge_needed"]
    assert plan["action_count"] == 1

    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    with pytest.raises(QuarantineReviewError, match="confirmation"):
        stage3_cleanup.apply(library["state_db"], plan_path, index_path=tmp_path / "index.json",
                             confirm_count=2, confirm_plan_sha256=plan["plan_sha256"], **roots)
    assert library["paths"]["orig"].exists()

    summary = stage3_cleanup.apply(library["state_db"], plan_path, index_path=tmp_path / "index.json",
                                   confirm_count=1, confirm_plan_sha256=plan["plan_sha256"], **roots)
    assert summary["status"] == "succeeded" and summary["done"]["quarantined"] == 1
    assert not library["paths"]["orig"].exists()
    moved = list((roots["temp_dir"] / "trash_bin" / "sweep_one_copy").rglob("*.txt"))
    assert len(moved) == 1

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


def test_finished_sweep_sets_watermarks_and_recall_reads_only_new_ingests(library, tmp_path):
    ids = library["ids"]
    roots = _roots(library)
    with pytest.raises(QuarantineReviewError, match="full sweep"):
        stage3_sweep.sweep_report(library["state_db"], library["cache"], recall=True)
    report = stage3_sweep.sweep_report(library["state_db"], library["cache"])
    halves = _pair(report, ids, "left_half", "right_half")
    batch_id = stage3_cleanup.assess(library["state_db"], library["cache"],
                                     _batch(tmp_path, report, [_verdict(halves, "merge_needed")]),
                                     **roots)["batch_id"]
    plan = stage3_cleanup.build_plan(library["state_db"], batch_id, **roots)
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    summary = stage3_cleanup.apply(library["state_db"], plan_path, index_path=tmp_path / "index.json",
                                   confirm_count=plan["action_count"],
                                   confirm_plan_sha256=plan["plan_sha256"], **roots)
    assert summary["watermarks"] == ["full_sweep", "incremental_recall"]
    conn = decision_store.connect_state_db(library["state_db"])
    try:
        marks = {r["scope"]: dict(r) for r in conn.execute("SELECT * FROM recall_watermarks")}
    finally:
        conn.close()
    assert marks["full_sweep"]["detection_policy_version"] == report["policy"]["detection_policy_id"]
    assert marks["full_sweep"]["last_batch_id"] == batch_id

    recall = stage3_sweep.sweep_report(library["state_db"], library["cache"], recall=True)
    assert recall["kind"] == "stage2_recall_inventory" and recall["pairs"] == []
    new_id = _ingest(library, roots, "새 이름의 사본.txt",
                     library["paths"]["left_half"].read_text(encoding="utf-8"))
    recall = stage3_sweep.sweep_report(library["state_db"], library["cache"], recall=True)
    assert recall["watermark"]["new_file_count"] == 1
    assert recall["pairs"] and all(new_id in (p["left_file_id"], p["right_file_id"]) for p in recall["pairs"])
    assert recall["quarantine_ops"] == []
