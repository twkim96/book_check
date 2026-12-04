import json
import os
from pathlib import Path

import pytest

import decision_store
import quarantine_pipeline
import review_actions
import review_batch
from dedup_mutations import _ensure_intake_fingerprint, _file_state


@pytest.fixture(autouse=True)
def _index_in_tmp(tmp_path, monkeypatch):
    # apply_plan refreshes the project index by default; never the real one.
    monkeypatch.setattr(review_batch, "FILE_INDEX", tmp_path / "index" / "file_index.json")


def _fixture(tmp_path):
    house, temp = tmp_path / "house", tmp_path / "temp"
    (house / "ㄱ").mkdir(parents=True)
    temp.mkdir()
    db = tmp_path / ".state" / "state.sqlite3"
    conn = decision_store.initialize_state_db(db)
    ids = {}
    for key, path, source in (
        ("house", house / "ㄱ" / "가상 작품 1-100 완.txt", "house"),
        ("held", temp / "가상 작품 1-100.txt", "temp"),
        ("other", house / "ㄱ" / "가상 작품 외전.txt", "house"),
    ):
        path.write_text(f"{key} 본문 " * 50, encoding="utf-8")
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(conn, path, source=source)
        _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
        ids[key] = row["file_id"]
    held_review = decision_store.add_review_item(
        conn, candidate_file_id=ids["held"], reference_file_id=ids["house"],
        classification="ordered_body_review",
    )
    house_review = decision_store.add_review_item(
        conn, candidate_file_id=ids["other"], reference_file_id=ids["house"],
        classification="metadata_only",
    )
    conn.close()
    return db, house, temp, ids, held_review, house_review


def _sha(db, *file_ids):
    conn = decision_store.connect_state_db_readonly(db)
    try:
        return {
            file_id: conn.execute(
                "SELECT fp.raw_sha256 FROM files f JOIN fingerprints fp "
                "ON fp.fingerprint_id = f.current_fingerprint_id WHERE f.file_id = ?",
                (file_id,),
            ).fetchone()[0]
            for file_id in file_ids
        }
    finally:
        conn.close()


def _batch(db, ids, held_review, house_review):
    return {
        "kind": "open_review_batch",
        "entries": [
            {
                "review_id": held_review, "action": "discard", "file_id": ids["held"],
                "raw_sha256": _sha(db, ids["held"], ids["house"]),
                "reason": "the house copy holds every chapter of the held copy",
            },
            {
                "review_id": house_review, "action": "decide", "verdict": "distinct_work",
                "raw_sha256": _sha(db, ids["other"], ids["house"]),
                "reason": "a side story, not the main work",
            },
        ],
    }


def _plan(db, temp, batch, house_dir=None):
    conn = decision_store.connect_state_db_readonly(db)
    try:
        return review_batch.build_plan(conn, temp, batch, house_dir=house_dir)
    finally:
        conn.close()


def test_approved_batch_decides_and_permanently_deletes_the_discard(tmp_path):
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    plan = _plan(db, temp, _batch(db, ids, held_review, house_review))
    assert plan["counts"] == {"decide": 1, "discard": 1, "accept": 0, "merge": 0, "extract": 0, "human": 0}
    held_path = temp / "가상 작품 1-100.txt"
    # The plan names the permanent deletion and the copy that survives it.
    assert [(item["file_id"], item["keep_file_id"]) for item in plan["purge"]] == [(ids["held"], ids["house"])]
    assert plan["purge_bytes"] == held_path.stat().st_size

    with pytest.raises(review_batch.ReviewBatchError, match="confirmation"):
        review_batch.apply_plan(db, house, temp, plan, confirm_count=2, confirm_sha="0" * 64)
    assert held_path.exists()

    result = review_batch.apply_plan(
        db, house, temp, plan,
        confirm_count=plan["action_count"], confirm_sha=plan["plan_sha256"],
    )

    # Deleted in the same apply: no inbox, no quarantine copy left.
    assert not held_path.exists()
    assert not review_actions.action_directories(temp)["delete"].exists()
    assert not [p for p in (temp / "trash_bin").rglob("*") if p.is_file()]
    assert result["released_bytes"] == plan["purge_bytes"] and result["moved"] == []
    assert (house / "ㄱ" / "가상 작품 1-100 완.txt").is_file()
    conn = decision_store.connect_state_db_readonly(db)
    try:
        operation = conn.execute(
            "SELECT o.purged_at, i.state FROM operations o JOIN quarantine_items i "
            "ON i.operation_id = o.operation_id WHERE o.file_id = ? AND o.action = 'user_quarantine'",
            (ids["held"],)).fetchone()
        assert operation["purged_at"] and operation["state"] == "purged"
        assert conn.execute("SELECT state FROM review_items WHERE review_id = ?",
                            (held_review,)).fetchone()[0] not in ("pending", "deferred")
        assert decision_store.doctor_issues(conn) == []
        state = conn.execute(
            "SELECT state FROM review_items WHERE review_id = ?", (house_review,)
        ).fetchone()[0]
        assert state == "decided"
        decision = conn.execute(
            "SELECT * FROM decisions WHERE decision_id = ?", (result["decision_ids"][0],)
        ).fetchone()
        assert decision["verdict"] == "distinct_work"
        # An approved AI verdict, not a human one: a later sweep may revisit it.
        assert json.loads(decision["evidence_json"])["actor"] == "user_approval"
        cutoff = quarantine_pipeline.pipeline_cutoff(conn)
        assert not quarantine_pipeline.is_human_decision(decision, cutoff)
    finally:
        conn.close()


def test_batch_refuses_a_file_that_changed_after_the_ai_read_it(tmp_path):
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    batch = _batch(db, ids, held_review, house_review)
    plan = _plan(db, temp, batch)

    # Bytes changed on disk after the plan: apply re-plans and refuses.
    held_path = temp / "가상 작품 1-100.txt"
    held_path.write_text("다른 본문", encoding="utf-8")
    with pytest.raises(review_batch.ReviewBatchError, match="changed on disk"):
        review_batch.apply_plan(
            db, house, temp, plan,
            confirm_count=plan["action_count"], confirm_sha=plan["plan_sha256"],
        )
    assert held_path.exists()
    assert not review_actions.action_directories(temp)["delete"].exists()

    # A SHA the AI did not read is refused at plan time.
    decide = batch["entries"][1]
    decide["raw_sha256"][ids["other"]] = "0" * 64
    with pytest.raises(review_batch.ReviewBatchError, match="changed since the AI read it"):
        _plan(db, temp, {"kind": "open_review_batch", "entries": [decide]})


def test_a_decision_is_refused_for_bytes_changed_in_place_with_the_same_size_and_time(tmp_path):
    # Pro C6: the fingerprint and Doctor see size/mtime/inode only.
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    decide = _batch(db, ids, held_review, house_review)["entries"][1]
    path = house / "ㄱ" / "가상 작품 외전.txt"
    before = os.stat(path)
    with open(path, "r+b") as handle:
        body = handle.read()
        handle.seek(0)
        handle.write(body.replace("other".encode(), "OTHER".encode(), 1))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.stat(path)
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (before.st_ino, before.st_size, before.st_mtime_ns)
    with pytest.raises(review_batch.ReviewBatchError, match="changed on disk"):
        _plan(db, temp, {"kind": "open_review_batch", "entries": [decide]})


def test_batch_never_discards_a_representative_or_accepts_a_house_file(tmp_path):
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    conn = decision_store.connect_state_db(db)
    try:
        with decision_store.transaction(conn):
            conn.execute("UPDATE files SET protected = 1 WHERE file_id = ?", (ids["house"],))
    finally:
        conn.close()
    sha = _sha(db, ids["held"], ids["house"])
    for entry, message in (
        ({"action": "discard", "file_id": ids["house"]}, "protected"),
        ({"action": "accept", "file_id": ids["house"]}, "temp or queue"),
    ):
        batch = {"kind": "open_review_batch", "entries": [
            {"review_id": held_review, "raw_sha256": sha, "reason": "test", **entry}]}
        with pytest.raises(review_batch.ReviewBatchError, match=message):
            _plan(db, temp, batch)


def test_cli_plan_is_read_only(tmp_path, capsys):
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    batch_path = tmp_path / "batch.json"
    batch_path.write_text(json.dumps(_batch(db, ids, held_review, house_review)), encoding="utf-8")
    before = db.read_bytes()
    assert review_batch.main([
        "--db", str(db), "--house", str(house), "--temp", str(temp),
        "plan", "--batch", str(batch_path),
    ]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["action_count"] == 2
    assert db.read_bytes() == before
    assert (temp / "가상 작품 1-100.txt").exists()


def test_cli_plan_output_is_a_new_private_file_and_stdout_only_the_summary(tmp_path, capsys):
    # Pro C11: a read-only plan overwrote an existing file or a symlink's target.
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    batch_path = tmp_path / "batch.json"
    batch_path.write_text(json.dumps(_batch(db, ids, held_review, house_review)), encoding="utf-8")
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    os.chmod(private, 0o700)
    args = ["--db", str(db), "--house", str(house), "--temp", str(temp), "plan", "--batch", str(batch_path)]
    assert review_batch.main(args + ["--output", str(private / "plan.json")]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert "entries" not in summary and summary["action_count"] == 2 and summary["purge_count"] == 1
    assert (os.stat(private / "plan.json").st_mode & 0o777) == 0o600
    assert json.loads((private / "plan.json").read_text(encoding="utf-8"))["entries"]

    victim = tmp_path / "victim.txt"
    victim.write_text("keep me", encoding="utf-8")
    (private / "link.json").symlink_to(victim)
    public = tmp_path / "public"
    public.mkdir(mode=0o755)
    os.chmod(public, 0o755)
    for output in (private / "plan.json", private / "link.json", public / "plan.json"):
        assert review_batch.main(args + ["--output", str(output)]) == 2
    assert victim.read_text(encoding="utf-8") == "keep me" and not (public / "plan.json").exists()


def _apply(db, house, temp, batch):
    plan = _plan(db, temp, batch)
    # Strings, as the CLI passes them (a Path-only purge once failed here).
    review_batch.apply_plan(str(db), str(house), str(temp), plan, confirm_count=plan["action_count"],
                            confirm_sha=plan["plan_sha256"])
    return plan


def _claim(db, temp):
    conn = decision_store.connect_state_db(db)
    try:
        return review_actions.claim_external_action_moves(conn, temp)
    finally:
        conn.close()


def test_a_discarded_copy_whose_bytes_equal_the_house_copy_is_deleted_not_the_house_copy(tmp_path):
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    kept = house / "ㄱ" / "가상 작품 1-100 완.txt"
    twin = temp / "가상 작품 사본.txt"
    twin.write_bytes(kept.read_bytes())
    conn = decision_store.connect_state_db(db)
    with decision_store.transaction(conn):
        row = decision_store.reconcile_file_metadata(conn, twin, source="temp")
    _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
    review = decision_store.add_review_item(
        conn, candidate_file_id=row["file_id"], reference_file_id=ids["house"],
        classification="text_equivalent",
    )
    conn.close()
    _apply(db, house, temp, {"kind": "open_review_batch", "entries": [{
        "review_id": review, "action": "discard", "file_id": row["file_id"],
        "raw_sha256": _sha(db, row["file_id"], ids["house"]), "reason": "same bytes"}]})
    assert not twin.exists() and kept.is_file()
    conn = decision_store.connect_state_db_readonly(db)
    try:
        assert conn.execute("SELECT active, source FROM files WHERE file_id = ?",
                            (ids["house"],)).fetchone()[:] == (1, "house")
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()


def _accept_held(db, ids, held_review):
    return {"review_id": held_review, "action": "accept", "file_id": ids["held"],
            "raw_sha256": _sha(db, ids["held"], ids["house"]), "reason": "a different edition to keep"}


def test_claim_binds_an_accepted_file_to_the_approval(tmp_path):
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    held = temp / "가상 작품 1-100.txt"
    inode = os.stat(held).st_ino
    _apply(db, house, temp, {"kind": "open_review_batch", "entries": [_accept_held(db, ids, held_review)]})
    inbox = review_actions.action_directories(temp)["house"] / held.name
    # The move is a rename, so the next Folderling run claims the tracked file.
    assert os.stat(inbox).st_ino == inode
    claims = _claim(db, temp)
    assert [(c["disposition"], c["file_id"]) for c in claims] == [("house", ids["held"])]
    conn = decision_store.connect_state_db_readonly(db)
    try:
        assert conn.execute("SELECT value FROM settings WHERE key = ?",
                            (review_actions.PENDING_BATCH_MOVES_KEY,)).fetchone() is None
    finally:
        conn.close()


def test_claim_stops_when_an_inbox_file_changed_after_the_approval(tmp_path):
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    _apply(db, house, temp, {"kind": "open_review_batch", "entries": [_accept_held(db, ids, held_review)]})
    inbox = review_actions.action_directories(temp)["house"] / "가상 작품 1-100.txt"
    inbox.write_text("승인 뒤 바뀐 본문", encoding="utf-8")
    before = db.read_bytes()

    with pytest.raises(RuntimeError, match="changed after the approved batch"):
        _claim(db, temp)
    # Nothing was registered as a new discard input.
    assert db.read_bytes() == before


def test_batch_refuses_a_moved_file_it_decides_on_or_a_relation_losing_both_files(tmp_path):
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    decide = _batch(db, ids, held_review, house_review)["entries"][1]
    for extra, message in (
        ({"review_id": house_review, "action": "discard", "file_id": ids["other"],
          "raw_sha256": decide["raw_sha256"], "reason": "x"}, "both decided on and moved"),
        ({"review_id": house_review, "action": "discard", "file_id": ids["house"],
          "raw_sha256": decide["raw_sha256"], "reason": "x"}, "both files are discarded"),
        ({"review_id": held_review, "action": "discard", "file_id": ids["house"],
          "raw_sha256": _sha(db, ids["held"], ids["house"]), "reason": "x"}, "not in the house yet"),
    ):
        entries = [extra]
        if "both files" in message:
            entries = [dict(extra, file_id=ids["other"]), extra]
        if "decided" in message:
            entries = [decide, extra]
        with pytest.raises(review_batch.ReviewBatchError, match=message):
            _plan(db, temp, {"kind": "open_review_batch", "entries": entries})


def _held_in_warning(tmp_path):
    """A temp file Folderling held in warning against a house file."""
    import dedup_mutations
    from mutation_io import mutation_lock_for_roots

    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    original = temp / "가상 작품 1-100.txt"
    with mutation_lock_for_roots(house, temp, "test-hold"):
        conn = decision_store.connect_state_db(db)
        try:
            backup = decision_store.backup_state_db(conn, tmp_path / "before-hold.sqlite3")
            decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
            run_id = decision_store.prepare_actual_run(db, house, temp)[0]
            dedup_mutations.queue_candidate(
                conn, candidate_file_id=ids["held"], reference_file_id=ids["house"],
                classification="ordered_body_review", queue_dir=temp / "trash_bin" / "warning",
                run_id=run_id, review_id=held_review, allow_unassigned_reference=True,
            )
            decision_store.finish_actual_run(conn, run_id, success=True)
        finally:
            conn.close()
    assert not original.exists()
    return db, house, temp, ids, held_review, original


def test_a_decided_held_file_returns_to_its_origin_in_the_same_approval(tmp_path):
    db, house, temp, ids, held_review, original = _held_in_warning(tmp_path)
    plan = _apply(db, house, temp, {"kind": "open_review_batch", "entries": [{
        "review_id": held_review, "action": "decide", "verdict": "same_work_distinct_variant",
        "raw_sha256": _sha(db, ids["held"], ids["house"]), "reason": "keep both editions"}]})
    assert [target["file_id"] for target in plan["restores"]] == [ids["held"]]

    # Back in temp, where the auditor reads it and the next run takes it in;
    # left in warning as a managed representative it would stop the auditor.
    assert original.is_file()
    conn = decision_store.connect_state_db_readonly(db)
    try:
        row = conn.execute("SELECT source, canonical_path FROM files WHERE file_id = ?",
                           (ids["held"],)).fetchone()
        assert row["source"] == "temp" and row["canonical_path"] == str(original)
        assert conn.execute("SELECT state FROM actual_runs ORDER BY rowid DESC LIMIT 1").fetchone()[0] == "finished"
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()


def test_a_batch_stopped_after_its_decisions_resumes_with_the_same_approval(tmp_path, monkeypatch):
    # Pro C8: the decision committed, the restore never ran, and the same
    # plan was then refused as already decided.
    db, house, temp, ids, held_review, original = _held_in_warning(tmp_path)
    plan = _plan(db, temp, {"kind": "open_review_batch", "entries": [{
        "review_id": held_review, "action": "decide", "verdict": "same_work_distinct_variant",
        "raw_sha256": _sha(db, ids["held"], ids["house"]), "reason": "keep both editions"}]})
    real = review_batch._managed_run

    def stop(*args, **kwargs):
        raise RuntimeError("injected stop")

    monkeypatch.setattr(review_batch, "_managed_run", stop)
    confirm = {"confirm_count": plan["action_count"], "confirm_sha": plan["plan_sha256"]}
    with pytest.raises(RuntimeError, match="injected"):
        review_batch.apply_plan(str(db), str(house), str(temp), plan, **confirm)
    conn = decision_store.connect_state_db_readonly(db)
    try:
        progress = review_batch.batch_progress(conn, plan["plan_sha256"])
        assert progress["done"] == ["decided"] and len(progress["decision_ids"]) == 1
    finally:
        conn.close()
    assert not original.exists()

    monkeypatch.setattr(review_batch, "_managed_run", real)
    result = review_batch.apply_plan(str(db), str(house), str(temp), plan, **confirm)
    assert result["status"] == "succeeded" and result["decision_ids"] == progress["decision_ids"]
    assert [target["file_id"] for target in result["restored"]] == [ids["held"]]
    assert original.is_file()
    conn = decision_store.connect_state_db_readonly(db)
    try:
        assert review_batch.batch_progress(conn, plan["plan_sha256"]) is None
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()
    # Finished: the same plan is an old one now.
    with pytest.raises(review_batch.ReviewBatchError, match="already decided"):
        review_batch.apply_plan(str(db), str(house), str(temp), plan, **confirm)


def test_a_merge_that_needs_review_stops_the_rest_of_the_batch_and_the_cli_fails(tmp_path, monkeypatch):
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    merge = {"review_id": house_review, "action": "merge", "raw_sha256": {}}
    accept = {"review_id": held_review, "action": "accept", "path": str(tmp_path / "missing.txt"),
              "destination": str(tmp_path / "never.txt"), "identity": [0, 0, 0, 0],
              "file_id": ids["held"], "raw_sha256": {ids["held"]: "0" * 64}}
    plan = {"kind": review_batch.PLAN_KIND, "entries": [merge, accept], "restores": [],
            "action_count": 2, "plan_sha256": "f" * 64}

    def decisions(conn, *args):
        progress = {"plan_sha256": plan["plan_sha256"], "plan": plan, "backup": "b", "decision_ids": [],
                    "done": ["decided"], "restored": [], "quarantined": {}, "purged": [], "merged": [],
                    "merged_reviews": [], "extracted": [], "extracted_reviews": [], "moved": [],
                    "moved_reviews": []}
        review_batch._save_progress(conn, plan["plan_sha256"], progress)
        return {**progress, "fresh": True}

    monkeypatch.setattr(review_batch, "_record_decisions", decisions)
    monkeypatch.setattr(review_batch, "_adopt_merge", lambda *args: {
        "review_id": house_review, "status": "needs_review", "problems": ["doctor"]})
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    code = review_batch.main(["--db", str(db), "--house", str(house), "--temp", str(temp), "apply",
                              "--plan", str(plan_path), "--confirm-count", "2",
                              "--confirm-plan-sha256", plan["plan_sha256"]])
    assert code == 1
    conn = decision_store.connect_state_db_readonly(db)
    try:
        progress = review_batch.batch_progress(conn, plan["plan_sha256"])
    finally:
        conn.close()
    # The accept never ran (its source does not exist); the merge is recorded as done.
    assert progress["merged_reviews"] == [house_review] and progress["moved_reviews"] == []


def test_a_held_file_with_the_same_content_is_discarded_not_decided(tmp_path):
    db, house, temp, ids, held_review, original = _held_in_warning(tmp_path)
    with pytest.raises(review_batch.ReviewBatchError, match="discarded, not decided"):
        _plan(db, temp, {"kind": "open_review_batch", "entries": [{
            "review_id": held_review, "action": "decide", "verdict": "same_content",
            "raw_sha256": _sha(db, ids["held"], ids["house"]), "reason": "same"}]})


def test_evidence_gather_and_coverage_feed_a_plan(tmp_path):
    import review_evidence

    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    assert review_evidence.main(["--db", str(db), "gather", "--output", str(private / "items.json")]) == 0
    items = json.loads((private / "items.json").read_text(encoding="utf-8"))
    assert {item["review_id"] for item in items["items"]} == {held_review, house_review}
    assert review_evidence.main(["--db", str(db), "coverage", "--items", str(private / "items.json"),
                                 "--output", str(private / "coverage.json")]) == 0
    pairs = json.loads((private / "coverage.json").read_text(encoding="utf-8"))["pairs"]
    assert all(pair["sha_matches_gather"] for pair in pairs)

    # The AI writes no SHAs; the plan takes the gathered ones.
    batch = {"kind": "open_review_batch", "entries": [
        {"review_id": house_review, "action": "decide", "verdict": "distinct_work", "reason": "x"}]}
    plan = _plan(db, temp, review_batch.fill_read_shas(batch, items))
    assert plan["entries"][0]["raw_sha256"] == _sha(db, ids["other"], ids["house"])
    # Output is private: an open directory is refused.
    public = tmp_path / "public"
    public.mkdir(mode=0o755)
    assert review_evidence.main(["--db", str(db), "gather", "--output", str(public / "items.json")]) == 2


def _scene(seed, lines):
    return "".join(f"{seed} 장면 {n}번째 문장이 이어진다. 고유 값 {n * 7919 % 10007}.\n" for n in range(lines))


@pytest.mark.parametrize("base_side", ["house", "held"])
def test_a_merge_step_adopts_the_merge_of_a_held_copy_in_the_same_approval(tmp_path, base_side):
    import merge_candidates
    import dedup_mutations
    from mutation_io import mutation_lock_for_roots

    house, temp = tmp_path / "house", tmp_path / "temp"
    (house / "ㄱ").mkdir(parents=True)
    temp.mkdir()
    db = tmp_path / ".state" / "state.sqlite3"
    p1, p2, p3, p4 = (_scene(name, 300) for name in ("시작", "중반", "누락", "결말"))
    texts = {"house": p1 + p2 + p4, "held": p1 + p3 + p4}      # each lacks a passage
    paths = {"house": house / "ㄱ" / "가상 작품 1-100.txt", "held": temp / "가상 작품 1-100 다른본.txt"}
    conn = decision_store.initialize_state_db(db)
    ids = {}
    for key, source in (("house", "house"), ("held", "temp")):
        paths[key].write_text(texts[key], encoding="utf-8")
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(conn, paths[key], source=source)
        _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
        ids[key] = row["file_id"]
    review = decision_store.add_review_item(conn, candidate_file_id=ids["held"], reference_file_id=ids["house"],
                                            classification="ordered_body_review")
    conn.close()
    with mutation_lock_for_roots(house, temp, "test-hold"):
        conn = decision_store.connect_state_db(db)
        try:
            backup = decision_store.backup_state_db(conn, tmp_path / "before-hold.sqlite3")
            decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
            run_id = decision_store.prepare_actual_run(db, house, temp)[0]
            dedup_mutations.queue_candidate(
                conn, candidate_file_id=ids["held"], reference_file_id=ids["house"],
                classification="ordered_body_review", queue_dir=temp / "trash_bin" / "warning",
                run_id=run_id, review_id=review, allow_unassigned_reference=True)
            decision_store.finish_actual_run(conn, run_id, success=True)
        finally:
            conn.close()

    shas = _sha(db, ids["house"], ids["held"])
    donor_side = "held" if base_side == "house" else "house"
    base_text, donor_text = texts[base_side], texts[donor_side]
    missing = p3 if base_side == "house" else p2
    at = len(p1 + p2) if base_side == "house" else len(p1)
    start = donor_text.index(missing)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    (private / "m.json").write_text(json.dumps({
        "kind": "merge_manifest",
        "base": {"file_id": ids[base_side], "raw_sha256": shas[ids[base_side]]},
        "insertions": [{"insert_at": at, "anchor_before": base_text[at - 30:at],
                        "donor": {"file_id": ids[donor_side], "raw_sha256": shas[ids[donor_side]]},
                        "spans": [[start, start + len(missing)]], "reason": "빠진 장면"}],
    }, ensure_ascii=False), encoding="utf-8")
    report = merge_candidates.build(db, private / "m.json", private, house_dir=house)
    (private / "review.json").write_text(json.dumps({
        "kind": "merge_join_review", "candidate_sha256": report["candidate_sha256"], "accepted": True,
        "reason": "삽입 경계가 자연스럽게 이어진다"}, ensure_ascii=False), encoding="utf-8")
    batch = {"kind": "open_review_batch", "entries": [{
        "review_id": review, "action": "merge", "build": report["report_path"],
        "join_review": str(private / "review.json"), "raw_sha256": shas, "reason": "서로 빠진 장면"}]}

    conn = decision_store.connect_state_db_readonly(db)
    try:
        plan = review_batch.build_plan(conn, temp, batch, house_dir=house)
    finally:
        conn.close()
    assert plan["counts"]["merge"] == 1
    assert plan["entries"][0]["merge_quarantine"] == sorted(ids.values())
    # String paths, as the CLI passes them (the index path once failed the refresh).
    result = review_batch.apply_plan(str(db), str(house), str(temp), plan, confirm_count=plan["action_count"],
                                     confirm_sha=plan["plan_sha256"], index_path=str(tmp_path / "index.json"))

    [merged] = result["merged"]
    assert merged["status"] == "succeeded", merged["problems"]
    merged_path = house / "ㄱ" / "가상 작품 1-100 [복구합본].txt" if base_side == "house" else \
        house / "ㄱ" / "가상 작품 1-100 다른본 [복구합본].txt"
    assert merged["destination"] == str(merged_path.resolve())
    assert merged_path.read_text(encoding="utf-8") == p1 + p2 + p3 + p4
    assert not paths["house"].exists()
    conn = decision_store.connect_state_db_readonly(db)
    try:
        assert {row["file_id"] for row in conn.execute(
            "SELECT file_id FROM files WHERE source = 'quarantine'")} == set(ids.values())
        assert conn.execute("SELECT state FROM review_items WHERE review_id = ?",
                            (review,)).fetchone()[0] not in ("pending", "deferred")
        opinion = conn.execute("SELECT verdict, tool_version FROM ai_assessments").fetchone()
        assert tuple(opinion) == ("merge_needed", review_batch.TOOL_VERSION)
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()


def test_a_merge_step_cuts_a_foreign_passage_its_holder_keeps_and_leaves_the_holder(tmp_path):
    import merge_candidates

    house, temp = tmp_path / "house", tmp_path / "temp"
    (house / "ㄱ").mkdir(parents=True)
    temp.mkdir()
    db = tmp_path / ".state" / "state.sqlite3"
    a, e = _scene("본편", 300), _scene("본편 뒤", 300)
    foreign = "".join(f"{n * 31 % 97}: 다른 작품 {'가나다라마' * (n % 5 + 1)} 강 건너 {n}채.\n" for n in range(300))
    texts = {"base": a + foreign + e, "holder": _scene("앞", 50) + foreign + _scene("뒤", 50)}
    paths = {"base": house / "ㄱ" / "가상 작품 1-100.txt", "holder": house / "ㄱ" / "다른 작품 1-50.txt"}
    conn = decision_store.initialize_state_db(db)
    ids = {}
    for key in texts:
        paths[key].write_text(texts[key], encoding="utf-8")
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(conn, paths[key], source="house")
        _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
        ids[key] = row["file_id"]
    review = decision_store.add_review_item(conn, candidate_file_id=ids["base"], reference_file_id=ids["holder"],
                                            classification="ordered_body_review")
    conn.close()
    shas = _sha(db, ids["base"], ids["holder"])
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    (private / "m.json").write_text(json.dumps({
        "kind": "merge_manifest", "base": {"file_id": ids["base"], "raw_sha256": shas[ids["base"]]},
        "insertions": [], "removals": [{"start": len(a), "end": len(a + foreign), "reason": "다른 작품",
                                        "held_by": {"file_id": ids["holder"], "raw_sha256": shas[ids["holder"]]}}],
    }, ensure_ascii=False), encoding="utf-8")
    report = merge_candidates.build(db, private / "m.json", private, house_dir=house)
    (private / "review.json").write_text(json.dumps({
        "kind": "merge_join_review", "candidate_sha256": report["candidate_sha256"], "accepted": True,
        "reason": "잘라낸 경계가 이어진다"}, ensure_ascii=False), encoding="utf-8")
    entry = {"review_id": review, "action": "merge", "build": report["report_path"],
             "join_review": str(private / "review.json"), "raw_sha256": shas, "reason": "다른 작품이 섞인 사본"}
    plan = _plan(db, temp, {"kind": "open_review_batch", "entries": [entry]}, house_dir=house)
    assert plan["entries"][0]["merge_quarantine"] == [ids["base"]]
    assert plan["entries"][0]["merge_holders"] == [ids["holder"]]
    result = review_batch.apply_plan(str(db), str(house), str(temp), plan, confirm_count=plan["action_count"],
                                     confirm_sha=plan["plan_sha256"], index_path=str(tmp_path / "index.json"))
    [merged] = result["merged"]
    assert merged["status"] == "succeeded", merged["problems"]
    assert Path(merged["destination"]).read_text(encoding="utf-8") == a + e
    assert paths["holder"].read_text(encoding="utf-8") == texts["holder"]
    conn = decision_store.connect_state_db_readonly(db)
    try:
        sources = dict(conn.execute("SELECT file_id, source FROM files WHERE file_id IN (?, ?)",
                                    (ids["base"], ids["holder"])).fetchall())
        assert sources == {ids["base"]: "quarantine", ids["holder"]: "house"}
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()


def _house_pair(tmp_path, texts, encoding="utf-8"):
    house, temp = tmp_path / "house", tmp_path / "temp"
    (house / "ㄱ").mkdir(parents=True)
    temp.mkdir()
    db = tmp_path / ".state" / "state.sqlite3"
    conn = decision_store.initialize_state_db(db)
    ids, paths = {}, {}
    for key, (name, text) in texts.items():
        paths[key] = house / "ㄱ" / name
        paths[key].write_bytes(text.encode(encoding))
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(conn, paths[key], source="house")
        _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
        ids[key] = row["file_id"]
    keys = list(texts)
    review = decision_store.add_review_item(conn, candidate_file_id=ids[keys[0]], reference_file_id=ids[keys[1]],
                                            classification="ordered_body_review")
    conn.close()
    return db, house, temp, ids, paths, review


def test_an_extract_copies_another_works_lines_into_the_house_inbox_and_leaves_the_source(tmp_path):
    import review_actions

    a, e = _scene("본편", 300), _scene("본편 뒤", 300)
    foreign = "".join(f"{n}: 다른 작품의 게시글 {n * 13 % 101}번째 줄.\r\n" for n in range(200))
    texts = {"mixed": ("가상 작품 1-9.txt", a + foreign + e), "clean": ("가상 작품 1-9 다른본.txt", a + e)}
    db, house, temp, ids, paths, review = _house_pair(tmp_path, texts, encoding="cp949")
    shas = _sha(db, ids["mixed"], ids["clean"])
    entry = {"review_id": review, "action": "extract", "file_id": ids["mixed"], "start": len(a),
             "end": len(a + foreign), "name": "다른 작품 게시글 [분리].txt", "raw_sha256": shas,
             "reason": "서재에 없는 다른 작품의 게시글"}
    plan = _plan(db, temp, {"kind": "open_review_batch", "entries": [entry]}, house_dir=house)
    [step] = plan["entries"]
    assert step["extract_encoding"] == "cp949" and step["extract_chars"] == len(foreign)
    assert step["extract_head"][0] == "0: 다른 작품의 게시글 0번째 줄."
    result = review_batch.apply_plan(str(db), str(house), str(temp), plan, confirm_count=plan["action_count"],
                                     confirm_sha=plan["plan_sha256"], index_path=str(tmp_path / "index.json"))
    destination = review_actions.action_directories(temp)["house"] / "다른 작품 게시글 [분리].txt"
    assert result["extracted"] == [{"review_id": review, "destination": str(destination),
                                    "sha256": step["extract_sha256"]}]
    assert destination.read_bytes() == foreign.encode("utf-8")
    assert paths["mixed"].read_bytes() == texts["mixed"][1].encode("cp949")
    conn = decision_store.connect_state_db(db)
    try:
        assert conn.execute("SELECT state FROM review_items WHERE review_id = ?", (review,)).fetchone()[0] == "pending"
        # The next Folderling run takes the extract in as a new file.
        [claim] = review_actions.claim_external_action_moves(conn, temp)
        assert claim["disposition"] == "house" and claim["file_id"] not in ids.values()
    finally:
        conn.close()


def _extract_fixture(tmp_path, clean=None):
    a, e = _scene("본편", 300), _scene("본편 뒤", 300)
    foreign = "".join(f"{n}: 다른 작품의 게시글 {n * 13 % 101}번째 줄.\n" for n in range(200))
    texts = {"mixed": ("가상 작품 1-9.txt", a + foreign + e),
             "clean": ("가상 작품 1-9 다른본.txt", a + e if clean is None else clean(foreign))}
    db, house, temp, ids, paths, review = _house_pair(tmp_path, texts)
    entry = {"review_id": review, "action": "extract", "file_id": ids["mixed"], "start": len(a),
             "end": len(a + foreign), "name": "분리.txt", "raw_sha256": _sha(db, ids["mixed"], ids["clean"]),
             "reason": "서재에 없는 다른 작품의 게시글"}
    return db, house, temp, {"kind": "open_review_batch", "entries": [entry]}


def _apply_extract(db, house, temp, plan, tmp_path):
    return review_batch.apply_plan(str(db), str(house), str(temp), plan, confirm_count=plan["action_count"],
                                   confirm_sha=plan["plan_sha256"], index_path=str(tmp_path / "index.json"))


def test_the_next_claim_takes_an_extract_in_only_with_the_approved_bytes(tmp_path):
    # Pro C7: an extract changed after the batch was taken in as a new input.
    import review_actions

    db, house, temp, batch = _extract_fixture(tmp_path)
    plan = _plan(db, temp, batch, house_dir=house)
    _apply_extract(db, house, temp, plan, tmp_path)
    destination = review_actions.action_directories(temp)["house"] / "분리.txt"
    destination.write_bytes(destination.read_bytes() + "덧붙임\n".encode("utf-8"))
    conn = decision_store.connect_state_db(db)
    try:
        with pytest.raises(RuntimeError, match="changed after the approved batch"):
            review_actions.claim_external_action_moves(conn, temp)
    finally:
        conn.close()


def test_an_interrupted_extract_write_leaves_nothing_in_the_inbox(tmp_path, monkeypatch):
    import merge_candidates
    import review_actions

    db, house, temp, batch = _extract_fixture(tmp_path)
    plan = _plan(db, temp, batch, house_dir=house)
    real = merge_candidates._write_new

    def half(path, data):
        real(path, data[:len(data) // 2])
        raise OSError("disk full")

    monkeypatch.setattr(merge_candidates, "_write_new", half)
    with pytest.raises(OSError, match="disk full"):
        _apply_extract(db, house, temp, plan, tmp_path)
    assert list(review_actions.action_directories(temp)["house"].iterdir()) == []
    monkeypatch.setattr(merge_candidates, "_write_new", real)
    conn = decision_store.connect_state_db(db)
    try:
        assert review_actions.claim_external_action_moves(conn, temp) == []
    finally:
        conn.close()


def test_an_extract_the_library_already_holds_is_refused_at_plan_time(tmp_path):
    db, house, temp, batch = _extract_fixture(tmp_path, clean=lambda foreign: foreign)
    with pytest.raises(review_batch.ReviewBatchError, match="already holds exactly this extract"):
        _plan(db, temp, batch, house_dir=house)


@pytest.mark.parametrize("change, message", [
    ({"start": 5}, "whole lines"),
    ({"name": "../x.txt"}, "plain .txt"),
    ({"end": "short"}, "at least"),
])
def test_an_extract_is_whole_lines_of_enough_text_under_a_plain_name(tmp_path, change, message):
    a, e = _scene("본편", 300), _scene("본편 뒤", 300)
    foreign = "".join(f"{n}: 다른 작품의 게시글 {n * 13 % 101}번째 줄.\n" for n in range(200))
    texts = {"mixed": ("가상 작품 1-9.txt", a + foreign + e), "clean": ("가상 작품 1-9 다른본.txt", a + e)}
    db, house, temp, ids, paths, review = _house_pair(tmp_path, texts)
    entry = {"review_id": review, "action": "extract", "file_id": ids["mixed"], "start": len(a),
             "end": len(a + foreign), "name": "분리.txt", "raw_sha256": _sha(db, ids["mixed"], ids["clean"]),
             "reason": "x"}
    if change.get("end") == "short":
        change = {"end": len(a) + len(foreign.splitlines(keepends=True)[0])}
    entry.update(change)
    with pytest.raises(review_batch.ReviewBatchError, match=message):
        _plan(db, temp, {"kind": "open_review_batch", "entries": [entry]}, house_dir=house)


def test_a_merge_step_must_use_exactly_the_relation_files(tmp_path):
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    report = private / "build.json"
    report.write_text(json.dumps({"kind": "merge_build", "manifest": {
        "base": {"file_id": ids["house"], "raw_sha256": "0" * 64},
        "insertions": [{"donor": {"file_id": ids["other"], "raw_sha256": "1" * 64}}]}}), encoding="utf-8")
    with pytest.raises(review_batch.ReviewBatchError, match="exactly this relation"):
        _plan(db, temp, {"kind": "open_review_batch", "entries": [{
            "review_id": held_review, "action": "merge", "build": str(report), "join_review": str(report),
            "raw_sha256": _sha(db, ids["held"], ids["house"]), "reason": "x"}]})


def test_a_merge_overturns_an_earlier_keep_both_decision_only_by_naming_it(tmp_path):
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    decision, again = _keep_apart(db, ids, house_review, actor="user_approval")
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    report = private / "build.json"
    report.write_text(json.dumps({"kind": "merge_build", "manifest": {
        "base": {"file_id": ids["house"], "raw_sha256": "0" * 64},
        "insertions": [{"donor": {"file_id": ids["other"], "raw_sha256": "1" * 64}}]}}), encoding="utf-8")
    entry = {"review_id": again, "action": "merge", "build": str(report), "join_review": str(report),
             "raw_sha256": _sha(db, ids["other"], ids["house"]), "reason": "x"}
    with pytest.raises(review_batch.ReviewBatchError, match=r"active decisions \[%d\]" % decision):
        _plan(db, temp, {"kind": "open_review_batch", "entries": [entry]})
    # Named, the decision no longer stops it (this build then fails its own check).
    with pytest.raises(review_batch.ReviewBatchError, match="exactly this relation"):
        _plan(db, temp, {"kind": "open_review_batch", "entries": [{**entry, "supersedes": [decision]}]})


def test_a_discarded_house_copy_is_deleted_in_the_same_apply(tmp_path):
    """The usual case after stage 3 opened a house-house relation."""
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    other = house / "ㄱ" / "가상 작품 외전.txt"
    plan = _apply(db, house, temp, {"kind": "open_review_batch", "entries": [{
        "review_id": house_review, "action": "discard", "file_id": ids["other"],
        "raw_sha256": _sha(db, ids["other"], ids["house"]), "reason": "the main copy holds it all"}]})
    assert [item["file_id"] for item in plan["purge"]] == [ids["other"]]
    assert not other.exists() and (house / "ㄱ" / "가상 작품 1-100 완.txt").is_file()
    conn = decision_store.connect_state_db_readonly(db)
    try:
        row = conn.execute("SELECT source, active FROM files WHERE file_id = ?", (ids["other"],)).fetchone()
        assert (row["source"], row["active"]) == ("quarantine", 0)
        assert conn.execute("SELECT state FROM review_items WHERE review_id = ?",
                            (house_review,)).fetchone()[0] not in ("pending", "deferred")
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()


def test_a_batch_that_changes_the_house_leaves_the_index_current(tmp_path):
    """A stale index made the next Folderling run scan the whole house."""
    import scanner

    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    index = review_batch.FILE_INDEX
    index.parent.mkdir()
    assert scanner.generate_file_list_from_state_db(
        str(house), str(index.with_name("file_list.json")), str(index), str(db))["ok"]
    assert scanner.validate_index_snapshot(house, index, db)["valid"]

    plan = _plan(db, temp, {"kind": "open_review_batch", "entries": [{
        "review_id": house_review, "action": "discard", "file_id": ids["other"],
        "raw_sha256": _sha(db, ids["other"], ids["house"]), "reason": "the main copy holds it all"}]})
    result = review_batch.apply_plan(str(db), str(house), str(temp), plan,
                                     confirm_count=plan["action_count"], confirm_sha=plan["plan_sha256"])

    assert result["index"]["index_updated"] and "warning" not in result["index"]
    snapshot = scanner.validate_index_snapshot(house, index, db)
    assert snapshot["valid"], snapshot["reason"]
    assert ids["other"] not in {entry.get("file_id") for entry in snapshot["entries"]}


def test_the_purge_stops_when_the_kept_copy_changed_after_approval(tmp_path, monkeypatch):
    import library_management

    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    kept = house / "ㄱ" / "가상 작품 1-100 완.txt"
    plan = _plan(db, temp, {"kind": "open_review_batch", "entries": [
        _batch(db, ids, held_review, house_review)["entries"][0]]})
    real_preview = library_management.purge_preview

    def preview_after_edit(*args, **kwargs):
        # The house copy is edited between the quarantine and the purge.
        kept.write_text("승인 뒤 바뀐 보관본", encoding="utf-8")
        return real_preview(*args, **kwargs)

    monkeypatch.setattr(library_management, "purge_preview", preview_after_edit)
    with pytest.raises(review_batch.ReviewBatchError):
        review_batch.apply_plan(db, house, temp, plan, confirm_count=plan["action_count"],
                                confirm_sha=plan["plan_sha256"])
    # Nothing is deleted; the discard waits quarantined as approved.
    assert [p for p in (temp / "trash_bin").rglob("*") if p.is_file()]
    import quarantine_review
    [item] = quarantine_review.queue_report(db)["items"]
    # The kept copy changed, so the next cleanup holds it instead of purging.
    assert item["category"] == "blocked"


def test_an_interrupted_purge_leaves_an_approved_quarantine_for_the_next_cleanup(tmp_path, monkeypatch):
    import library_management
    import quarantine_review

    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    plan = _plan(db, temp, {"kind": "open_review_batch", "entries": [
        _batch(db, ids, held_review, house_review)["entries"][0]]})

    def interrupted(*_args, **_kwargs):
        raise RuntimeError("interrupted purge")

    monkeypatch.setattr(library_management, "apply_purge", interrupted)
    with pytest.raises(RuntimeError, match="interrupted purge"):
        review_batch.apply_plan(db, house, temp, plan, confirm_count=plan["action_count"],
                                confirm_sha=plan["plan_sha256"])
    # Already approved: the next quarantine cleanup purges it without an AI read.
    [item] = quarantine_review.queue_report(db)["items"]
    assert item["category"] == "approved_cleared"


def _manage(db, work_files):
    """Make each file the sole managed representative of its own variant of one work."""
    conn = decision_store.connect_state_db(db)
    try:
        with decision_store.transaction(conn):
            work = conn.execute("INSERT INTO works(display_title) VALUES ('가상 작품')").lastrowid
            variants = {}
            for file_id in work_files:
                variant = conn.execute("INSERT INTO variants(work_bucket_id) VALUES (?)", (work,)).lastrowid
                conn.execute("UPDATE files SET variant_id = ?, assignment_state = 'managed', "
                             "assignment_origin = 'human_decision', protected = 1 WHERE file_id = ?",
                             (variant, file_id))
                conn.execute("INSERT INTO representatives(variant_id, file_id) VALUES (?, ?)", (variant, file_id))
                variants[file_id] = variant
        assert decision_store.doctor_issues(conn) == []
        return variants
    finally:
        conn.close()


def _discard_other(db, ids, house_review, discard, keep):
    return {"kind": "open_review_batch", "entries": [{
        "review_id": house_review, "action": "discard", "file_id": ids[discard],
        "raw_sha256": _sha(db, ids["other"], ids["house"]), "reason": "the kept copy holds it all"}]}


def _state(db, file_id):
    conn = decision_store.connect_state_db_readonly(db)
    try:
        row = conn.execute(
            "SELECT f.active, f.protected, f.variant_id, f.assignment_state, "
            "(SELECT variant_id FROM representatives r WHERE r.file_id = f.file_id) AS rep "
            "FROM files f WHERE file_id = ?", (file_id,)).fetchone()
        assert decision_store.doctor_issues(conn) == []
        return dict(row)
    finally:
        conn.close()


def test_a_representative_hands_its_role_to_the_unassigned_copy_it_is_discarded_for(tmp_path):
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    variants = _manage(db, [ids["other"]])
    plan = _apply(db, house, temp, _discard_other(db, ids, house_review, "other", "house"))
    assert plan["entries"][0]["handover"] == {"kind": "handover", "variant_id": variants[ids["other"]]}
    assert plan["purge"][0]["handover"] == "handover"
    kept = _state(db, ids["house"])
    assert (kept["rep"], kept["protected"], kept["assignment_state"]) == (variants[ids["other"]], 1, "managed")
    assert _state(db, ids["other"])["active"] == 0
    assert not (house / "ㄱ" / "가상 작품 외전.txt").exists()


def test_a_file_taking_over_a_representative_is_not_also_decided_on(tmp_path):
    # Pro C9: the decision changed the kept file before the handover read it.
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    _manage(db, [ids["other"]])
    batch = _discard_other(db, ids, house_review, "other", "house")
    batch["entries"].append({"review_id": held_review, "action": "decide", "verdict": "distinct_work",
                             "raw_sha256": _sha(db, ids["held"], ids["house"]), "reason": "다른 작품"})
    with pytest.raises(review_batch.ReviewBatchError, match="takes over a representative is also decided"):
        _plan(db, temp, batch)


def test_a_sole_representative_goes_for_another_variant_of_the_same_work(tmp_path):
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    variants = _manage(db, [ids["other"], ids["house"]])
    plan = _apply(db, house, temp, _discard_other(db, ids, house_review, "other", "house"))
    assert plan["entries"][0]["handover"]["kind"] == "sole_member"
    kept = _state(db, ids["house"])
    assert (kept["rep"], kept["protected"]) == (variants[ids["house"]], 1)
    assert _state(db, ids["other"])["active"] == 0


def test_several_volumes_go_for_one_complete_copy_in_one_batch(tmp_path):
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    second = house / "ㄱ" / "가상 작품 2권.txt"
    second.write_text("second 본문 " * 50, encoding="utf-8")
    conn = decision_store.connect_state_db(db)
    try:
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(conn, second, source="house")
        _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
        ids["second"] = row["file_id"]
        second_review = decision_store.add_review_item(
            conn, candidate_file_id=ids["second"], reference_file_id=ids["house"], classification="sweep_candidate")
    finally:
        conn.close()
    variants = _manage(db, [ids["other"], ids["second"], ids["house"]])
    batch = {"kind": "open_review_batch", "entries": [
        {"review_id": review, "action": "discard", "file_id": ids[key],
         "raw_sha256": _sha(db, ids[key], ids["house"]), "reason": "the complete copy holds this volume"}
        for review, key in ((house_review, "other"), (second_review, "second"))]}
    plan = _apply(db, house, temp, batch)
    assert [item["handover"] for item in plan["purge"]] == ["sole_member", "sole_member"]
    assert _state(db, ids["house"])["rep"] == variants[ids["house"]]
    assert _state(db, ids["other"])["active"] == 0 and _state(db, ids["second"])["active"] == 0


def _keep_apart(db, ids, review, *, actor, before_cutoff=False):
    """An active keep-both decision on the pair, then the relation opened again."""
    conn = decision_store.connect_state_db(db)
    try:
        decision = decision_store.apply_decision(conn, review_id=review, candidate_file_id=ids["other"],
                                                 reference_file_id=ids["house"], verdict="same_work_distinct_variant")
        with decision_store.transaction(conn):
            conn.execute("UPDATE decisions SET evidence_json = ? WHERE decision_id = ?",
                         (json.dumps({"actor": actor}), decision))
            if before_cutoff:
                conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
                             (quarantine_pipeline.CUTOFF_SETTING, json.dumps({"decision_id": decision})))
        again = decision_store.add_review_item(conn, candidate_file_id=ids["other"],
                                               reference_file_id=ids["house"], classification="sweep_candidate")
        return decision, again
    finally:
        conn.close()


def test_a_discard_overturns_an_earlier_keep_both_decision_only_by_naming_it(tmp_path):
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    decision, again = _keep_apart(db, ids, house_review, actor="user_approval")
    batch = _discard_other(db, ids, again, "other", "house")
    with pytest.raises(review_batch.ReviewBatchError, match=r"active decisions \[%d\]" % decision):
        _plan(db, temp, batch)
    batch["entries"][0]["supersedes"] = [decision]
    plan = _apply(db, house, temp, batch)
    assert plan["purge"][0]["supersedes"] == [decision]
    assert _state(db, ids["other"])["active"] == 0

    # A person's keep-both from the restore flow stands, even before the cutoff.
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path / "b")
    decision, again = _keep_apart(db, ids, house_review, actor="local_user", before_cutoff=True)
    batch = _discard_other(db, ids, again, "other", "house")
    batch["entries"][0]["supersedes"] = [decision]
    with pytest.raises(review_batch.ReviewBatchError, match="person's decision"):
        _plan(db, temp, batch)


def test_a_representative_is_never_discarded_across_works_or_against_a_person(tmp_path):
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    _manage(db, [ids["other"]])
    _manage(db, [ids["house"]])     # a second, different work
    with pytest.raises(review_batch.ReviewBatchError, match="different managed works"):
        _plan(db, temp, _discard_other(db, ids, house_review, "other", "house"))

    db, house, temp, ids, held_review, house_review = _fixture(tmp_path / "b")
    _manage(db, [ids["other"], ids["house"]])
    conn = decision_store.connect_state_db(db)
    try:
        # A person kept them apart after the patch (no pipeline approval).
        decision_store.apply_decision(conn, review_id=house_review, candidate_file_id=ids["other"],
                                      reference_file_id=ids["house"], verdict="same_work_distinct_variant")
        again = decision_store.add_review_item(conn, candidate_file_id=ids["other"],
                                               reference_file_id=ids["house"], classification="sweep_candidate")
    finally:
        conn.close()
    with pytest.raises(review_batch.ReviewBatchError, match="person's decision"):
        _plan(db, temp, _discard_other(db, ids, again, "other", "house"))


def _human_entry(db, ids, review, evidence):
    import hashlib
    return {"review_id": review, "action": "human", "classification": "human_needed",
            "raw_sha256": _sha(db, ids["other"], ids["house"]),
            "reason": "which translation to keep is a person's choice",
            "evidence_path": str(evidence), "evidence_sha256": hashlib.sha256(evidence.read_bytes()).hexdigest()}


def test_a_relation_the_ai_sends_to_a_person_shows_as_a_human_check(tmp_path):
    # A hold kept only in the AI's private notes left the dashboard counting
    # the relation as AI work: the approved batch records the human route.
    import review_evidence
    import review_routing
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    evidence = tmp_path / "holds_evidence.json"
    evidence.write_text('{"note": "two translations"}', encoding="utf-8")

    def route():
        conn = decision_store.connect_state_db_readonly(db)
        try:
            row = conn.execute("SELECT * FROM review_items WHERE review_id = ?", (house_review,)).fetchone()
            return row["state"], review_routing.assessed_review_route(conn, row), \
                [item["review_id"] for item in review_evidence.gather(conn)["items"]], \
                conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
        finally:
            conn.close()

    assert route()[1] is None
    before = {path: path.read_bytes() for path in house.rglob("*.txt")}
    plan = _apply(db, house, temp, {"kind": "open_review_batch",
                                    "entries": [_human_entry(db, ids, house_review, evidence)]})
    assert plan["counts"]["human"] == 1
    state, current, gathered, decisions = route()
    assert (state, current, decisions) == ("pending", "human", 0)
    assert house_review not in gathered and held_review in gathered
    assert {path: path.read_bytes() for path in house.rglob("*.txt")} == before


def test_a_human_route_needs_its_evidence_and_no_other_step_on_the_relation(tmp_path):
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    evidence = tmp_path / "holds_evidence.json"
    evidence.write_text("{}", encoding="utf-8")
    entry = _human_entry(db, ids, house_review, evidence)
    with pytest.raises(review_batch.ReviewBatchError, match="evidence file missing or SHA mismatch"):
        _plan(db, temp, {"kind": "open_review_batch", "entries": [{**entry, "evidence_sha256": "0" * 64}]})
    decide = {"review_id": house_review, "action": "decide", "verdict": "distinct_work",
              "raw_sha256": entry["raw_sha256"], "reason": "a side story"}
    with pytest.raises(review_batch.ReviewBatchError, match="sent to a person has another step"):
        _plan(db, temp, {"kind": "open_review_batch", "entries": [entry, decide]})


def _fingerprint_on_other_device(db, file_id, review_id, *, dev_delta, ino_delta=0):
    """Current fingerprint recorded under another st_dev (fingerprints are
    immutable, so a copy of the row becomes the file's and the review's)."""
    conn = decision_store.connect_state_db(db)
    try:
        row = dict(conn.execute(
            "SELECT fp.* FROM fingerprints fp JOIN files f ON f.current_fingerprint_id = fp.fingerprint_id "
            "WHERE f.file_id = ?", (file_id,)).fetchone())
        old = row.pop("fingerprint_id")
        row["dev"] += dev_delta
        row["ino"] += ino_delta
        row["normalizer_version"] = f"{row['normalizer_version']}-drift{dev_delta}{ino_delta}"
        with decision_store.transaction(conn):
            new = conn.execute(f"INSERT INTO fingerprints({','.join(row)}) VALUES ({','.join('?' for _ in row)})",
                               tuple(row.values())).lastrowid
            conn.execute("UPDATE files SET current_fingerprint_id = ? WHERE file_id = ?", (new, file_id))
            for column in ("left_fingerprint_id", "right_fingerprint_id"):
                conn.execute(f"UPDATE review_items SET {column} = ? WHERE review_id = ? AND {column} = ?",
                             (new, review_id, old))
    finally:
        conn.close()


def test_a_human_route_holds_across_a_device_number_drift_of_the_fingerprint(tmp_path):
    # APFS can renumber the mount: the files row is rebound to the new
    # st_dev while the immutable fingerprint keeps the old one.
    import review_routing
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    _fingerprint_on_other_device(db, ids["other"], house_review, dev_delta=2)
    evidence = tmp_path / "holds_evidence.json"
    evidence.write_text("{}", encoding="utf-8")
    _apply(db, house, temp, {"kind": "open_review_batch",
                             "entries": [_human_entry(db, ids, house_review, evidence)]})
    conn = decision_store.connect_state_db_readonly(db)
    try:
        row = conn.execute("SELECT * FROM review_items WHERE review_id = ?", (house_review,)).fetchone()
        assert review_routing.assessed_review_route(conn, row) == "human"
    finally:
        conn.close()
    # Any other identity difference still invalidates the route.
    _fingerprint_on_other_device(db, ids["other"], house_review, dev_delta=2, ino_delta=1)
    conn = decision_store.connect_state_db_readonly(db)
    try:
        row = conn.execute("SELECT * FROM review_items WHERE review_id = ?", (house_review,)).fetchone()
        assert review_routing.assessed_review_route(conn, row) is None
    finally:
        conn.close()


def _move_with_operation(db, house, file_id, name, *, sha_override=None):
    """Move a house file the way a committed intake does: the immutable
    fingerprint stays at the old place, an operation records the move."""
    conn = decision_store.connect_state_db(db)
    try:
        row = conn.execute("SELECT * FROM files WHERE file_id = ?", (file_id,)).fetchone()
        old = Path(row["canonical_path"])
        new = house / "ㄱ" / name
        data = old.read_bytes()
        new.write_bytes(data)  # a copy: new inode, as an intake across folders
        os.utime(new, ns=(row["mtime_ns"], row["mtime_ns"]))
        old.unlink()
        st = new.stat()
        sha = conn.execute("SELECT raw_sha256 FROM fingerprints WHERE fingerprint_id = ?",
                           (row["current_fingerprint_id"],)).fetchone()[0]
        with decision_store.transaction(conn):
            conn.execute("UPDATE files SET canonical_path = ?, dev = ?, ino = ?, size = ?, mtime_ns = ? "
                         "WHERE file_id = ?", (str(new), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, file_id))
            conn.execute(
                "INSERT INTO operations(run_id, action, source_path, dest_path, file_id, expected_size, "
                "expected_mtime_ns, expected_fingerprint_id, source_dev, source_ino, source_sha256, "
                "destination_dev, destination_ino, destination_size, destination_mtime_ns, destination_sha256, state) "
                "VALUES ('test-run', 'house_ingest', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'committed')",
                (str(old), str(new), file_id, row["size"], row["mtime_ns"], row["current_fingerprint_id"],
                 row["dev"], row["ino"], sha, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns,
                 sha_override or sha))
    finally:
        conn.close()


@pytest.mark.parametrize("recorded_move", [True, False])
def test_a_human_route_holds_for_a_file_moved_after_its_fingerprint(tmp_path, recorded_move):
    # An intake fingerprints the bytes in temp, then moves them into the
    # house: the fingerprint keeps the old place, a committed move links them.
    db, house, temp, ids, held_review, house_review = _fixture(tmp_path)
    _move_with_operation(db, house, ids["other"], "가상 작품 외전 (옮김).txt",
                         sha_override=None if recorded_move else "0" * 64)
    evidence = tmp_path / "holds_evidence.json"
    evidence.write_text("{}", encoding="utf-8")
    batch = {"kind": "open_review_batch", "entries": [_human_entry(db, ids, house_review, evidence)]}
    if not recorded_move:
        # No move of these bytes explains the new place: refused, nothing kept.
        with pytest.raises(review_batch.ReviewBatchError, match="identity disagree"):
            _plan(db, temp, batch)
        return
    _apply(db, house, temp, batch)
    import review_routing
    conn = decision_store.connect_state_db_readonly(db)
    try:
        row = conn.execute("SELECT * FROM review_items WHERE review_id = ?", (house_review,)).fetchone()
        assert review_routing.assessed_review_route(conn, row) == "human"
    finally:
        conn.close()
