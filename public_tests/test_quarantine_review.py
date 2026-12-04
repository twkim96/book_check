"""Stage-2 quarantine queue/packet: read-only, SHA-gated classification."""
import hashlib
import json
from pathlib import Path

import pytest

import decision_store
import quarantine_review
from dedup_mutations import _ensure_intake_fingerprint, _file_state, exact_quarantine, user_quarantine


def _register(conn, path, source):
    with decision_store.transaction(conn):
        row = decision_store.reconcile_file_metadata(conn, path, source=source)
    _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
    return row["file_id"]


def _body(seed, lines=400):
    return "".join(
        f"{n}화 {seed} 문장 {n}번째 줄은 서로 다른 내용으로 이어진다 {n * 7919 % 10007}\n"
        for n in range(1, lines + 1)
    )


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _quarantine_fixture(tmp_path):
    """House keep + exact copy + body copy + a keep that was itself replaced."""
    state_db = tmp_path / ".state" / "dedup.sqlite3"
    house, temp = tmp_path / "house", tmp_path / "temp"
    (temp / "trash_bin").mkdir(parents=True)
    house.mkdir()
    base = _body("공통")
    inserted = "".join(f"추가 장면 {n} 고유 문장이 길게 이어지며 다른 사본에는 없다 {n}\n" for n in range(80))
    middle = base.splitlines(keepends=True)
    keep_text = "".join(middle[:200]) + inserted + "".join(middle[200:])
    files = {
        "keep": house / "작품 1-400 완.txt",
        "exact": house / "작품 1-400 완 사본.txt",
        "body": house / "작품 1-400.txt",
        "old_keep": house / "다른 작품 1-400.txt",
        "new_keep": house / "다른 작품 1-400 완.txt",
        "chained": house / "다른 작품 사본.txt",
    }
    files["keep"].write_text(keep_text, encoding="utf-8")
    files["exact"].write_text(keep_text, encoding="utf-8")
    files["body"].write_text(base, encoding="utf-8")
    other = _body("다른")
    files["old_keep"].write_text(other, encoding="utf-8")
    files["new_keep"].write_text(other + "에필로그 추가\n", encoding="utf-8")
    files["chained"].write_text(other.replace("다른", "다른 ", 1), encoding="utf-8")
    conn = decision_store.initialize_state_db(state_db)
    try:
        ids = {name: _register(conn, path, "house") for name, path in files.items()}
        backup = decision_store.backup_state_db(conn, state_db.parent / "before.sqlite3")
        decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
    finally:
        conn.close()
    run_id, _ = decision_store.prepare_actual_run(
        state_db, house, temp, manifest_paths=list(files.values())
    )
    conn = decision_store.connect_state_db(state_db)
    try:
        ops = {}
        ops["exact"] = exact_quarantine(
            conn, source_file_id=ids["exact"], keep_file_id=ids["keep"],
            quarantine_dir=temp / "trash_bin" / "exact_quarantine", run_id=run_id,
        )["operation_id"]
        ops["body"] = user_quarantine(
            conn, source_file_id=ids["body"], keep_file_id=ids["keep"],
            quarantine_dir=temp / "trash_bin" / "ordered_body_duplicates", run_id=run_id,
        )["operation_id"]
        ops["chained"] = user_quarantine(
            conn, source_file_id=ids["chained"], keep_file_id=ids["old_keep"],
            quarantine_dir=temp / "trash_bin" / "ordered_body_duplicates", run_id=run_id,
        )["operation_id"]
        ops["old_keep"] = user_quarantine(
            conn, source_file_id=ids["old_keep"], keep_file_id=ids["new_keep"],
            quarantine_dir=temp / "trash_bin" / "superseded_versions", run_id=run_id,
        )["operation_id"]
        decision_store.finish_actual_run(conn, run_id, success=True)
        paths = {
            name: conn.execute(
                "SELECT canonical_path FROM files WHERE file_id = ?", (file_id,)
            ).fetchone()[0]
            for name, file_id in ids.items()
        }
    finally:
        conn.close()
    return state_db, ids, ops, paths, inserted


def _items(report):
    return {item["operation_id"]: item for item in report["items"]}


def _tree_state(root):
    # A WAL reader only updates read marks in ``-shm`` (shared memory); the
    # DB file, ``-wal`` and every book file must stay byte-identical. An empty
    # ``-wal`` holds no writes: a SQLite build that removes it when the last
    # writer closes (not Apple's) has a reader create it again, empty. A
    # write still shows, as frames in ``-wal`` or a changed DB file.
    return {
        str(p): (p.stat().st_size, p.stat().st_mtime_ns, _sha(p))
        for p in sorted(Path(root).rglob("*"))
        if p.is_file() and not p.name.endswith("-shm")
        and not (p.name.endswith("-wal") and p.stat().st_size == 0)
    }


def test_queue_is_read_only_and_classifies_before_ai_read(tmp_path):
    state_db, ids, ops, paths, _ = _quarantine_fixture(tmp_path)
    before = _tree_state(tmp_path)

    report = quarantine_review.queue_report(state_db)
    again = quarantine_review.queue_report(state_db)

    assert _tree_state(tmp_path) == before
    assert report["read_only"] is True
    assert report["target_count"] == 4
    assert report["inventory_sha256"] == again["inventory_sha256"]
    items = _items(report)
    # Raw-identical copy whose keep is active: no AI read needed.
    assert items[ops["exact"]]["category"] == "auto_clear"
    inventory = {row["operation_id"]: row for row in report["inventory"]}
    assert inventory[ops["exact"]]["discard_raw_sha256"] == _sha(paths["exact"])
    assert inventory[ops["exact"]]["current_keep_raw_sha256"] == _sha(paths["keep"])
    # Body quarantine without bidirectional/copy-selection evidence.
    body = items[ops["body"]]
    assert body["category"] == "needs_ai"
    assert "evidence_missing" in body["reasons"]
    # The keep was itself quarantined: lineage resolves to the active file.
    chained = items[ops["chained"]]
    assert chained["current_keep"]["file_id"] == ids["new_keep"]
    assert chained["lineage_depth"] == 1
    assert chained["lineage"][0]["via_operation_id"] == ops["old_keep"]
    assert "lineage_depth" in chained["reasons"]
    assert set(chained["same_keep_operation_ids"]) == {ops["old_keep"]}


def test_queue_refuses_writes_and_blocks_changed_bytes(tmp_path):
    state_db, ids, ops, paths, _ = _quarantine_fixture(tmp_path)
    conn = quarantine_review.open_readonly(state_db)
    try:
        with pytest.raises(Exception):
            conn.execute("CREATE TEMP TABLE probe(x)")
        with pytest.raises(Exception):
            conn.execute("UPDATE settings SET value = value")
    finally:
        conn.close()

    Path(paths["exact"]).write_text("바뀐 내용", encoding="utf-8")
    Path(paths["new_keep"]).write_text("keep도 바뀜", encoding="utf-8")
    items = _items(quarantine_review.queue_report(state_db))

    assert items[ops["exact"]]["category"] == "blocked"
    assert {"discard_identity_changed", "discard_sha_changed"} & set(items[ops["exact"]]["reasons"])
    assert items[ops["chained"]]["category"] == "blocked"
    assert items[ops["old_keep"]]["category"] == "blocked"


def test_queue_device_only_drift_is_an_execution_note_not_a_block(tmp_path):
    state_db, ids, ops, paths, _ = _quarantine_fixture(tmp_path)
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            conn.execute("UPDATE files SET dev = dev + 2 WHERE file_id = ?", (ids["exact"],))
    finally:
        conn.close()

    hashed = _items(quarantine_review.queue_report(state_db))[ops["exact"]]
    unhashed = _items(quarantine_review.queue_report(state_db, hash_files=False))[ops["exact"]]

    assert hashed["category"] == "auto_clear"
    # The managed purge/restore custody check accepts an inactive
    # quarantine's device-only drift; only an active keep must be rebound.
    assert hashed["execution_notes"] == []
    # Without a SHA proof a device change cannot be told from replacement.
    assert unhashed["category"] == "blocked"
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            conn.execute("UPDATE files SET dev = dev + 2 WHERE file_id = ?", (ids["keep"],))
    finally:
        conn.close()
    assert _items(quarantine_review.queue_report(state_db))[ops["exact"]]["execution_notes"] == ["keep_device_drift"]


def test_recorded_bidirectional_copy_selection_auto_clears_and_holds_stay(tmp_path):
    state_db, ids, ops, paths, _ = _quarantine_fixture(tmp_path)
    conn = decision_store.connect_state_db(state_db)
    try:
        body = conn.execute("SELECT * FROM operations WHERE operation_id = ?", (ops["body"],)).fetchone()
        keep_fp = conn.execute(
            "SELECT raw_sha256 FROM fingerprints WHERE fingerprint_id = ?",
            (body["expected_keep_fingerprint_id"],),
        ).fetchone()[0]
        evidence = {
            "left_raw_sha256": body["source_sha256"], "right_raw_sha256": keep_fp,
            "copy_selection": {
                "version": "copy-selection-v2", "action": "policy_default", "preferred_side": None,
                "left_to_right": {"coverage_ppm": 990_000, "max_unmatched_chars": 10},
                "right_to_left": {"coverage_ppm": 960_000, "max_unmatched_chars": 900},
                "gaps": [],
            },
        }
        with decision_store.transaction(conn):
            conn.execute(
                "INSERT INTO review_items(candidate_file_id, reference_file_id, left_fingerprint_id, "
                "right_fingerprint_id, classification, state, evidence_json) VALUES (?,?,?,?,?,?,?)",
                (ids["body"], ids["keep"], body["expected_fingerprint_id"],
                 body["expected_keep_fingerprint_id"], "ordered_body_match", "superseded",
                 json.dumps(evidence)),
            )
    finally:
        conn.close()
    stale = _items(quarantine_review.queue_report(state_db))[ops["body"]]
    assert stale["category"] == "needs_ai"
    assert "copy_selection_policy_changed" in stale["reasons"]

    from copy_selection import COPY_SELECTION_VERSION

    evidence["copy_selection"]["version"] = COPY_SELECTION_VERSION
    with decision_store.connect_state_db(state_db) as conn:
        with decision_store.transaction(conn):
            conn.execute("UPDATE review_items SET evidence_json = ? WHERE candidate_file_id = ?",
                         (json.dumps(evidence), ids["body"]))
    assert _items(quarantine_review.queue_report(state_db))[ops["body"]]["category"] == "auto_clear"

    # Discard-preferring selection or an AI hold folder never auto-clears.
    conn = decision_store.connect_state_db(state_db)
    try:
        evidence["copy_selection"]["action"] = "prefer_copy"
        evidence["copy_selection"]["preferred_side"] = "left"
        with decision_store.transaction(conn):
            conn.execute("UPDATE review_items SET evidence_json = ?", (json.dumps(evidence),))
    finally:
        conn.close()
    item = _items(quarantine_review.queue_report(state_db))[ops["body"]]
    assert item["category"] == "needs_ai"
    assert "copy_selection_prefers_discard" in item["reasons"]


def test_packet_maps_computed_gaps_back_to_raw_lines(tmp_path):
    state_db, ids, ops, paths, inserted = _quarantine_fixture(tmp_path)
    before = _tree_state(tmp_path)

    result = quarantine_review.packet(state_db, ops["body"], compute_copy_selection=True)

    assert _tree_state(tmp_path) == before
    assert result["read_only"] is True
    reading = result["reading"]
    assert reading["gap_source"] == "computed"
    keep_gaps = [g for g in reading["gap_excerpts"] if g.get("role") == "keep"]
    assert keep_gaps, reading
    assert all(g["content_sha256_verified"] for g in keep_gaps if "content_sha256_verified" in g)
    first_inserted = inserted.splitlines()[0]
    assert any(first_inserted in g["text"] for g in keep_gaps)
    assert keep_gaps[0]["raw_lines"][0] <= 201 <= keep_gaps[0]["raw_lines"][1]
    assert keep_gaps[0]["chapter_before"]["line"] <= 201
    # Copy selection run on current bytes: the keep holds the only extra passage.
    assert result["computed_evidence"]["preferred_role"] in (None, "keep")


def test_packet_rejects_non_quarantine_operation(tmp_path):
    state_db, *_ = _quarantine_fixture(tmp_path)
    with pytest.raises(quarantine_review.QuarantineReviewError):
        quarantine_review.packet(state_db, 999_999)


def test_cli_queue_summary_and_no_overwrite(tmp_path, capsys):
    state_db, *_ = _quarantine_fixture(tmp_path)
    out = tmp_path / "queue.json"
    assert quarantine_review.main(["--db", str(state_db), "queue", "--summary", "--output", str(out)]) == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert "items" not in payload and payload["target_count"] == 4
    with pytest.raises(FileExistsError):
        quarantine_review.main(["--db", str(state_db), "queue", "--output", str(out)])


def _review_row(payload, *, candidate="D", reference="K", fps=(None, None)):
    return {"review_id": 1, "state": "superseded", "classification": "ordered_body_match",
            "candidate_file_id": candidate, "reference_file_id": reference,
            "left_fingerprint_id": fps[0], "right_fingerprint_id": fps[1],
            "evidence_json": json.dumps(payload)}


PAIR = dict(discard_file_id="D", discard_fp_id=11, discard_raw="d" * 64,
            keep_file_id="K", keep_fp_id=22, keep_raw="k" * 64, target="recorded_keep")


def test_revalidated_proof_is_oriented_by_its_own_pair():
    # Written when K was discarded against D; the current operation discards D.
    proof = {"version": "copy-selection-v2", "action": "prefer_copy", "preferred_side": "right",
             "source_file_id": "K", "keep_file_id": "D",
             "source_raw_sha256": "k" * 64, "keep_raw_sha256": "d" * 64,
             "left_to_right": {"coverage_ppm": 990_000}, "right_to_left": {"coverage_ppm": 600_000},
             "gaps": [{"side": "right", "normalized_range": [0, 10]}]}
    [summary] = quarantine_review.pair_candidates(
        [_review_row({"copy_selection_revalidated": proof})], [], **PAIR)
    assert summary["forward_coverage"]["coverage_ppm"] == 600_000   # D -> K
    assert summary["reverse_coverage"]["coverage_ppm"] == 990_000
    assert summary["preferred_role"] == "discard"
    assert summary["gaps"][0]["role"] == "discard"
    assert "copy_selection_prefers_discard" in quarantine_review._evidence_reasons(summary)
    # A proof for other bytes is ignored entirely.
    other = {**proof, "source_raw_sha256": "x" * 64}
    assert quarantine_review.pair_candidates(
        [_review_row({"copy_selection_revalidated": other})], [], **PAIR) == []


def test_stale_or_unbound_records_never_auto_clear():
    equal = {"left_normalized_sha256": "n" * 64, "right_normalized_sha256": "n" * 64}
    # Recorded for older bytes: dropped.
    stale = {**equal, "left_raw_sha256": "o" * 64, "right_raw_sha256": "k" * 64}
    assert quarantine_review.pair_candidates([_review_row(stale)], [], **PAIR) == []
    # No SHAs and other fingerprints: kept but unverified, even if normalized-equal.
    [unbound] = quarantine_review.pair_candidates([_review_row(equal, fps=(5, 6))], [], **PAIR)
    assert "evidence_side_unverified" in quarantine_review._evidence_reasons(unbound)
    # Bound by the operation's own fingerprints: verified.
    [bound] = quarantine_review.pair_candidates([_review_row(equal, fps=(11, 22))], [], **PAIR)
    assert quarantine_review._evidence_reasons(bound) == []


def test_diagnostic_or_gap_failing_coverage_is_not_identity():
    both = {"left_raw_sha256": "d" * 64, "right_raw_sha256": "k" * 64}
    diagnostic = {**both, "copy_selection_diagnostic": {
        "version": "copy-selection-v2", "action": "policy_default", "status": "compared",
        "left_to_right": {"coverage_ppm": 990_000}, "right_to_left": {"coverage_ppm": 990_000}}}
    [summary] = quarantine_review.pair_candidates([_review_row(diagnostic)], [], **PAIR)
    assert "copy_selection_diagnostic_only" in quarantine_review._evidence_reasons(summary)
    gap = {"coverage_ppm": 960_000, "source_chars": 200_000, "max_unmatched_chars": 8_000}
    wide_gap = {**both, "copy_selection": {
        "version": "copy-selection-v2", "action": "policy_default", "status": "compared",
        "left_to_right": gap, "right_to_left": gap}}
    [summary] = quarantine_review.pair_candidates([_review_row(wide_gap)], [], **PAIR)
    assert "one_direction_evidence" in quarantine_review._evidence_reasons(summary) or \
        "coverage_missing" in quarantine_review._evidence_reasons(summary)
    uncompared = {**both, "copy_selection": {
        "version": "copy-selection-v2", "action": "policy_default", "status": "character_refinement_only",
        "left_to_right": {"coverage_ppm": 990_000}, "right_to_left": {"coverage_ppm": 990_000}}}
    [summary] = quarantine_review.pair_candidates([_review_row(uncompared)], [], **PAIR)
    assert "copy_selection_uncompared" in quarantine_review._evidence_reasons(summary)


def test_packet_for_a_moved_lineage_compares_against_the_current_keep(tmp_path):
    state_db, ids, ops, paths, _ = _quarantine_fixture(tmp_path)
    result = quarantine_review.packet(state_db, ops["chained"], compute_copy_selection=True)
    assert result["item"]["lineage_depth"] == 1
    assert result["reading"]["keep"]["path"] == paths["new_keep"]
    assert result["reading"]["gap_source"] in ("computed", None)
    assert result["computed_evidence"]["computed_on_sha256"]["keep"] == _sha(paths["new_keep"])


def test_commit_evidence_keeps_the_pinned_reverse_proof():
    from dataclasses import dataclass
    from types import SimpleNamespace

    import dedup_mutations

    @dataclass
    class Coverage:
        coverage_ppm: int
        max_unmatched_chars: int
        source_chars: int
        target_chars: int

    copy = {
        "version": "copy-selection-v2", "action": "prefer_left", "preferred_side": "right",
        "left_to_right": {"coverage_ppm": 990_000, "max_unmatched_chars": 10, "source_chars": 20_000},
        # The fragment estimate in reverse is weak ...
        "right_to_left": {"coverage_ppm": 500_000, "max_unmatched_chars": 9_000, "source_chars": 20_000},
    }
    proof = SimpleNamespace(
        copy_selection=copy, coverage=Coverage(990_000, 10, 20_000, 20_000),
        source_normalized_sha256="a" * 64, target_normalized_sha256="b" * 64,
    )
    # ... but the pinned reverse ordered-body proof the gate checked is strong.
    reverse = SimpleNamespace(coverage=Coverage(985_000, 20, 20_000, 20_000))
    summary = dedup_mutations._ordered_body_commit_evidence(
        proof, reverse, classification="near_identical", coordinate_mode="same_coordinates",
    )
    assert summary["reverse_coverage"]["coverage_ppm"] == 985_000


def test_packet_recomputes_recorded_gaps_after_keep_refingerprint(tmp_path):
    state_db, ids, ops, paths, _ = _quarantine_fixture(tmp_path)
    conn = decision_store.connect_state_db(state_db)
    try:
        op = conn.execute("SELECT * FROM operations WHERE operation_id = ?", (ops["body"],)).fetchone()
        keep_sha = _sha(paths["keep"])
        evidence = {"left_raw_sha256": op["source_sha256"], "right_raw_sha256": keep_sha,
                    "copy_selection": {"version": "copy-selection-v2", "gaps": [
                        {"side": "right", "normalized_range": [0, 10]}]}}
        with decision_store.transaction(conn):
            conn.execute(
                "INSERT INTO review_items(candidate_file_id, reference_file_id, left_fingerprint_id, "
                "right_fingerprint_id, classification, state, evidence_json) VALUES (?,?,?,?,?,?,?)",
                (ids["body"], ids["keep"], op["expected_fingerprint_id"],
                 op["expected_keep_fingerprint_id"], "ordered_body_match", "superseded", json.dumps(evidence)))
        original = quarantine_review.packet(state_db, ops["body"])
        assert original["reading"]["gap_source"] == "recorded"
        assert original["reading"]["gap_excerpts"]
        Path(paths["keep"]).write_text(_body("공통") + "새로운 장면\n" * 100, encoding="utf-8")
        _register(conn, Path(paths["keep"]), "house")
    finally:
        conn.close()

    result = quarantine_review.packet(state_db, ops["body"], compute_copy_selection=True)
    assert result["item"]["lineage_depth"] == 0
    assert "keep_changed_since_quarantine" in result["item"]["reasons"]
    assert result["item"]["evidence"]["gaps"]
    assert result["reading"]["gap_source"] == "computed"
    assert result["computed_evidence"]["computed_on_sha256"]["keep"] == _sha(paths["keep"])
    without_compute = quarantine_review.packet(state_db, ops["body"])
    assert without_compute["reading"]["gap_excerpts"] == []
    assert "recorded_gaps_skipped" in without_compute["reading"]


def test_computed_evidence_skips_a_copy_fingerprinted_with_escaped_broken_bytes(tmp_path):
    # A fingerprint of a lightly damaged text records ``lossless:<codec>``;
    # the in-memory recomputation cannot read it and must not stop the queue.
    damaged, keep = tmp_path / "d.txt", tmp_path / "k.txt"
    damaged.write_bytes(_body("본문").encode("cp949") + b"\xff\n")
    keep.write_text(_body("본문"), encoding="utf-8")
    assert quarantine_review._compute_copy_evidence(
        {"path": str(damaged), "encoding": "lossless:cp949", "hashed": True},
        {"path": str(keep), "encoding": "utf-8", "hashed": True}) is None
