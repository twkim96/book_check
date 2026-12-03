import json
from pathlib import Path

import decision_store
from dedup_mutations import _ensure_intake_fingerprint, _file_state
from library_explorer import (
    compare_files,
    file_detail,
    file_destination_candidates,
    file_listing,
    folder_detail,
    folder_listing,
    quarantine_listing,
)


def _fixture(tmp_path):
    state_db = tmp_path / ".dedup_state" / "dedup_decisions.sqlite3"
    house = tmp_path / "house"
    temp = tmp_path / "temp"
    folder = house / "ㄱ" / "검사 작품"
    trash = temp / "trash_bin" / "user_discard_quarantine"
    folder.mkdir(parents=True)
    trash.mkdir(parents=True)
    first = folder / "검사 작품 1권.txt"
    second = folder / "검사 작품 1권 extra.txt"
    first.write_text("동일한 합성 본문", encoding="utf-8")
    second.write_text("동일한 합성 본문", encoding="utf-8")
    (folder / "cover.jpg").write_bytes(b"cover")
    quarantined = trash / "버린 판본.txt"
    quarantined.write_text("격리 본문", encoding="utf-8")
    untracked = trash / "이력 없는 격리.epub"
    untracked.write_bytes(b"untracked")

    conn = decision_store.initialize_state_db(state_db)
    try:
        ids = []
        for path in (first, second):
            with decision_store.transaction(conn):
                row = decision_store.reconcile_file_metadata(conn, path, source="house")
            ids.append(row["file_id"])
            _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
        with decision_store.transaction(conn):
            qrow = decision_store.reconcile_file_metadata(
                conn, quarantined, source="quarantine"
            )
        _ensure_intake_fingerprint(conn, _file_state(conn, qrow["file_id"]))
        with decision_store.transaction(conn):
            conn.execute(
                "UPDATE files SET active = 0 WHERE file_id = ?", (qrow["file_id"],)
            )
            left_fp = conn.execute(
                "SELECT current_fingerprint_id FROM files WHERE file_id = ?", (ids[0],)
            ).fetchone()[0]
            right_fp = conn.execute(
                "SELECT current_fingerprint_id FROM files WHERE file_id = ?", (ids[1],)
            ).fetchone()[0]
            conn.execute(
                """
                INSERT INTO review_items(
                    candidate_file_id, reference_file_id,
                    left_fingerprint_id, right_fingerprint_id,
                    classification, evidence_json
                ) VALUES (?, ?, ?, ?, 'metadata_only', ?)
                """,
                (ids[0], ids[1], left_fp, right_fp, json.dumps({"fixture": True})),
            )
            qfp = conn.execute(
                "SELECT current_fingerprint_id FROM files WHERE file_id = ?", (qrow["file_id"],)
            ).fetchone()[0]
            conn.execute(
                """
                INSERT INTO operations(
                    run_id, action, source_path, quarantine_path, file_id, keep_file_id,
                    expected_size, expected_mtime_ns, expected_fingerprint_id,
                    expected_keep_fingerprint_id, state
                ) VALUES ('fixture-run', 'user_quarantine', ?, ?, ?, ?, ?, ?, ?, ?, 'committed')
                """,
                (
                    str(house / "ㄱ" / "버린 판본.txt"), str(quarantined),
                    qrow["file_id"], ids[0], quarantined.stat().st_size,
                    quarantined.stat().st_mtime_ns, qfp, left_fp,
                ),
            )
        return state_db, house, temp, ids, folder, quarantined, untracked
    finally:
        conn.close()


def _snapshot(state_db, house, temp):
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        counts = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("files", "fingerprints", "review_items", "decisions", "operations")
        }
        active = [
            tuple(row)
            for row in conn.execute(
                "SELECT file_id, canonical_path, source, active FROM files ORDER BY file_id"
            )
        ]
    finally:
        conn.close()
    tree = sorted(
        (str(path.relative_to(root)), path.stat().st_size)
        for root in (house, temp)
        for path in root.rglob("*")
        if path.is_file()
    )
    return counts, active, tree


def test_destination_candidates_rank_same_core_folder_before_current(tmp_path):
    state_db, house, temp, ids, folder, _, _ = _fixture(tmp_path)
    target = house / "ㄱ" / "검사 작품 전권"
    target.mkdir()
    target_file = target / "검사 작품 2권.txt"
    target_file.write_text("다음 권 합성 본문", encoding="utf-8")
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(conn, target_file, source="house")
            decision_store.upsert_file_analysis(conn, row["file_id"], target_file)
    finally:
        conn.close()
    before = _snapshot(state_db, house, temp)
    listing = file_destination_candidates(
        state_db, house, ids[0], search="", limit=10
    )
    assert listing["source"]["core_title"] == "검사작품"
    assert listing["items"][0]["path"] == str(folder)
    assert listing["items"][0]["current"] is True
    assert listing["items"][1]["path"] == str(target)
    assert "core title 일치" in listing["items"][1]["reasons"]
    searched = file_destination_candidates(
        state_db, house, ids[0], search="전권", limit=10
    )
    assert [item["path"] for item in searched["items"]] == [str(target)]
    assert _snapshot(state_db, house, temp) == before


def test_file_explorer_detail_and_compare_are_readonly(tmp_path):
    state_db, house, temp, ids, *_ = _fixture(tmp_path)
    before = _snapshot(state_db, house, temp)

    listing = file_listing(state_db, search="검사 작품", source="house")
    assert listing["total"] == 2
    assert {item["file_id"] for item in listing["items"]} == set(ids)
    first_listing = next(item for item in listing["items"] if item["file_id"] == ids[0])
    assert first_listing["open_review_count"] == 1
    assert first_listing["open_review_sample_path"].endswith("검사 작품 1권 extra.txt")
    assert first_listing["open_review_sample_classification"] == "metadata_only"
    detail = file_detail(state_db, ids[0])
    assert detail["file"]["core_title"] == "검사작품"
    assert detail["reviews"][0]["evidence"] == {"fixture": True}
    assert detail["reviews"][0]["counterpart_file_id"] == ids[1]
    assert detail["reviews"][0]["counterpart_name"] == "검사 작품 1권 extra.txt"
    assert detail["reviews"][0]["counterpart_core_title"] == "검사작품"
    assert detail["actions"]["quarantine"] is True
    comparison = compare_files(state_db, ids[0], ids[1])
    assert comparison["comparison"]["same_raw_sha256"] is True
    assert comparison["latest_review"]["classification"] == "metadata_only"
    assert comparison["relationship_preview"]["apply_available"] is False

    assert _snapshot(state_db, house, temp) == before


def test_review_filter_excludes_open_edges_to_inactive_files(tmp_path):
    state_db, house, temp, ids, *_ = _fixture(tmp_path)
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            conn.execute(
                "UPDATE files SET active = 0, source = 'quarantine' WHERE file_id = ?",
                (ids[1],),
            )
    finally:
        conn.close()

    listing = file_listing(state_db, source="review")

    assert listing["total"] == 0


def test_compare_disables_actions_for_retired_title_history(tmp_path):
    state_db, house, _, ids, *_ = _fixture(tmp_path)
    conn = decision_store.connect_state_db(state_db)
    try:
        retired_path = decision_store.retired_canonical_path(
            conn,
            ids[1],
            house / "ㄱ" / "검사 작품" / "검사 작품 1권 extra.txt",
        )
        with decision_store.transaction(conn):
            conn.execute(
                "UPDATE files SET canonical_path = ?, active = 0 WHERE file_id = ?",
                (retired_path, ids[1]),
            )
    finally:
        conn.close()

    comparison = compare_files(state_db, ids[0], ids[1])

    assert comparison["right"]["retired_virtual_path"] is True
    assert comparison["actions"]["left"]["quarantine"] is True
    assert comparison["actions"]["right"]["quarantine"] is False
    assert comparison["actions"]["right"]["title_correction"] is False
    assert comparison["actions"]["pair_available"] is False


def test_folder_explorer_distinguishes_registered_and_auxiliary_files(tmp_path):
    state_db, house, temp, _, folder, *_ = _fixture(tmp_path)
    before = _snapshot(state_db, house, temp)

    listing = folder_listing(state_db, house, search="검사 작품")
    assert listing["total"] == 1
    assert listing["items"][0]["file_count"] == 2
    assert listing["items"][0]["core_title_count"] == len(listing["items"][0]["core_titles"]) >= 1
    detail = folder_detail(state_db, house, str(folder))
    assert detail["registered_count"] == 2
    assert detail["unregistered_count"] == 1
    cover = next(item for item in detail["entries"] if item["name"] == "cover.jpg")
    assert cover["registered"] is False
    assert detail["actions"]["move"] is False

    assert _snapshot(state_db, house, temp) == before


def test_folder_listing_sends_a_few_core_titles_with_the_total(tmp_path, monkeypatch):
    import library_explorer

    titles = [f"작품{index:02d}" for index in range(12)]
    folder = {
        "path": str(tmp_path / "root"), "name": "root", "relative_path": "root",
        "file_count": 12, "total_size": 1, "core_titles": titles, "work_bucket_ids": [],
        "variant_ids": [], "sample_files": [], "mixed_core": True, "mixed_work": False,
        "depth": 1, "managed_folder_id": None, "managed_work_title": None,
    }
    monkeypatch.setattr(library_explorer, "_folder_snapshot", lambda *_: [folder])

    [item] = library_explorer.folder_listing(tmp_path / "db", tmp_path)["items"]
    assert item["core_titles"] == titles[:3]
    assert item["core_title_count"] == 12
    # Search still sees every title, and the cached snapshot is not trimmed.
    assert library_explorer.folder_listing(tmp_path / "db", tmp_path, search="작품11")["total"] == 1
    assert folder["core_titles"] == titles


def test_quarantine_explorer_shows_tracked_and_untracked_bytes(tmp_path):
    state_db, house, temp, _, _, quarantined, untracked = _fixture(tmp_path)
    before = _snapshot(state_db, house, temp)

    listing = quarantine_listing(state_db, temp)
    by_path = {item["path"]: item for item in listing["items"]}
    tracked = by_path[str(quarantined.resolve())]
    assert tracked["tracked"] is True
    assert tracked["physical_state"] == "present"
    assert tracked["source_path"].endswith("버린 판본.txt")
    assert tracked["source_size"] == quarantined.stat().st_size
    assert tracked["keep_size"] == (house / "ㄱ" / "검사 작품" / "검사 작품 1권.txt").stat().st_size
    assert tracked["related_files"][0]["file_id"]
    assert tracked["related_files"][0]["bases"][0] == "keep"
    assert tracked["restore_available"] is True
    assert tracked["purge_available"] is True
    assert by_path[str(untracked.resolve())]["physical_state"] == "untracked"
    assert listing["summary"]["present"] == 1
    assert listing["summary"]["untracked"] == 1

    assert _snapshot(state_db, house, temp) == before


def test_quarantine_explorer_lists_actionable_quarantine_before_review_queue(tmp_path):
    state_db, _, temp, _, _, quarantined, _ = _fixture(tmp_path)
    warning = temp / "trash_bin" / "warning" / "최신 검토 큐.txt"
    warning.parent.mkdir(parents=True)
    warning.write_text("검토 큐 본문", encoding="utf-8")
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(conn, warning, source="queue")
        fingerprint = _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
        with decision_store.transaction(conn):
            conn.execute(
                """
                INSERT INTO operations(
                    run_id, action, source_path, dest_path, file_id, state,
                    expected_size, expected_mtime_ns, expected_fingerprint_id,
                    created_at, updated_at
                ) VALUES ('newer-review-run', 'warning_move', ?, ?, ?, 'committed', ?, ?, ?,
                          '2099-01-01 00:00:00', '2099-01-01 00:00:00')
                """,
                (
                    str(temp / "최신 검토 큐.txt"), str(warning), row["file_id"],
                    warning.stat().st_size, warning.stat().st_mtime_ns,
                    fingerprint["current_fingerprint_id"],
                ),
            )
    finally:
        conn.close()

    listing = quarantine_listing(state_db, temp)

    assert listing["items"][0]["path"] == str(quarantined.resolve())
    assert listing["items"][0]["purge_available"] is True
    queued = next(item for item in listing["items"] if item["path"] == str(warning.resolve()))
    assert queued["purge_available"] is False


def test_quarantine_explorer_hides_resolved_operation_paths_from_missing(tmp_path):
    state_db, _, temp, ids, _, quarantined, untracked = _fixture(tmp_path)
    conn = decision_store.connect_state_db(state_db)
    try:
        quarantine = conn.execute(
            "SELECT operation_id, file_id, expected_size, expected_mtime_ns, "
            "expected_fingerprint_id FROM operations "
            "WHERE action = 'user_quarantine' ORDER BY operation_id DESC LIMIT 1"
        ).fetchone()
        active_fingerprint = conn.execute(
            "SELECT current_fingerprint_id FROM files WHERE file_id = ?",
            (ids[0],),
        ).fetchone()[0]
        with decision_store.transaction(conn):
            conn.execute(
                "UPDATE operations SET purged_at = CURRENT_TIMESTAMP "
                "WHERE operation_id = ?",
                (quarantine["operation_id"],),
            )
            conn.execute(
                """
                INSERT INTO operations(
                    run_id, action, source_path, dest_path, file_id,
                    expected_size, expected_mtime_ns, expected_fingerprint_id, state
                ) VALUES (
                    'resolved-queue-history', 'house_review_move', ?, ?, ?, ?, ?, ?,
                    'committed'
                )
                """,
                (
                    str(temp / "옛 입력.txt"), str(quarantined), quarantine["file_id"],
                    quarantine["expected_size"], quarantine["expected_mtime_ns"],
                    quarantine["expected_fingerprint_id"],
                ),
            )
            conn.execute(
                """
                INSERT INTO operations(
                    run_id, action, source_path, dest_path, file_id,
                    expected_size, expected_mtime_ns, expected_fingerprint_id, state
                ) VALUES (
                    'restored-quarantine-history', 'user_quarantine', ?, ?, ?, ?, ?, ?,
                    'committed'
                )
                """,
                (
                    str(temp / "옛 house 위치.txt"),
                    str(temp / "trash_bin" / "user_discard_quarantine" / "복원 완료.txt"),
                    ids[0],
                    quarantine["expected_size"], quarantine["expected_mtime_ns"],
                    active_fingerprint,
                ),
            )
    finally:
        conn.close()
    quarantined.unlink()

    listing = quarantine_listing(state_db, temp)

    assert listing["summary"] == {
        "present": 0,
        "missing": 0,
        "untracked": 1,
        "purged": 1,
    }
    assert listing["total"] == 2
    assert {item["physical_state"] for item in listing["items"]} == {
        "untracked", "purged"
    }
    assert quarantine_listing(state_db, temp, state="present")["total"] == 0
    purged = quarantine_listing(state_db, temp, state="purged")
    assert purged["total"] == 1
    assert purged["items"][0]["path"] == str(quarantined.resolve())
    assert untracked.is_file()


def test_file_explorer_marks_retired_virtual_paths_as_history_only(tmp_path):
    state_db, house, temp, ids, *_ = _fixture(tmp_path)
    conn = decision_store.connect_state_db(state_db)
    try:
        retired = decision_store.retired_canonical_path(
            conn, ids[0], house / "ㄱ" / "검사 작품" / "검사 작품 1권.txt"
        )
        with decision_store.transaction(conn):
            conn.execute(
                "UPDATE files SET canonical_path = ?, active = 0 WHERE file_id = ?",
                (retired, ids[0]),
            )
    finally:
        conn.close()

    inactive = file_listing(state_db, source="inactive")
    item = next(item for item in inactive["items"] if item["file_id"] == ids[0])
    assert item["retired_virtual_path"] is True
    folders = folder_listing(state_db, house, search="retired_paths")
    assert folders["total"] == 0


def test_compare_does_not_call_two_missing_coordinates_a_match(tmp_path):
    state_db = tmp_path / ".dedup_state" / "dedup_decisions.sqlite3"
    house = tmp_path / "house"
    house.mkdir()
    paths = [house / "좌표 없는 첫 작품.txt", house / "좌표 없는 둘째 작품.txt"]
    for path in paths:
        path.write_text(path.stem, encoding="utf-8")
    conn = decision_store.initialize_state_db(state_db)
    try:
        ids = []
        for path in paths:
            with decision_store.transaction(conn):
                ids.append(decision_store.reconcile_file_metadata(conn, path, source="house")["file_id"])
    finally:
        conn.close()

    result = compare_files(state_db, *ids)

    assert result["comparison"]["same_coordinate"] is False
    assert result["comparison"]["same_core_title"] is False
