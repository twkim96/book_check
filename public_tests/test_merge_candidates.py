import hashlib
import json
import os

import pytest

import decision_store
import merge_candidates
import quarantine_pipeline
from dedup_mutations import _ensure_intake_fingerprint, _file_state
from quarantine_review import QuarantineReviewError


def _scene(seed, lines):
    return "".join(f"{seed} 장면 {n}번째 문장이 이어진다. 고유 값 {n * 7919 % 10007}.\n" for n in range(lines))


def _register(conn, path):
    with decision_store.transaction(conn):
        row = decision_store.reconcile_file_metadata(conn, path, source="house")
    _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
    return row["file_id"]


@pytest.fixture
def pair(tmp_path):
    house, temp = tmp_path / "house", tmp_path / "temp"
    house.mkdir()
    temp.mkdir()
    p1, p2, p3, p4 = (_scene(name, 300) for name in ("시작", "중반", "누락", "결말"))
    base_path = house / "작품 1-100.txt"
    donor_path = house / "작품 1-100 다른본.txt"
    base_path.write_text(p1 + p2 + p4, encoding="utf-8")     # lacks p3
    donor_path.write_text(p1 + p3 + p4, encoding="utf-8")    # lacks p2
    state_db = tmp_path / ".state" / "dedup.sqlite3"
    conn = decision_store.initialize_state_db(state_db)
    try:
        base_id, donor_id = _register(conn, base_path), _register(conn, donor_path)
        shas = {fid: conn.execute("SELECT fp.raw_sha256 FROM files f JOIN fingerprints fp "
                                  "ON fp.fingerprint_id = f.current_fingerprint_id WHERE f.file_id = ?",
                                  (fid,)).fetchone()[0] for fid in (base_id, donor_id)}
    finally:
        conn.close()
    manifest = {
        "kind": "merge_manifest",
        "base": {"file_id": base_id, "raw_sha256": shas[base_id]},
        "insertions": [{
            "insert_at": len(p1 + p2), "anchor_before": (p1 + p2)[-30:],
            "donor": {"file_id": donor_id, "raw_sha256": shas[donor_id]},
            "spans": [[len(p1), len(p1 + p3)]], "reason": "중반 뒤 빠진 장면",
        }],
    }
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    os.chmod(private, 0o700)
    return {"state_db": state_db, "house": house, "temp": temp, "base_id": base_id, "donor_id": donor_id,
            "shas": shas, "manifest": manifest, "private": private, "expected": p1 + p2 + p3 + p4,
            "base_path": base_path, "donor_path": donor_path}


def _record_merge_verdict(fx):
    conn = decision_store.connect_state_db(fx["state_db"])
    try:
        with decision_store.transaction(conn):
            batch = quarantine_pipeline.create_batch(conn, kind="periodic_sweep", tool_version="t",
                                                     policy_version="sweep-1.0")
            left, right = sorted((fx["base_id"], fx["donor_id"]))
            quarantine_pipeline.insert_assessment(
                conn, batch_id=batch, subject_kind="file_pair", left_file_id=left, right_file_id=right,
                left_raw_sha256=fx["shas"][left], right_raw_sha256=fx["shas"][right],
                verdict="merge_needed", reason="서로 빠진 장면", policy_version="sweep-1.0", tool_version="t")
    finally:
        conn.close()


def _write(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_build_rebuilds_the_base_and_proves_both_copies_are_covered(pair):
    manifest = _write(pair["private"] / "m.json", pair["manifest"])
    report = merge_candidates.build(pair["state_db"], manifest, pair["private"])
    candidate = open(report["candidate_path"], encoding="utf-8").read()
    assert candidate == pair["expected"]
    assert report["candidate_sha256"] == hashlib.sha256(candidate.encode()).hexdigest()
    assert all(c["covered"] for c in report["coverage"].values())
    assert report["verdict_problems"] == [f"no_merge_needed_verdict:{pair['donor_id']}"]
    with pytest.raises(FileExistsError):
        merge_candidates.build(pair["state_db"], manifest, pair["private"])


@pytest.mark.parametrize("change, message", [
    (lambda m: m["insertions"][0].update(insert_at=m["insertions"][0]["insert_at"] - 3), "line boundary"),
    (lambda m: m["insertions"][0].update(anchor_before="다른 문장"), "anchor"),
    (lambda m: m["insertions"][0]["spans"][0].__setitem__(1, m["insertions"][0]["spans"][0][1] - 2), "whole lines"),
    (lambda m: m["insertions"][0]["spans"].__setitem__(0, [0, m["insertions"][0]["spans"][0][0]]), "already in the base"),
    (lambda m: m["base"].update(raw_sha256="0" * 64), "fingerprint differs"),
])
def test_build_refuses_unsafe_manifests(pair, change, message):
    manifest = json.loads(json.dumps(pair["manifest"]))
    change(manifest)
    with pytest.raises(QuarantineReviewError, match=message):
        merge_candidates.build(pair["state_db"], _write(pair["private"] / "m.json", manifest), pair["private"])


def test_adoption_ingests_the_merge_and_quarantines_covered_originals(pair, tmp_path):
    _record_merge_verdict(pair)
    report = merge_candidates.build(pair["state_db"], _write(pair["private"] / "m.json", pair["manifest"]),
                                    pair["private"])
    build_path = report["report_path"]
    review = _write(pair["private"] / "review.json", {
        "kind": "merge_join_review", "candidate_sha256": report["candidate_sha256"], "accepted": True,
        "reason": "삽입 경계 앞뒤 회차가 자연스럽게 이어진다", "read_ranges": [{"chars": 3000}]})
    roots = {"temp_dir": pair["temp"]}
    plan = merge_candidates.build_plan(pair["state_db"], build_path, review, **roots)
    assert plan["apply_available"] and plan["action_count"] == 3
    assert {e["file_id"] for e in plan["quarantine"]} == {pair["base_id"], pair["donor_id"]}
    plan_path = _write(pair["private"] / "plan.json", plan)
    with pytest.raises(QuarantineReviewError, match="confirmation"):
        merge_candidates.apply(pair["state_db"], plan_path, build_path, review, house_dir=pair["house"],
                               index_path=tmp_path / "index.json", confirm_count=1,
                               confirm_plan_sha256=plan["plan_sha256"], **roots)
    result = merge_candidates.apply(pair["state_db"], plan_path, build_path, review, house_dir=pair["house"],
                                    index_path=tmp_path / "index.json", confirm_count=3,
                                    confirm_plan_sha256=plan["plan_sha256"], **roots)
    assert result["rebuilt_from_manifest"] and result["doctor_issue_count"] == 0
    merged = pair["house"] / "작품 1-100 [복구합본].txt"
    assert merged.read_text(encoding="utf-8") == pair["expected"]
    assert not pair["base_path"].exists() and not pair["donor_path"].exists()
    conn = decision_store.connect_state_db(pair["state_db"])
    try:
        states = conn.execute(
            "SELECT i.state, i.state_reason, o.keep_file_id FROM quarantine_items i "
            "JOIN operations o ON o.operation_id = i.operation_id").fetchall()
        assert len(states) == 2
        assert all(s["state"] == "cleared" and s["state_reason"].startswith("user_approval:merge:")
                   and s["keep_file_id"] == result["new_file_id"] for s in states)
    finally:
        conn.close()


def test_plan_requires_an_accepted_review_of_this_candidate(pair):
    _record_merge_verdict(pair)
    report = merge_candidates.build(pair["state_db"], _write(pair["private"] / "m.json", pair["manifest"]),
                                    pair["private"])
    wrong = _write(pair["private"] / "review.json", {
        "kind": "merge_join_review", "candidate_sha256": "0" * 64, "accepted": True, "reason": "x"})
    with pytest.raises(QuarantineReviewError, match="name this candidate"):
        merge_candidates.build_plan(pair["state_db"], report["report_path"], wrong, temp_dir=pair["temp"])
    pair["donor_path"].write_text("바뀜\n", encoding="utf-8")
    good = _write(pair["private"] / "review2.json", {
        "kind": "merge_join_review", "candidate_sha256": report["candidate_sha256"], "accepted": True, "reason": "x"})
    with pytest.raises(QuarantineReviewError, match="differ"):
        merge_candidates.build_plan(pair["state_db"], report["report_path"], good, temp_dir=pair["temp"])
