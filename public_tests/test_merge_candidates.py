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


def _distinct_scene(seed, lines):
    """Lines that share no template with ``_scene``: a passage, not a revision of one."""
    return "".join(f"{n * 31 % 97}: {seed}{'가나다라마바사아자차카타파하'[n % 14] * (n % 5 + 3)} 강 건너 {n}채의 집.\n"
                   for n in range(lines))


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
    assert report["verdict_problems"] == [f"latest_verdict_not_merge_needed:{pair['donor_id']}"]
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


def _manage(state_db, works):
    """Make each file the sole managed representative of its own variant; files in one list share a work."""
    conn = decision_store.connect_state_db(state_db)
    try:
        variants = {}
        with decision_store.transaction(conn):
            for files in works:
                work = conn.execute("INSERT INTO works(display_title) VALUES ('작품')").lastrowid
                for file_id in files:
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


def _plan_merge(fx):
    _record_merge_verdict(fx)
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", fx["manifest"]), fx["private"])
    review = _write(fx["private"] / "review.json", {
        "kind": "merge_join_review", "candidate_sha256": report["candidate_sha256"], "accepted": True,
        "reason": "삽입 경계 앞뒤 회차가 자연스럽게 이어진다", "read_ranges": [{"chars": 3000}]})
    return report["report_path"], review, merge_candidates.build_plan(
        fx["state_db"], report["report_path"], review, temp_dir=fx["temp"])


def test_representative_originals_hand_their_role_to_the_merged_copy(pair, tmp_path):
    variants = _manage(pair["state_db"], [[pair["base_id"], pair["donor_id"]]])
    build_path, review, plan = _plan_merge(pair)
    assert plan["apply_available"] and not plan["kept"]
    kinds = {e["file_id"]: e["handover"]["kind"] for e in plan["quarantine"]}
    # The base's variant takes the merged copy in; the donor's variant is left empty.
    assert kinds == {pair["base_id"]: "handover", pair["donor_id"]: "sole_member"}
    result = merge_candidates.adopt(pair["state_db"], build_path, review, house_dir=pair["house"],
                                    temp_dir=pair["temp"], index_path=tmp_path / "index.json",
                                    plan_sha256=plan["plan_sha256"])
    assert result["status"] == "succeeded", result["problems"]
    conn = decision_store.connect_state_db_readonly(pair["state_db"])
    try:
        merged = conn.execute("SELECT f.protected, f.variant_id, f.assignment_state, r.variant_id AS rep "
                              "FROM files f LEFT JOIN representatives r ON r.file_id = f.file_id "
                              "WHERE f.file_id = ?", (result["new_file_id"],)).fetchone()
        assert (merged["protected"], merged["variant_id"], merged["rep"], merged["assignment_state"]) == \
            (1, variants[pair["base_id"]], variants[pair["base_id"]], "managed")
        assert conn.execute("SELECT COUNT(*) FROM files WHERE variant_id = ? AND active = 1",
                            (variants[pair["donor_id"]],)).fetchone()[0] == 0
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()


def test_a_representative_of_another_work_stays_out_of_the_merge(pair):
    _manage(pair["state_db"], [[pair["base_id"]], [pair["donor_id"]]])
    _build_path, _review, plan = _plan_merge(pair)
    assert [e["file_id"] for e in plan["quarantine"]] == [pair["base_id"]]
    (kept,) = plan["kept"]
    assert kept["file_id"] == pair["donor_id"]
    assert kept["reasons"][:2] == ["protected", "managed_member"]
    assert kept["reasons"][2] == "no_handover:the files belong to different managed works"


def _adopt_with_extra_link(pair, tmp_path, monkeypatch, *, transient):
    """Adopt while a second link to the base exists, as a sync service makes."""
    import scanner

    _record_merge_verdict(pair)
    report = merge_candidates.build(pair["state_db"], _write(pair["private"] / "m.json", pair["manifest"]),
                                    pair["private"])
    review = _write(pair["private"] / "review.json", {
        "kind": "merge_join_review", "candidate_sha256": report["candidate_sha256"], "accepted": True,
        "reason": "삽입 경계 앞뒤 회차가 자연스럽게 이어진다", "read_ranges": [{"chars": 3000}]})
    plan = merge_candidates.build_plan(pair["state_db"], report["report_path"], review, temp_dir=pair["temp"])
    extra = tmp_path / "sync-link.txt"
    waited = []
    original = scanner._wait_for_single_links
    doctor = decision_store.doctor_issues

    def doctor_meeting_the_link(conn, **kwargs):
        # The link appears after the plan pinned the base, as Doctor runs.
        if not waited and not extra.exists():
            os.link(pair["base_path"], extra)
        return doctor(conn, **kwargs)

    def wait(paths, **_kwargs):
        waited.append([str(p) for p in paths])
        if transient:
            extra.unlink()
        return original(paths, timeout=0, poll=0)

    monkeypatch.setattr(scanner, "_wait_for_single_links", wait)
    monkeypatch.setattr(decision_store, "doctor_issues", doctor_meeting_the_link)
    try:
        return merge_candidates.adopt(pair["state_db"], report["report_path"], review, house_dir=pair["house"],
                                      temp_dir=pair["temp"], index_path=tmp_path / "index.json",
                                      plan_sha256=plan["plan_sha256"]), waited
    finally:
        if extra.exists():
            extra.unlink()


def test_adoption_waits_out_a_transient_extra_link(pair, tmp_path, monkeypatch):
    # A second merge in one batch met the first one's freshly published file
    # with a second link for a moment, and Doctor refused the adoption.
    result, waited = _adopt_with_extra_link(pair, tmp_path, monkeypatch, transient=True)
    assert waited == [[str(pair["base_path"])]]
    assert result["status"] == "succeeded" and result["doctor_issue_count"] == 0
    assert not pair["base_path"].exists()


def test_adoption_refuses_a_lasting_extra_link(pair, tmp_path, monkeypatch):
    with pytest.raises(QuarantineReviewError, match="doctor failed before merge adoption: unsafe_file_link"):
        _adopt_with_extra_link(pair, tmp_path, monkeypatch, transient=False)
    assert pair["base_path"].exists()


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


# ---- external review 2026-12-01

def _house(tmp_path, texts):
    """House files from {name: text}, registered; returns ids, shas and paths."""
    house, temp = tmp_path / "house", tmp_path / "temp"
    house.mkdir(exist_ok=True)
    temp.mkdir(exist_ok=True)
    state_db = tmp_path / ".state" / "dedup.sqlite3"
    conn = decision_store.initialize_state_db(state_db)
    ids, shas, paths = {}, {}, {}
    try:
        for key, (name, text) in texts.items():
            paths[key] = house / name
            if isinstance(text, bytes):
                paths[key].write_bytes(text)
            else:
                paths[key].write_text(text, encoding="utf-8")
            ids[key] = _register(conn, paths[key])
            shas[key] = hashlib.sha256(paths[key].read_bytes()).hexdigest()
    finally:
        conn.close()
    private = tmp_path / "private"
    private.mkdir(mode=0o700, exist_ok=True)
    os.chmod(private, 0o700)
    return {"state_db": state_db, "house": house, "temp": temp, "ids": ids, "shas": shas,
            "paths": paths, "private": private}


def _verdicts(fx, base, donors, verdict="merge_needed"):
    conn = decision_store.connect_state_db(fx["state_db"])
    try:
        with decision_store.transaction(conn):
            batch = quarantine_pipeline.create_batch(conn, kind="periodic_sweep", tool_version="t",
                                                     policy_version="sweep-1.0")
            for donor in donors:
                left, right = sorted((fx["ids"][base], fx["ids"][donor]))
                key = {fx["ids"][base]: base, fx["ids"][donor]: donor}
                quarantine_pipeline.insert_assessment(
                    conn, batch_id=batch, subject_kind="file_pair", left_file_id=left, right_file_id=right,
                    left_raw_sha256=fx["shas"][key[left]], right_raw_sha256=fx["shas"][key[right]],
                    verdict=verdict, reason="r", policy_version="sweep-1.0", tool_version="t")
    finally:
        conn.close()


def _manifest(fx, base, insertions):
    return {"kind": "merge_manifest", "base": {"file_id": fx["ids"][base], "raw_sha256": fx["shas"][base]},
            "insertions": [{"insert_at": at, "donor": {"file_id": fx["ids"][d], "raw_sha256": fx["shas"][d]},
                            "spans": spans, "reason": "r"} for at, d, spans in insertions]}


def _review(fx, report):
    return _write(fx["private"] / f"review-{report['candidate_sha256'][:8]}.json", {
        "kind": "merge_join_review", "candidate_sha256": report["candidate_sha256"], "accepted": True,
        "reason": "경계 확인"})


def test_an_original_with_a_passage_the_merge_left_out_is_kept(tmp_path):
    a, b, c, e = (_scene(n, 300) for n in ("공통", "추가", "기준", "끝"))
    g = _distinct_scene("누락분", 300)
    fx = _house(tmp_path, {"base": ("작품 1-9.txt", a + c + e), "donor": ("작품 1-9 다른본.txt", a + b + g + e)})
    _verdicts(fx, "base", ["donor"])
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", _manifest(
        fx, "base", [(len(a), "donor", [[len(a), len(a + b)]])])), fx["private"])
    assert report["coverage"][fx["ids"]["donor"]]["covered"] is False
    assert report["coverage"][fx["ids"]["donor"]]["missing_lines"] == 300
    plan = merge_candidates.build_plan(fx["state_db"], report["report_path"], _review(fx, report), temp_dir=fx["temp"])
    assert [e["file_id"] for e in plan["quarantine"]] == [fx["ids"]["base"]]
    assert plan["kept"][0]["reasons"] == ["not_fully_covered"]


def test_the_same_passage_from_two_donors_is_refused(tmp_path):
    a, b, c, e = (_scene(n, 300) for n in ("공통", "추가", "기준", "끝"))
    fx = _house(tmp_path, {"base": ("작품.txt", a + c + e), "d1": ("작품 a.txt", a + b + e),
                           "d2": ("작품 b.txt", a + b + e)})
    manifest = _manifest(fx, "base", [(len(a), "d1", [[len(a), len(a + b)]]),
                                      (len(a + c), "d2", [[len(a), len(a + b)]])])
    with pytest.raises(QuarantineReviewError, match="earlier insertion"):
        merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", manifest), fx["private"])


def test_a_later_verdict_replaces_an_earlier_merge_needed(tmp_path):
    a, b, c, e = (_scene(n, 300) for n in ("공통", "추가", "기준", "끝"))
    fx = _house(tmp_path, {"base": ("작품.txt", a + c + e), "donor": ("작품 a.txt", a + b + e)})
    _verdicts(fx, "base", ["donor"])
    _verdicts(fx, "base", ["donor"], verdict="foreign_insert")
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", _manifest(
        fx, "base", [(len(a), "donor", [[len(a), len(a + b)]])])), fx["private"])
    plan = merge_candidates.build_plan(fx["state_db"], report["report_path"], _review(fx, report), temp_dir=fx["temp"])
    assert plan["blocked_reasons"] == [f"latest_verdict_not_merge_needed:{fx['ids']['donor']}"]


def test_joins_at_a_file_end_without_a_newline_are_refused(tmp_path):
    a, b, c = (_scene(n, 300) for n in ("공통", "추가", "기준"))
    fx = _house(tmp_path, {"base": ("작품.txt", (a + c).rstrip("\n")), "donor": ("작품 a.txt", a + b.rstrip("\n"))})
    append = _manifest(fx, "base", [(len((a + c).rstrip("\n")), "donor", [[len(a), len(a + b.rstrip("\n"))]])])
    with pytest.raises(QuarantineReviewError, match="does not end with a newline"):
        merge_candidates.build(fx["state_db"], _write(fx["private"] / "m1.json", append), fx["private"])
    inside = _manifest(fx, "base", [(len(a), "donor", [[len(a), len(a + b.rstrip("\n"))]])])
    with pytest.raises(QuarantineReviewError, match="without a newline"):
        merge_candidates.build(fx["state_db"], _write(fx["private"] / "m2.json", inside), fx["private"])


def test_an_interrupted_adoption_resumes_with_the_remaining_quarantines(pair, tmp_path, monkeypatch):
    import dedup_mutations

    _record_merge_verdict(pair)
    report = merge_candidates.build(pair["state_db"], _write(pair["private"] / "m.json", pair["manifest"]),
                                    pair["private"])
    review = _write(pair["private"] / "review.json", {
        "kind": "merge_join_review", "candidate_sha256": report["candidate_sha256"], "accepted": True, "reason": "r"})
    plan = merge_candidates.build_plan(pair["state_db"], report["report_path"], review, temp_dir=pair["temp"])
    plan_path = _write(pair["private"] / "plan.json", plan)
    real, calls = dedup_mutations.user_quarantine, []

    def fail_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("injected stop")
        return real(*args, **kwargs)

    monkeypatch.setattr(dedup_mutations, "user_quarantine", fail_second)
    roots = {"house_dir": pair["house"], "temp_dir": pair["temp"]}
    with pytest.raises(RuntimeError, match="injected"):
        merge_candidates.apply(pair["state_db"], plan_path, report["report_path"], review,
                               index_path=tmp_path / "i.json", confirm_count=3,
                               confirm_plan_sha256=plan["plan_sha256"], **roots)
    monkeypatch.setattr(dedup_mutations, "user_quarantine", real)
    resumed = merge_candidates.build_plan(pair["state_db"], report["report_path"], review, temp_dir=pair["temp"])
    assert resumed["apply_available"] and resumed["adopted_file_id"]
    assert len(resumed["done"]) == 1 and len(resumed["quarantine"]) == 1 and resumed["action_count"] == 1
    # What was approved, without the progress: a resumed adoption is the same approval (Pro B5).
    assert resumed["approval_identity"] == plan["approval_identity"]
    result = merge_candidates.apply(pair["state_db"], _write(pair["private"] / "plan2.json", resumed),
                                    report["report_path"], review, index_path=tmp_path / "i.json",
                                    confirm_count=1, confirm_plan_sha256=resumed["plan_sha256"], **roots)
    assert result["status"] == "succeeded" and result["rebuilt_from_manifest"]
    assert not pair["base_path"].exists() and not pair["donor_path"].exists()


def _keep_apart(fx, *, actor, before_cutoff=False):
    conn = decision_store.connect_state_db(fx["state_db"])
    try:
        review = decision_store.add_review_item(conn, candidate_file_id=fx["donor_id"],
                                                reference_file_id=fx["base_id"], classification="sweep_candidate")
        decision = decision_store.apply_decision(conn, review_id=review, candidate_file_id=fx["donor_id"],
                                                 reference_file_id=fx["base_id"], verdict="same_work_distinct_variant")
        with decision_store.transaction(conn):
            conn.execute("UPDATE decisions SET evidence_json = ? WHERE decision_id = ?",
                         (json.dumps({"actor": actor}), decision))
            if before_cutoff:
                conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
                             (quarantine_pipeline.CUTOFF_SETTING, json.dumps({"decision_id": decision})))
        return decision
    finally:
        conn.close()


def test_a_standalone_merge_keeps_a_persons_decision_even_from_before_the_cutoff(pair):
    # Pro C5: the batch refuses this; the standalone path used to adopt it.
    _keep_apart(pair, actor="local_user", before_cutoff=True)
    _build, _review, plan = _plan_merge(pair)
    assert "human_relation_between_sources" in plan["blocked_reasons"] and not plan["apply_available"]


def test_a_standalone_merge_overturns_another_decision_only_by_naming_it(pair):
    decision = _keep_apart(pair, actor="user_approval")
    build, review, plan = _plan_merge(pair)
    assert plan["blocked_reasons"] == [f"decision_between_sources:{decision}"]
    named = merge_candidates.build_plan(pair["state_db"], build, review, temp_dir=pair["temp"],
                                        supersedes=[decision])
    assert named["apply_available"] and named["supersedes"] == [decision]
    assert named["plan_sha256"] != plan["plan_sha256"]
    wrong = merge_candidates.build_plan(pair["state_db"], build, review, temp_dir=pair["temp"],
                                        supersedes=[decision, decision + 99])
    assert wrong["blocked_reasons"] == [f"supersedes_not_between_sources:{decision + 99}"]


def test_the_approval_covers_the_join_review_it_was_planned_with(pair):
    # Pro C12: a join review edited after approval changes the plan SHA.
    build, review, plan = _plan_merge(pair)
    edited = json.loads(review.read_text(encoding="utf-8"))
    edited["reason"] += " (고침)"
    _write(review, edited)
    again = merge_candidates.build_plan(pair["state_db"], build, review, temp_dir=pair["temp"])
    assert again["plan_sha256"] != plan["plan_sha256"]
    assert again["approval_identity"] != plan["approval_identity"]


# ---- revision-level differences (2026-12-04 user decision)

def _revised(text, every):
    """The same lines with one word changed in every ``every``-th line."""
    lines = text.splitlines(keepends=True)
    return "".join(line.replace("이어진다", "계속된다") if n % every == 0 else line
                   for n, line in enumerate(lines))


def test_a_line_repeated_many_times_is_covered_by_count(tmp_path):
    a, c, e = (_scene(n, 300) for n in ("공통", "기준", "끝"))
    shout = "“멍!”\n" * 40      # one short line, far more often than the chain bound
    fx = _house(tmp_path, {"base": ("작품.txt", a + shout + c + shout + e)})
    cov = merge_candidates._coverage(fx["paths"]["base"].read_text(encoding="utf-8"),
                                     fx["paths"]["base"].read_text(encoding="utf-8"))
    assert cov["covered"] and cov["missing_chars"] == 0 and cov["frequent_chars"] > 0
    fewer = a + shout + c + e
    cov = merge_candidates._coverage(a + shout + c + shout + e, fewer)
    # Half the copies gone, 160 characters: a scattered revision, like a short gap.
    assert cov["covered"] and cov["revision_chars"] == 160
    long_shout = "“멍멍멍멍멍멍멍멍멍멍멍멍멍멍!”\n" * 40
    cov = merge_candidates._coverage(a + long_shout + c + long_shout + e, a + long_shout + c + e)
    assert cov["missing_lines"] == 40      # 640 characters missing by count
    # Those lines named disposable (a repeated separator block) are waived, not counted.
    second = len((a + long_shout + c).splitlines())
    cov = merge_candidates._coverage(a + long_shout + c + long_shout + e, a + long_shout + c + e,
                                     frozenset(range(second + 1, second + 41)))
    assert cov["covered"] and cov["waived_chars"] == len(long_shout) - 40


def test_a_donor_differing_by_word_revisions_is_covered_and_quarantined(tmp_path):
    a, b, c, e = (_scene(n, 300) for n in ("공통", "추가", "기준", "끝"))
    donor_text = _revised(a, 10) + b + _revised(e, 10)      # a missing passage plus scattered revisions
    fx = _house(tmp_path, {"base": ("작품 1-9.txt", a + c + e), "donor": ("작품 1-9 다른본.txt", donor_text)})
    _verdicts(fx, "base", ["donor"])
    start = len(_revised(a, 10))
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", _manifest(
        fx, "base", [(len(a), "donor", [[start, start + len(b)]])])), fx["private"])
    donor = report["coverage"][fx["ids"]["donor"]]
    assert donor["covered"] and donor["revision_chars"] > 0 and donor["missing_chars"] == 0
    plan = merge_candidates.build_plan(fx["state_db"], report["report_path"], _review(fx, report), temp_dir=fx["temp"])
    assert sorted(e["file_id"] for e in plan["quarantine"]) == sorted(fx["ids"].values())


def test_a_rewrite_beyond_the_revision_share_keeps_the_original(tmp_path):
    a, b, c, e = (_scene(n, 300) for n in ("공통", "추가", "기준", "끝"))
    donor_text = _revised(a, 1) + b + _revised(e, 1)        # every line reworded: a rewrite
    fx = _house(tmp_path, {"base": ("작품 1-9.txt", a + c + e), "donor": ("작품 1-9 다른본.txt", donor_text)})
    _verdicts(fx, "base", ["donor"])
    start = len(_revised(a, 1))
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", _manifest(
        fx, "base", [(len(a), "donor", [[start, start + len(b)]])])), fx["private"])
    plan = merge_candidates.build_plan(fx["state_db"], report["report_path"], _review(fx, report), temp_dir=fx["temp"])
    assert [e["file_id"] for e in plan["quarantine"]] == [fx["ids"]["base"]]
    assert plan["kept"][0]["reasons"] == ["too_much_revision"]


def test_suggest_places_the_missing_block_where_the_diff_puts_it(tmp_path):
    a, c, e = (_scene(n, 300) for n in ("공통", "기준", "끝"))
    b = _distinct_scene("빠진 장", 300)
    fx = _house(tmp_path, {"base": ("작품 1-9.txt", a + c + e), "donor": ("작품 1-9 다른본.txt", a + b + e)})
    manifest = merge_candidates.suggest(fx["state_db"], fx["ids"]["base"], fx["ids"]["donor"])
    # The base's own passage stays; the donor's different one follows it.
    assert [(i["insert_at"], i["spans"]) for i in manifest["insertions"]] == [(len(a + c), [[len(a), len(a + b)]])]
    assert manifest["suggestion"]["expected_coverage"][fx["ids"]["donor"]]["covered"]
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "s.json", manifest), fx["private"])
    assert open(report["candidate_path"], encoding="utf-8").read() == a + c + b + e


def test_suggest_inserts_the_block_but_not_the_revisions(tmp_path):
    a, c, e = (_scene(n, 300) for n in ("공통", "기준", "끝"))
    b = _distinct_scene("빠진 장", 300)
    fx = _house(tmp_path, {"base": ("작품 1-9.txt", a + e),
                           "donor": ("작품 1-9 다른본.txt", _revised(a, 10) + b + _revised(e, 10))})
    manifest = merge_candidates.suggest(fx["state_db"], fx["ids"]["base"], fx["ids"]["donor"])
    assert manifest["suggestion"]["inserted_chars"] == len(b)
    assert manifest["suggestion"]["expected_coverage"][fx["ids"]["donor"]]["covered"]
    (tmp_path / "r").mkdir()
    only_revised = _house(tmp_path / "r", {"base": ("작품.txt", a + c + e),
                                           "donor": ("작품 b.txt", _revised(a, 10) + _revised(c, 3) + e)})
    with pytest.raises(QuarantineReviewError, match="no donor block"):
        merge_candidates.suggest(only_revised["state_db"], only_revised["ids"]["base"], only_revised["ids"]["donor"])


# ---- originals with a few broken bytes

def _broken(text):
    """CP949 bytes of ``text`` with one undecodable byte in its middle line."""
    lines = text.splitlines(keepends=True)
    middle = len(lines) // 2
    return (b"".join(line.encode("cp949") for line in lines[:middle]) + b"\xff"
            + b"".join(line.encode("cp949") for line in lines[middle:]))


def test_an_original_with_broken_bytes_merges_and_carries_only_its_unique_damage(tmp_path):
    a, b, c, e = (_scene(n, 300) for n in ("공통", "추가", "기준", "끝"))
    damaged_a, damaged_b = (_broken(x).decode("cp949", errors="replace") for x in (a, b))
    fx = _house(tmp_path, {"base": ("작품 1-9.txt", a + c + e),
                           "donor": ("작품 1-9 다른본.txt", _broken(a) + _broken(b) + e.encode("cp949"))})
    _verdicts(fx, "base", ["donor"])
    start = len(damaged_a)
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", _manifest(
        fx, "base", [(len(a), "donor", [[start, start + len(damaged_b)]])])), fx["private"])
    donor = report["sources"][fx["ids"]["donor"]]
    assert donor["encoding"] == "cp949+replace" and donor["replacement_chars"] == 2
    # The damaged line the base has whole is a revision; the unique block keeps its one broken byte.
    assert report["candidate_replacement_chars"] == 1
    assert open(report["candidate_path"], encoding="utf-8").read() == a + damaged_b + c + e
    assert report["coverage"][fx["ids"]["donor"]]["covered"]
    build_path, review = report["report_path"], _review(fx, report)
    plan = merge_candidates.build_plan(fx["state_db"], build_path, review, temp_dir=fx["temp"])
    assert plan["apply_available"] and plan["replacement_chars"] == 1
    assert sorted(e["file_id"] for e in plan["quarantine"]) == sorted(fx["ids"].values())
    result = merge_candidates.apply(
        fx["state_db"], _write(fx["private"] / "plan.json", plan), build_path, review, house_dir=fx["house"],
        temp_dir=fx["temp"], index_path=tmp_path / "index.json", confirm_count=plan["action_count"],
        confirm_plan_sha256=plan["plan_sha256"])
    # Rebuilt from the quarantined originals with the recorded lossy decoding.
    assert result["rebuilt_from_manifest"] and result["doctor_issue_count"] == 0


def test_an_original_mixing_encodings_is_kept_while_its_replaced_text_reads_in_another(tmp_path):
    # Pro C10: a CP949 ending in a UTF-8 file became replacement characters,
    # so the merge seemed to hold the whole original.
    a, b, c, e = (_scene(n, 300) for n in ("공통", "추가", "기준", "끝"))
    ending = "그리고 마지막 장에서 두 사람은 오래된 약속을 지키러 바닷가 마을로 떠났다.\n"
    fx = _house(tmp_path, {"base": ("작품 1-9.txt", a + c + e),
                           "donor": ("작품 1-9 다른본.txt", (a + b + e).encode("utf-8") + ending.encode("cp949"))})
    _verdicts(fx, "base", ["donor"])
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", _manifest(
        fx, "base", [(len(a), "donor", [[len(a), len(a + b)]])])), fx["private"])
    donor = fx["ids"]["donor"]
    assert report["sources"][donor]["encoding"] == "utf-8+replace"
    damage = merge_candidates.recoverable_damage(fx["paths"]["donor"], "utf-8+replace")
    assert damage["lines"] == 1 and damage["first_line"] == (a + b + e).count("\n") + 1
    plan = merge_candidates.build_plan(fx["state_db"], report["report_path"], _review(fx, report), temp_dir=fx["temp"])
    kept = {item["file_id"]: item["reasons"] for item in plan["kept"]}
    assert "recoverable_damaged_text" in kept[donor]
    assert [item["file_id"] for item in plan["quarantine"]] == [fx["ids"]["base"]]


def test_a_few_broken_bytes_are_not_text_in_another_encoding(tmp_path):
    a = _scene("공통", 300)
    path = tmp_path / "broken.txt"
    path.write_bytes(_broken(a))
    assert merge_candidates.recoverable_damage(path, "cp949+replace")["chars"] == 0


@pytest.mark.parametrize("bom_side", ["donor", "base"])
def test_a_block_at_the_start_of_a_file_with_a_byte_order_mark_merges_after_it(tmp_path, bom_side):
    a, b, e = (_scene(n, 300) for n in ("공통", "앞장", "끝"))
    utf16 = lambda text: b"\xff\xfe" + text.encode("utf-16-le")     # the BOM is decoded as text
    texts = {"base": a + e, "donor": b + a + e}
    fx = _house(tmp_path, {key: (f"작품 {key}.txt", utf16(text) if key == bom_side else text)
                           for key, text in texts.items()})
    _verdicts(fx, "base", ["donor"])
    manifest = merge_candidates.suggest(fx["state_db"], fx["ids"]["base"], fx["ids"]["donor"])
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "s.json", manifest), fx["private"])
    assert open(report["candidate_path"], encoding="utf-8").read().lstrip("\ufeff") == b + a + e
    assert all(c["covered"] for c in report["coverage"].values())


def _removal_manifest(fx, base, start, end, holder):
    return {"kind": "merge_manifest", "base": {"file_id": fx["ids"][base], "raw_sha256": fx["shas"][base]},
            "insertions": [],
            "removals": [{"start": start, "end": end, "reason": "다른 작품이 섞임",
                          "held_by": {"file_id": fx["ids"][holder], "raw_sha256": fx["shas"][holder]}}]}


def test_a_foreign_passage_held_by_another_file_is_cut_and_only_the_base_is_quarantined(tmp_path):
    a, e = _scene("본편", 300), _scene("본편 뒤", 300)
    foreign = _distinct_scene("다른 작품", 300)
    fx = _house(tmp_path, {"base": ("작품 1-9.txt", a + foreign + e),
                           "holder": ("다른 작품 1-5.txt", _scene("앞", 50) + foreign + _scene("뒤", 50))})
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", _removal_manifest(
        fx, "base", len(a), len(a + foreign), "holder")), fx["private"])
    assert open(report["candidate_path"], encoding="utf-8").read() == a + e
    assert report["coverage"][fx["ids"]["base"]]["covered"] is True
    assert report["holders"] == {fx["ids"]["holder"]: fx["shas"]["holder"]}
    plan = merge_candidates.build_plan(fx["state_db"], report["report_path"], _review(fx, report), temp_dir=fx["temp"])
    assert not plan["blocked_reasons"]
    assert [item["file_id"] for item in plan["quarantine"]] == [fx["ids"]["base"]]


def test_a_removal_of_the_first_line_after_a_byte_order_mark_is_counted_from_line_one(tmp_path):
    # Pro C13: the BOM was counted as a line, so the cut first line was "missing".
    first = "".join(f"다른 작품 서두의 {n}번째 구절이 쉼 없이 이어지는 긴 첫 줄, " for n in range(30)) + "\n"
    foreign, e = first + _distinct_scene("다른 작품", 300), _scene("본편", 300)
    utf16 = lambda text: b"\xff\xfe" + text.encode("utf-16-le")
    fx = _house(tmp_path, {"base": ("작품 1-9.txt", utf16(foreign + e)),
                           "holder": ("다른 작품 1-5.txt", _scene("앞", 50) + foreign + _scene("뒤", 50))})
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", _removal_manifest(
        fx, "base", 1, 1 + len(foreign), "holder")), fx["private"])
    base = report["coverage"][fx["ids"]["base"]]
    assert base["covered"] is True and base["missing_chars"] == 0


def test_a_removal_the_holder_does_not_hold_is_refused(tmp_path):
    a, e = _scene("본편", 300), _scene("본편 뒤", 300)
    foreign = _distinct_scene("다른 작품", 300)
    fx = _house(tmp_path, {"base": ("작품 1-9.txt", a + foreign + e),
                           "holder": ("다른 작품 1-5.txt", _scene("앞", 50) + foreign[: len(foreign) // 2])})
    with pytest.raises(QuarantineReviewError, match="does not hold"):
        merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", _removal_manifest(
            fx, "base", len(a), len(a + foreign), "holder")), fx["private"])


@pytest.mark.parametrize("stem, name", [
    ("작품 1-9", "작품 1-9 [복구합본].txt"),
    ("작품 1-9 [복구합본]", "작품 1-9 [복구합본 2].txt"),
    ("작품 1-9 [복구합본 2]", "작품 1-9 [복구합본 3].txt"),
])
def test_a_merge_of_a_merged_copy_numbers_its_name_instead_of_repeating_the_suffix(tmp_path, stem, name):
    a, b, c, e = (_scene(n, 300) for n in ("공통", "추가", "기준", "끝"))
    fx = _house(tmp_path, {"base": (stem + ".txt", a + c + e), "donor": ("작품 다른본.txt", a + b + e)})
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", _manifest(
        fx, "base", [(len(a), "donor", [[len(a), len(a + b)]])])), fx["private"])
    assert os.path.basename(report["destination"]) == name


def test_a_passage_between_repeated_lines_is_one_missing_run_not_two_small_revisions(tmp_path):
    # Review C2: a 200-char line repeated elsewhere, 400 unique chars and the
    # repeated line again, all left out: 800 missing chars, not two revisions.
    shout = "와아아아! " * 40
    unique = "".join(f"오직 이 사본에만 있는 장면 {n}번째 문장이다, 고유 값 {n * 37}.\n" for n in range(12))
    body = _scene("본문", 300)
    repeats = "".join(f"{shout}\n{_scene(f'구간{n}', 3)}" for n in range(10))
    original = body + repeats + shout + "\n" + unique + shout + "\n" + _scene("끝", 200)
    candidate = body + repeats + _scene("끝", 200)
    coverage = merge_candidates._coverage(original, candidate)
    assert coverage["covered"] is False
    assert coverage["missing_chars"] >= len(merge_candidates._normalized(unique))


def test_long_repeated_lines_out_of_order_are_not_covered_by_count(tmp_path):
    a, b, c = ("가" * 300 + "\n", "나" * 300 + "\n", "다" * 300 + "\n")
    coverage = merge_candidates._coverage((a + b + c) * 9, a * 9 + b * 9 + c * 9)
    assert coverage["covered"] is False


def test_a_duplicate_span_is_waived_only_when_the_merge_holds_its_lines():
    body, moved, lost = _scene("본문", 200), _scene("옮긴 장", 40), _distinct_scene("잃은 장", 40)
    original = body + moved + lost + _scene("끝", 100)
    candidate = moved + body + _scene("끝", 100)          # the moved chapter is elsewhere; the lost one is not
    first = len(body.splitlines()) + 1
    span = range(first, first + len((moved + lost).splitlines()))
    coverage = merge_candidates._coverage(original, candidate, dict.fromkeys(span, "duplicate"))
    assert coverage["waived_chars"] == len(merge_candidates._normalized(moved))
    assert coverage["missing_chars"] == len(merge_candidates._normalized(lost))


def _adopt(fx, report, tmp_path):
    review = _review(fx, report)
    plan = merge_candidates.build_plan(fx["state_db"], report["report_path"], review, temp_dir=fx["temp"])
    plan_path = _write(fx["private"] / f"plan-{report['candidate_sha256'][:8]}.json", plan)
    return merge_candidates.apply(fx["state_db"], plan_path, report["report_path"], review, house_dir=fx["house"],
                                  temp_dir=fx["temp"], index_path=tmp_path / "index.json",
                                  confirm_count=plan["action_count"], confirm_plan_sha256=plan["plan_sha256"])


def _purge_reasons(fx, result):
    from library_management import purge_preview

    ops = [q["operation_id"] for q in result["quarantined"]]
    return {item["file_id"]: item["blocked_reasons"]
            for item in purge_preview(fx["state_db"], operation_ids=ops)["items"]}


def test_purging_a_merge_original_proves_it_again_including_the_holder_of_a_cut_passage(tmp_path):
    a, e = _scene("본편", 300), _scene("본편 뒤", 300)
    foreign = _distinct_scene("다른 작품", 300)
    holder_text = _scene("앞", 50) + foreign + _scene("뒤", 50)
    fx = _house(tmp_path, {"base": ("작품 1-9.txt", a + foreign + e), "holder": ("다른 작품 1-5.txt", holder_text)})
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", _removal_manifest(
        fx, "base", len(a), len(a + foreign), "holder")), fx["private"])
    result = _adopt(fx, report, tmp_path)
    proof = merge_candidates.proof_dir(fx["state_db"]) / f"{report['candidate_sha256']}.json"
    assert json.loads(proof.read_text(encoding="utf-8"))["manifest"]["removals"]
    assert _purge_reasons(fx, result) == {fx["ids"]["base"]: []}

    # The holder lost the cut passage after the adoption: the base's purge waits.
    fx["paths"]["holder"].write_text(_scene("앞", 50) + _scene("뒤", 50), encoding="utf-8")
    assert _purge_reasons(fx, result) == {fx["ids"]["base"]: ["merge_holder_changed"]}

    proof.unlink()
    assert _purge_reasons(fx, result) == {fx["ids"]["base"]: ["merge_proof_missing"]}


def test_a_merge_original_is_proved_again_against_the_keep_it_defers_to_now(tmp_path):
    a, c, e = (_scene(n, 300) for n in ("공통", "기준", "끝"))
    b = _distinct_scene("추가", 300)
    fx = _house(tmp_path, {"base": ("작품 1-9.txt", a + c + e), "donor": ("작품 1-9 다른본.txt", a + b + e)})
    _verdicts(fx, "base", ["donor"])
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", _manifest(
        fx, "base", [(len(a + c), "donor", [[len(a), len(a + b)]])])), fx["private"])
    result = _adopt(fx, report, tmp_path)
    assert _purge_reasons(fx, result) == {fx["ids"]["base"]: [], fx["ids"]["donor"]: []}
    # A later keep (the merged copy's own replacement) without the donor's
    # passage: the donor is no longer proved, the base still is.
    later = fx["house"] / "작품 1-9 최신본.txt"
    later.write_text(a + c + e, encoding="utf-8")
    conn = decision_store.connect_state_db(fx["state_db"])
    try:
        later_id = _register(conn, later)
        reason = merge_candidates.MERGE_REASON_PREFIX + report["candidate_sha256"][:16]
        paths = {q["file_id"]: conn.execute("SELECT quarantine_path FROM operations WHERE operation_id = ?",
                                            (q["operation_id"],)).fetchone()[0] for q in result["quarantined"]}
        problems = {fid: merge_candidates.purge_problems(conn, fx["state_db"], reason, file_id=fid,
                                                         quarantine_path=path, keep_file_id=later_id)
                    for fid, path in paths.items()}
    finally:
        conn.close()
    assert problems == {fx["ids"]["base"]: [], fx["ids"]["donor"]: ["merge_not_fully_covered"]}


def test_an_approved_amendment_adds_disposable_spans_the_join_review_missed(tmp_path):
    a, c, e = (_scene(n, 300) for n in ("공통", "기준", "끝"))
    b, note = _distinct_scene("추가", 300), _distinct_scene("후기", 60)
    fx = _house(tmp_path, {"base": ("작품 1-9.txt", a + c + e), "donor": ("작품 1-9 다른본.txt", a + b + note + e)})
    _verdicts(fx, "base", ["donor"])
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", _manifest(
        fx, "base", [(len(a + c), "donor", [[len(a), len(a + b)]])])), fx["private"])
    span = {"file_id": fx["ids"]["donor"], "raw_sha256": fx["shas"]["donor"], "lines": [601, 660],
            "kind": "afterword", "reason": "작가 후기"}
    review = _write(fx["private"] / "review.json", {
        "kind": "merge_join_review", "candidate_sha256": report["candidate_sha256"], "accepted": True,
        "reason": "경계 확인", "disposable_spans": [span]})
    plan = merge_candidates.build_plan(fx["state_db"], report["report_path"], review, temp_dir=fx["temp"])
    plan_path = _write(fx["private"] / "plan.json", plan)
    result = merge_candidates.apply(fx["state_db"], plan_path, report["report_path"], review, house_dir=fx["house"],
                                    temp_dir=fx["temp"], index_path=tmp_path / "index.json",
                                    confirm_count=plan["action_count"], confirm_plan_sha256=plan["plan_sha256"])
    assert len(result["quarantined"]) == 2
    # A proof kept from a join review that did not name the afterword (as
    # the proofs backfilled for merges adopted under the older check).
    proof_path = merge_candidates.proof_dir(fx["state_db"]) / f"{report['candidate_sha256']}.json"
    proof = json.loads(proof_path.read_text(encoding="utf-8"))
    proof_path.write_text(json.dumps({**proof, "disposable_spans": []}, ensure_ascii=False), encoding="utf-8")
    donor = fx["ids"]["donor"]
    assert _purge_reasons(fx, result)[donor] == ["merge_not_fully_covered"]

    listing = merge_candidates.amend_plan(fx["state_db"], report["candidate_sha256"][:16])
    gaps = next(i for i in listing["items"] if i["file_id"] == donor)["gaps"]
    assert [g["lines"] for g in gaps] == [[601, 660]] and not listing["apply_available"]

    request = _write(fx["private"] / "amend.json", {
        "kind": "merge_proof_amendment_request", "candidate_sha256": report["candidate_sha256"],
        "reason": "합류 검토가 빠뜨린 후기", "disposable_spans": [span]})
    amend = merge_candidates.amend_plan(fx["state_db"], report["candidate_sha256"], request)
    assert amend["apply_available"] and amend["action_count"] == 1
    assert next(i for i in amend["items"] if i["file_id"] == donor)["amended_problems"] == []
    amend_path = _write(fx["private"] / "amend-plan.json", amend)
    with pytest.raises(QuarantineReviewError, match="stale"):
        merge_candidates.amend_apply(fx["state_db"], amend_path, request, confirm_count=1,
                                     confirm_plan_sha256="0" * 64)
    applied = merge_candidates.amend_apply(fx["state_db"], amend_path, request, confirm_count=1,
                                           confirm_plan_sha256=amend["plan_sha256"])
    assert donor in applied["proved"]
    assert _purge_reasons(fx, result) == {fx["ids"]["base"]: [], donor: []}
    with pytest.raises(QuarantineReviewError, match="stale"):     # the plan now includes it
        merge_candidates.amend_apply(fx["state_db"], amend_path, request, confirm_count=1,
                                     confirm_plan_sha256=amend["plan_sha256"])

    # An amendment edited after its approval is refused, and purge waits.
    amendment_path = applied["amendment_path"]
    edited = json.loads(open(amendment_path, encoding="utf-8").read())
    edited["disposable_spans"][0]["lines"] = [1, 660]
    open(amendment_path, "w", encoding="utf-8").write(json.dumps(edited, ensure_ascii=False))
    assert _purge_reasons(fx, result)[donor] == ["merge_proof_invalid"]


def test_an_amendment_must_prove_the_originals_it_names_and_only_quarantined_ones(tmp_path):
    a, e = _scene("본편", 300), _scene("본편 뒤", 300)
    foreign = _distinct_scene("다른 작품", 300)
    fx = _house(tmp_path, {"base": ("작품 1-9.txt", a + foreign + e),
                           "holder": ("다른 작품 1-5.txt", _scene("앞", 50) + foreign + _scene("뒤", 50))})
    report = merge_candidates.build(fx["state_db"], _write(fx["private"] / "m.json", _removal_manifest(
        fx, "base", len(a), len(a + foreign), "holder")), fx["private"])
    _adopt(fx, report, tmp_path)
    fx["paths"]["holder"].write_text(_scene("앞", 50), encoding="utf-8")       # holder lost the passage
    request = _write(fx["private"] / "amend.json", {
        "kind": "merge_proof_amendment_request", "candidate_sha256": report["candidate_sha256"],
        "reason": "r", "disposable_spans": [{"file_id": fx["ids"]["base"], "raw_sha256": fx["shas"]["base"],
                                              "lines": [1, 2], "kind": "notice", "reason": "r"}]})
    plan = merge_candidates.amend_plan(fx["state_db"], report["candidate_sha256"], request)
    assert plan["blocked_reasons"] == [f"still_not_proved:{fx['ids']['base']}"]
    assert not plan["apply_available"]
