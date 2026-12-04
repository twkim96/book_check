import codecs
import json
import os

import pytest

import decision_store
import review_evidence
from dedup_mutations import _ensure_intake_fingerprint, _file_state


def _info(name, *, source="house", protected=False, representative=False, variant_id=None, file_id=None):
    return {"file_id": file_id or f"id-{name}", "name": name, "path": f"/x/{name}", "source": source,
            "size": 1000, "raw_sha256": "0" * 64, "assignment_state": None, "protected": protected,
            "representative": representative, "variant_id": variant_id}


def _only(chars, blocks=0, block_chars=0):
    return {"runs": 1 if chars else 0, "chars": chars, "blocks": blocks, "block_chars": block_chars,
            "scattered_chars": chars - block_chars, "longest": []}


def _row(rid, left_in, right_in, left_only, right_only, lossy=()):
    return {"review_id": rid, "classification": "c", "sha_matches_gather": True, "lossy_decode": list(lossy),
            "left_chars": 10_000, "right_chars": 10_000, "left_in_right": left_in, "right_in_left": right_in,
            "left_only": left_only, "right_only": right_only, "equal": False, "damage": {}}


def _triage(item_sides, row):
    rid = row["review_id"]
    items = {"items": [{"review_id": rid, "classification": "c", **item_sides}]}
    return review_evidence.triage(items, {"pairs": [row]})["pairs"][0]


def test_a_side_with_only_scattered_revisions_is_the_discard_candidate():
    pair = _triage({"left": _info("a.txt"), "right": _info("b.txt")},
                   _row(1, 0.97, 0.80, _only(300), _only(4000, blocks=2, block_chars=3500)))
    assert pair["class"] == "discard_candidate" and pair["discard"] == "left" and pair["keep"] == "right"


def test_blocks_both_ways_need_a_merge_and_a_protected_side_is_never_proposed():
    merge = _triage({"left": _info("a.txt"), "right": _info("b.txt")},
                    _row(2, 0.90, 0.90, _only(900, 1, 900), _only(800, 1, 800)))
    assert merge["class"] == "merge_candidate" and "discard" not in merge
    guarded = _triage({"left": _info("a.txt", representative=True), "right": _info("b.txt")},
                      _row(3, 0.99, 0.70, _only(50), _only(5000, 3, 4000)))
    assert guarded["class"] == "guarded" and "discard" not in guarded


def test_the_lossy_side_goes_when_both_could_and_a_lossy_keep_is_flagged():
    both = _triage({"left": _info("a.txt"), "right": _info("b.txt")},
                   _row(4, 0.99, 0.99, _only(10), _only(400), lossy=["right"]))
    assert both["discard"] == "right"
    lossy_keep = _triage({"left": _info("a.txt"), "right": _info("b.txt")},
                         _row(5, 0.99, 0.60, _only(10), _only(9000, 4, 8000), lossy=["right"]))
    assert lossy_keep["class"] == "keep_would_be_lossy"


def test_formats_epub_low_overlap_and_unread_pairs_are_set_apart():
    assert _triage({"left": _info("a.txt"), "right": _info("a.epub")},
                   _row(6, 0.99, 0.99, _only(0), _only(0)))["class"] == "format_differs"
    assert _triage({"left": _info("a.epub"), "right": _info("b.epub")},
                   _row(7, 0.99, 0.99, _only(0), _only(0)))["class"] == "epub"
    assert _triage({"left": _info("a.txt"), "right": _info("b.txt")},
                   _row(8, 0.05, 0.02, _only(9000, 3, 9000), _only(9000, 3, 9000)))["class"] == "low_overlap"
    assert _triage({"left": _info("a.txt"), "right": _info("b.txt")},
                   _row(9, 0.05, 0.02, _only(9000, 3, 9000), _only(400)))["class"] == "low_overlap"
    # Two works in one file: blocks both ways, but neither side half shared.
    assert _triage({"left": _info("a.txt"), "right": _info("b.txt")},
                   _row(12, 0.24, 0.23, _only(9000, 4, 9000), _only(9000, 2, 9000)))["class"] == "partial_overlap"
    unread = review_evidence.triage({"items": [{"review_id": 10, "classification": "c",
                                                "left": _info("a.txt"), "right": _info("b.txt")}]},
                                    {"pairs": [{"review_id": 10, "error": "ValueError: x"}]})
    assert unread["pairs"][0]["class"] == "read_error"


def test_a_kept_file_still_in_the_queue_is_accepted_first():
    pair = _triage({"left": _info("a.txt"), "right": _info("b.txt", source="queue")},
                   _row(11, 0.99, 0.70, _only(20), _only(6000, 2, 5000)))
    assert pair["class"] == "keep_not_in_house" and pair["keep"] == "right"


def test_coverage_counts_one_side_blocks_and_where_a_lossy_file_is_damaged(tmp_path):
    shared = "".join(f"공통 문장 {n}번은 양쪽에 모두 있는 본문이다. " for n in range(60))
    block = "".join(f"왼쪽에만 있는 긴 장면의 {n}번째 문장이 이어진다. " for n in range(40))
    left, right = tmp_path / "l.txt", tmp_path / "r.txt"
    left.write_text(shared + block, encoding="utf-8")
    right.write_bytes((shared + "끝.").encode("utf-8") + b"\xff\xfe broken")
    row = review_evidence.compare_pair(left, right)
    assert row["left_only"]["blocks"] == 1 and row["left_only"]["block_chars"] >= review_evidence.BLOCK_CHARS
    assert row["right_only"]["blocks"] == 0
    assert row["lossy_decode"] == ["right"] and row["damage"]["right"]["replacement_chars"] >= 1


def test_a_scene_of_short_lines_is_one_side_text_not_dropped_from_the_evidence(tmp_path):
    # Pro C3: 200 distinct short lines (each under the sentence floor) were
    # dropped from the comparison, so 1,890 unique chars showed as 0.
    shared = "".join(f"공통 문장 {n}번은 양쪽에 모두 있는 본문이다. " for n in range(60))
    short = "".join(f"\"대답{n}.\" 네. " for n in range(200))
    left, right = tmp_path / "l.txt", tmp_path / "r.txt"
    left.write_text(shared + short + shared[:40], encoding="utf-8")
    right.write_text(shared + "네. " + shared[:40], encoding="utf-8")
    row = review_evidence.compare_pair(left, right)
    only = row["left_only"]
    assert only["blocks"] == 1 and only["block_chars"] >= review_evidence.BLOCK_CHARS
    assert only["short_chars"] == only["chars"] and row["left_in_right"] < 0.85
    items = {"items": [{"review_id": 1, "classification": "c", "left": _info("l.txt"), "right": _info("r.txt")}]}
    row.update({"review_id": 1, "classification": "c", "sha_matches_gather": True})
    assert review_evidence.triage(items, {"pairs": [row]})["pairs"][0].get("discard") != "left"


def test_a_utf16_file_with_a_stray_byte_is_read_as_utf16(tmp_path):
    body = "같은 본문의 첫 문장이 여기에 있다. 두 번째 문장도 그대로 이어진다. " * 30
    path = tmp_path / "u.txt"
    path.write_bytes(codecs.BOM_UTF16_LE + body.encode("utf-16-le") + b"\x00")
    lossy = set()
    text, _sha = review_evidence.normalized_text(path, lossy)
    assert lossy == {str(path)} and text.count("\ufffd") <= 1 and "두번째문장도그대로" in text


def test_draft_batch_maps_sides_to_file_ids_and_refuses_unclear_decisions():
    items = {"items": [{"review_id": 1, "left": _info("a.txt"), "right": _info("b.txt")}]}
    batch = review_evidence.draft_batch(items, {"decisions": [
        {"review_id": 1, "action": "discard", "discard": "right", "reason": "교정 차이뿐"}]})
    assert batch == {"kind": "open_review_batch", "entries": [
        {"review_id": 1, "action": "discard", "reason": "교정 차이뿐", "file_id": "id-b.txt"}]}
    batch = review_evidence.draft_batch(items, {"decisions": [
        {"review_id": 1, "action": "extract", "extract": "left", "start": 10, "end": 90, "name": "x.txt",
         "reason": "다른 작품"}]})
    assert batch["entries"] == [{"review_id": 1, "action": "extract", "reason": "다른 작품", "file_id": "id-a.txt",
                                 "start": 10, "end": 90, "name": "x.txt"}]
    for bad in ({"review_id": 1, "action": "extract", "extract": "left", "start": 1, "reason": "x"},
                {"review_id": 1, "action": "discard", "discard": "b", "reason": "x"},
                {"review_id": 1, "action": "discard", "discard": "left", "reason": ""},
                {"review_id": 2, "action": "decide", "verdict": "distinct_work", "reason": "x"},
                {"review_id": 1, "action": "decide", "reason": "x"}):
        with pytest.raises(ValueError):
            review_evidence.draft_batch(items, {"decisions": [bad]})


def _register(conn, path):
    with decision_store.transaction(conn):
        row = decision_store.reconcile_file_metadata(conn, path, source="house")
    _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
    return row["file_id"]


_TEMPLATES = {
    "시작": "{n}. 새벽 안개가 마을 어귀를 덮었고 {k}번 우물가에 사람들이 모였다.\n",
    "중반": "산길 {k}리 지점에서 나그네가 {n}번째로 짐을 고쳐 멨다.\n",
    "누락": "누락 장면 {n}번째: 항구의 등불 {k}개가 차례로 꺼졌다.\n",
    "결말": "마지막 편지 {n}장에는 {k}년 뒤의 약속이 적혀 있었다.\n",
}


def _scene(seed, lines):
    """Passages that share no line template, so none reads as a revision of another."""
    return "".join(_TEMPLATES[seed].format(n=n, k=n * 7919 % 10007) for n in range(lines))


def test_merge_trial_and_joins_on_copies_that_each_lack_a_scene(tmp_path):
    import merge_candidates

    house = tmp_path / "house"
    house.mkdir()
    p1, p2, p3, p4 = (_scene(name, 120) for name in ("시작", "중반", "누락", "결말"))
    (house / "a.txt").write_text(p1 + p2 + p4, encoding="utf-8")
    (house / "b.txt").write_text(p1 + p3 + p4, encoding="utf-8")
    state_db = tmp_path / ".state" / "dedup.sqlite3"
    conn = decision_store.initialize_state_db(state_db)
    try:
        ids = {name: _register(conn, house / name) for name in ("a.txt", "b.txt")}
    finally:
        conn.close()
    items = {"items": [{"review_id": 7, "left": _info("a.txt", file_id=ids["a.txt"]),
                        "right": _info("b.txt", file_id=ids["b.txt"])}]}
    trial = review_evidence.merge_trial(state_db, items, [7])
    assert trial["counts"] == {"mergeable": 1}, trial["pairs"]
    pair = trial["pairs"][0]
    assert all(d["both_covered"] for d in pair["directions"].values())

    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    os.chmod(private, 0o700)
    manifest = merge_candidates.suggest(state_db, ids["a.txt"], ids["b.txt"])
    manifest_path = private / "m.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    report = merge_candidates.build(state_db, manifest_path, private)
    joins = review_evidence.merge_joins(state_db, report["report_path"])
    (join,) = joins["joins"]
    # Each copy has its own middle scene: the missing one goes after the
    # base's, so only the ending that follows it matches the donor's.
    assert join["seamless_before"] is False and join["seamless_after"] is True
    assert join["donor_before"][-1].startswith("1") and join["base_before"][-1].startswith("산길")
    assert join["block_head"][0].startswith("누락 장면 0번째") and join["urls"] == 0


def test_merge_gaps_lists_the_lines_a_merge_left_out_and_waives_named_spans(tmp_path):
    import hashlib
    import merge_candidates

    house = tmp_path / "house"
    house.mkdir()
    p1, p2, p3, p4 = (_scene(name, 120) for name in ("시작", "중반", "누락", "결말"))
    half = "".join(p3.splitlines(keepends=True)[:60])
    (house / "a.txt").write_text(p1 + p2 + p4, encoding="utf-8")
    (house / "b.txt").write_text(p1 + p3 + p4, encoding="utf-8")
    state_db = tmp_path / ".state" / "dedup.sqlite3"
    conn = decision_store.initialize_state_db(state_db)
    try:
        ids = {name: _register(conn, house / name) for name in ("a.txt", "b.txt")}
    finally:
        conn.close()
    shas = {name: hashlib.sha256((house / name).read_bytes()).hexdigest() for name in ids}
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    os.chmod(private, 0o700)
    manifest = {"kind": "merge_manifest", "base": {"file_id": ids["a.txt"], "raw_sha256": shas["a.txt"]},
                "insertions": [{"insert_at": len(p1 + p2),
                                "donor": {"file_id": ids["b.txt"], "raw_sha256": shas["b.txt"]},
                                "spans": [[len(p1), len(p1 + half)]], "reason": "앞 절반만"}]}
    (private / "m.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    report = merge_candidates.build(state_db, private / "m.json", private)

    gaps = {s["file_id"]: s for s in review_evidence.merge_gaps(state_db, report["report_path"])["sources"]}
    first = len(p1.splitlines()) + 61                      # the donor's second half of the scene
    assert gaps[ids["a.txt"]]["ranges"] == []
    (gap,) = gaps[ids["b.txt"]]["ranges"]
    assert gap["lines"] == [first, first + 59]
    assert gap["chars"] == gaps[ids["b.txt"]]["coverage"]["missing_chars"]
    assert gap["found_elsewhere"] == 0.0                   # really left out, not moved
    assert gap["before"][-1] == p3.splitlines()[59] and gap["after"][0] == p4.splitlines()[0]

    def gaps_with(kind, name):
        review = private / name
        review.write_text(json.dumps({
            "kind": "merge_join_review", "candidate_sha256": report["candidate_sha256"], "accepted": True,
            "reason": "r", "disposable_spans": [{"file_id": ids["b.txt"], "raw_sha256": shas["b.txt"],
                                                  "lines": gap["lines"], "kind": kind, "reason": "r"}]},
            ensure_ascii=False), encoding="utf-8")
        return {s["file_id"]: s for s in review_evidence.merge_gaps(state_db, report["report_path"], review)["sources"]}

    # A named afterword is waived; text called a duplicate that the merge
    # does not hold is still missing (the claim is checked, not trusted).
    assert all(source["ranges"] == [] for source in gaps_with("afterword", "r1.json").values())
    assert gaps_with("duplicate", "r2.json")[ids["b.txt"]]["ranges"][0]["lines"] == gap["lines"]
