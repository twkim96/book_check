import json
import os
import threading
import time

import pytest

import decision_store
import deduplicator
import duplicate_auditor
import folderling
import normalizer
import scanner
from dedup_mutations import _ensure_intake_fingerprint, _file_state
from library_review import TitleCorrectionProvider
from mutation_io import inspect_regular_file
from scanner import (
    build_index_entries_from_state_db,
    generate_file_list,
    generate_file_list_from_state_db,
    validate_index_snapshot,
)
from title_review import list_title_cases


def _fixture(tmp_path):
    state_db = tmp_path / ".dedup_state" / "dedup_decisions.sqlite3"
    house = tmp_path / "house"
    temp = tmp_path / "temp"
    category = house / "ㄱ"
    category.mkdir(parents=True)
    temp.mkdir()
    first = category / "검증 작품 1-10.txt"
    first.write_text("본문", encoding="utf-8")
    grouped = category / "검증 작품"
    grouped.mkdir()
    second = grouped / "검증 작품 2권.epub"
    second.write_bytes(b"not-a-real-epub")
    conn = decision_store.initialize_state_db(state_db)
    conn.close()
    file_list = tmp_path / "file_list.json"
    index = tmp_path / "file_index.json"
    assert generate_file_list(
        [str(house)], str(file_list), str(index), state_db_path=str(state_db)
    )
    return state_db, house, temp, file_list, index, first


def test_state_db_projection_matches_full_scanner(tmp_path):
    state_db, house, _, file_list, index, _ = _fixture(tmp_path)
    full = json.loads(index.read_text(encoding="utf-8"))["entries"]

    projected, revision = build_index_entries_from_state_db(house, state_db)
    assert projected == full
    assert len(revision) == 64
    result = generate_file_list_from_state_db(
        house, file_list, index, state_db
    )
    assert result["index_mode"] == "state_db_projection"
    receipt = result.pop("_state_integrity_receipt")
    assert decision_store.state_integrity_receipt_is_current(
        receipt, state_db, run_id=None
    )
    payload = json.loads(index.read_text(encoding="utf-8"))
    assert payload["entries"] == full
    assert payload["inventory_revision"] == revision
    assert validate_index_snapshot(house, index, state_db)["valid"] is True


@pytest.mark.parametrize("part_directory", [False, True])
def test_part_only_coordinates_round_trip_in_verified_snapshot(tmp_path, part_directory):
    state_db, house, _, file_list, index, _ = _fixture(tmp_path)
    parent = house / "ㄱ"
    name = "검증 작품 2부.txt"
    if part_directory:
        parent = parent / "검증 작품 2부"
        parent.mkdir()
        name = "검증 작품 3권.txt"
    (parent / name).write_text("추가 본문", encoding="utf-8")
    assert generate_file_list(
        [str(house)], str(file_list), str(index), state_db_path=str(state_db)
    )
    result = generate_file_list_from_state_db(house, file_list, index, state_db)
    assert result["ok"]
    stored_entries = json.loads(index.read_text(encoding="utf-8"))["entries"]
    projected, _ = build_index_entries_from_state_db(house, state_db)
    assert projected == stored_entries
    assert validate_index_snapshot(house, index, state_db)["valid"] is True


def test_projection_receipt_covers_doctor_identity_not_later_db_change(
    tmp_path, monkeypatch
):
    state_db, house, _, file_list, index, _ = _fixture(tmp_path)
    original_rows = scanner._state_projection_rows
    changed = False

    def change_db_after_doctor(conn):
        nonlocal changed
        if not changed:
            writer = decision_store.connect_state_db(state_db)
            try:
                writer.execute(
                    "INSERT INTO settings(key, value) VALUES (?, ?)",
                    ("changed-after-projection-doctor", "1"),
                )
                writer.commit()
            finally:
                writer.close()
            changed = True
        return original_rows(conn)

    monkeypatch.setattr(scanner, "_state_projection_rows", change_db_after_doctor)

    result = generate_file_list_from_state_db(
        house, file_list, index, state_db
    )
    receipt = result.pop("_state_integrity_receipt")

    assert changed is True
    assert not decision_store.state_integrity_receipt_is_current(
        receipt, state_db, run_id=None
    )


def test_projection_receipt_rejects_commit_after_doctor_before_return(
    tmp_path, monkeypatch
):
    state_db, house, _, file_list, index, _ = _fixture(tmp_path)
    original_doctor = decision_store.doctor_issues
    changed = False

    def doctor_then_change(conn, **kwargs):
        nonlocal changed
        issues = original_doctor(conn, **kwargs)
        writer = decision_store.connect_state_db(state_db)
        try:
            writer.execute(
                "INSERT INTO settings(key, value) VALUES (?, ?)",
                ("changed-between-doctor-and-receipt", "1"),
            )
            writer.commit()
        finally:
            writer.close()
        changed = True
        return issues

    monkeypatch.setattr(decision_store, "doctor_issues", doctor_then_change)

    with pytest.raises(scanner.IndexSnapshotStale, match="changed during final Doctor"):
        generate_file_list_from_state_db(
            house, file_list, index, state_db
        )

    assert changed is True


def test_verified_snapshot_reuses_exact_auditor_entries_without_restat(
    tmp_path, monkeypatch,
):
    state_db, house, _temp, _file_list, index, _first = _fixture(tmp_path)
    snapshot = validate_index_snapshot(house, index, state_db)
    assert (
        snapshot["auditor_inventory"].inventory_revision
        == snapshot["inventory_revision"]
    )
    expected, invalid = duplicate_auditor.load_house_entries(index, house)
    assert invalid == []

    monkeypatch.setattr(
        duplicate_auditor,
        "_entry_from_stat",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("verified inventory must not stat/materialize again")
        ),
    )
    actual, invalid = duplicate_auditor.load_verified_house_entries(
        snapshot["auditor_inventory"], house
    )

    assert invalid == []
    assert actual == expected

    with pytest.raises(ValueError, match="contract mismatch"):
        duplicate_auditor.load_verified_house_entries(object(), house)
    with pytest.raises(AttributeError, match="immutable"):
        snapshot["auditor_inventory"].normalizer_version = "old-normalizer"


def test_verified_inventory_audit_matches_index_and_detects_later_change(tmp_path):
    state_db, house, temp, _file_list, index, first = _fixture(tmp_path)
    snapshot = validate_index_snapshot(house, index, state_db)

    def args():
        parsed = duplicate_auditor.build_parser().parse_args([
            "--index", str(index),
            "--house", str(house),
            "--temp", str(temp),
            "--house-only",
            "--state-db", str(state_db),
        ])
        parsed.cache_write = False
        return parsed

    warmup = args()
    warmup.cache_write = True
    duplicate_auditor.run_audit(warmup)
    baseline = duplicate_auditor.run_audit(args())
    reused_args = args()
    reused_args.verified_house_inventory = snapshot["auditor_inventory"]
    reused = duplicate_auditor.run_audit(reused_args)

    assert reused.results == baseline.results
    assert reused.stats["house_inventory_source"] == "verified_snapshot"
    assert reused.stats["house_inventory_reused_files"] == 2
    assert reused.stats["fingerprint_identity_stat_skips"] == 2

    first.write_text("실행 중 외부 변경", encoding="utf-8")
    stale_args = args()
    stale_args.verified_house_inventory = snapshot["auditor_inventory"]
    stale = duplicate_auditor.run_audit(stale_args)

    assert "stale" in stale.stop_reasons
    assert stale.completed is False


def test_snapshot_validation_falls_back_for_external_changes(tmp_path):
    state_db, house, _, _, index, first = _fixture(tmp_path)
    (house / "ㄱ" / "외부 추가 1-2.txt").write_text("new", encoding="utf-8")
    added = validate_index_snapshot(house, index, state_db)
    assert added["valid"] is False
    assert "absent from state DB" in added["reason"]

    (house / "ㄱ" / "외부 추가 1-2.txt").unlink()
    first.write_text("변경된 본문", encoding="utf-8")
    changed = validate_index_snapshot(house, index, state_db)
    assert changed["valid"] is False
    assert "stale_snapshot" in changed["reason"] or "identity changed" in changed["reason"]


def test_title_requeue_updates_index_without_full_scan(tmp_path):
    state_db, house, temp, _, index, first = _fixture(tmp_path)
    provider = TitleCorrectionProvider(
        state_db=state_db,
        house_dir=house,
        temp_dir=temp,
        index_path=index,
    )
    cases = list_title_cases(state_db)["items"]
    case = next(item for item in cases if item["current_name"] == first.name)
    preview = provider.preview({
        "file_id": case["file_id"],
        "source_revision": case["source_revision"],
        "new_body": "교정 작품 1-10",
    })
    result = provider.apply_plan(
        [{
            "file_id": case["file_id"],
            "source_revision": case["source_revision"],
            "new_body": "교정 작품 1-10",
        }],
        confirm_count=1,
        confirm_plan_sha256=provider.build_plan([{
            "file_id": case["file_id"],
            "source_revision": case["source_revision"],
            "new_body": "교정 작품 1-10",
        }])["plan_sha256"],
    )
    assert preview["runnable"] is True
    assert result["index_updated"] is True
    assert result["index_mode"] == "state_db_projection"
    indexed = {
        entry["rel_path"]
        for entry in json.loads(index.read_text(encoding="utf-8"))["entries"]
        if entry["type"] == "file"
    }
    assert "ㄱ/검증 작품 1-10.txt" not in indexed
    assert (temp / "교정 작품 1-10.txt").is_file()


def test_folderling_reuses_verified_index_and_projects_final_delta(tmp_path, monkeypatch):
    script_dir = tmp_path / "project"
    house = tmp_path / "house"
    temp = tmp_path / "temp"
    state_db = script_dir / ".dedup_state" / "dedup_decisions.sqlite3"
    script_dir.mkdir()
    house.mkdir()
    temp.mkdir()
    (script_dir / "extension").mkdir()
    existing = house / "ㄱ" / "기존 작품 1-10.txt"
    existing.parent.mkdir()
    existing.write_text("기존 본문", encoding="utf-8")
    incoming = temp / "신규 작품 1-20.txt"
    incoming.write_text("신규 본문", encoding="utf-8")

    conn = decision_store.initialize_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            decision_store.reconcile_file_metadata(conn, existing, source="house")
            decision_store.reconcile_file_metadata(conn, incoming, source="temp")
    finally:
        conn.close()
    assert generate_file_list(
        [str(house)],
        str(script_dir / "file_list.json"),
        str(script_dir / "file_index.json"),
        state_db_path=str(state_db),
    )

    conn = decision_store.connect_state_db(state_db)
    try:
        backup = decision_store.backup_state_db(
            conn, state_db.parent / "backups" / "before-folderling.sqlite3"
        )
        decision_store.issue_prevalidated_actual_run_token(
            conn, str(backup), house_dir=house, temp_dir=temp
        )
    finally:
        conn.close()

    def unexpected_full_scan(*args, **kwargs):
        raise AssertionError("verified snapshot must not invoke a full Scanner")

    monkeypatch.setattr(folderling, "generate_file_list", unexpected_full_scan)
    monkeypatch.setattr(deduplicator, "generate_file_list", unexpected_full_scan)
    validation_modes = []
    original_validate = decision_store.validate_schema

    def tracked_validate(conn, *, check_integrity=True):
        validation_modes.append(check_integrity)
        return original_validate(conn, check_integrity=check_integrity)

    monkeypatch.setattr(decision_store, "validate_schema", tracked_validate)
    events = []
    result = folderling._process_items_with_lock_held(
        str(temp), str(house), str(script_dir), state_db_path=str(state_db),
        event_callback=events.append,
    )
    assert result["failure_count"] == 0
    assert result["pre_index_mode"] == "verified_snapshot"
    assert result["index_mode"] == "state_db_projection"
    # The preflight full Doctor ran while issuing the receipt above. Within the
    # authorized pipeline, only mutation-before and final projection are full;
    # readiness, receipt-bound auditor open, and terminal Doctor are structural.
    assert validation_modes.count(True) == 2
    assert validation_modes.count(False) >= 3
    assert (house / "ㅅ" / incoming.name).is_file()
    assert not incoming.exists()
    assert validate_index_snapshot(
        house, script_dir / "file_index.json", state_db
    )["valid"] is True
    phases = [event["phase"] for event in events]
    assert phases[:4] == [
        "volume_staging_recovery", "actual_run_started",
        "review_actions_result", "workflow_started",
    ]
    assert "snapshot_result" in phases
    assert "final_doctor_result" in phases
    assert phases[-1] == "actual_run_finished"
    intake = next(
        event for event in events
        if event["phase"] == "file_result"
        and event.get("stage") == "intake"
        and event.get("source_name") == incoming.name
    )
    assert intake["status"] == "ingested"
    assert intake["source_path"] == str(incoming)
    assert intake["destination_path"] == str(house / "ㅅ" / incoming.name)
    assert result["final_doctor_issue_count"] == 0
    assert result["performance_metrics"][
        "final_integrity_receipt_reused"
    ] is True
    assert result["dedup_summary"]["auditor_metrics"][
        "house_inventory_source"
    ] == "verified_snapshot"


def test_folderling_holds_conflicting_volume_but_ingests_later_new_volume(
    tmp_path, monkeypatch
):
    script_dir = tmp_path / "project"
    house = tmp_path / "house"
    temp = tmp_path / "temp"
    state_db = script_dir / ".dedup_state" / "dedup_decisions.sqlite3"
    script_dir.mkdir()
    house.mkdir()
    temp.mkdir()
    (script_dir / "extension").mkdir()
    work = house / "ㅂ" / "별빛 연대기"
    work.mkdir(parents=True)

    conn = decision_store.initialize_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            for number in range(1, 6):
                path = work / f"별빛 연대기 {number}권.txt"
                path.write_text(f"기존 {number}권", encoding="utf-8")
                decision_store.reconcile_file_metadata(conn, path, source="house")
            conflict = temp / "별빛 연대기 3권.txt"
            conflict.write_text("다른 3권 판본", encoding="utf-8")
            latest = temp / "별빛 연대기 6권.txt"
            latest.write_text("신규 6권", encoding="utf-8")
            decision_store.reconcile_file_metadata(conn, conflict, source="temp")
            decision_store.reconcile_file_metadata(conn, latest, source="temp")
    finally:
        conn.close()

    assert generate_file_list(
        [str(house)],
        str(script_dir / "file_list.json"),
        str(script_dir / "file_index.json"),
        state_db_path=str(state_db),
    )
    conn = decision_store.connect_state_db(state_db)
    try:
        backup = decision_store.backup_state_db(
            conn, state_db.parent / "backups" / "before-coordinate-hold.sqlite3"
        )
        decision_store.issue_actual_run_token(
            conn, str(backup), house_dir=house, temp_dir=temp
        )
    finally:
        conn.close()

    monkeypatch.setattr(
        folderling,
        "clean_duplicates",
        lambda **kwargs: {
            "exact_count": 0,
            "suspect_move_count": 0,
            "review_queue_move_count": 0,
            "same_author_count": 0,
            "author_conflict_count": 0,
        },
    )
    events = []
    result = folderling._process_items_with_lock_held(
        str(temp), str(house), str(script_dir), state_db_path=str(state_db),
        event_callback=events.append,
    )
    held = (
        temp / "trash_bin" / "warning" / "volume_coordinate_conflicts" /
        "별빛 연대기 3권.txt"
    )
    assert result["failure_count"] == 0
    assert result["volume_conflict_hold_count"] == 1
    assert result["move_count"] == 1
    assert held.is_file()
    assert (work / "별빛 연대기 6권.txt").is_file()
    assert not (house / "ㅂ" / "별빛 연대기 3권.txt").exists()
    assert not (house / "ㅂ" / "별빛 연대기 6권.txt").exists()

    conn = decision_store.connect_state_db(state_db)
    try:
        actions = [
            row[0] for row in conn.execute(
                "SELECT action FROM operations ORDER BY operation_id"
            ).fetchall()
        ]
        assert actions == ["volume_coordinate_hold", "house_ingest"]
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()
    warning = next(
        event for event in events
        if event["phase"] == "file_result"
        and event.get("reason") == "volume_coordinate_conflict"
    )
    assert warning["status"] == "warning"
    assert warning["source_path"] == str(conflict)
    assert warning["destination_path"] == str(held)
    assert warning["existing_paths"] == [str(work / "별빛 연대기 3권.txt")]


def test_interrupted_volume_coordinate_hold_restores_temp_source(tmp_path):
    state_db = tmp_path / ".state" / "dedup.sqlite3"
    house = tmp_path / "house"
    temp = tmp_path / "temp"
    house.mkdir()
    temp.mkdir()
    source = temp / "복구 작품 3권.txt"
    source.write_text("conflict", encoding="utf-8")
    conn = decision_store.initialize_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(conn, source, source="temp")
        current = _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
        backup = decision_store.backup_state_db(
            conn, state_db.parent / "backups" / "before-hold-recovery.sqlite3"
        )
        decision_store.issue_actual_run_token(
            conn, str(backup), house_dir=house, temp_dir=temp
        )
    finally:
        conn.close()
    run_id, _ = decision_store.prepare_actual_run(state_db, house, temp)
    destination = temp / "trash_bin" / "warning" / "복구 작품 3권.txt"
    destination.parent.mkdir(parents=True)
    conn = decision_store.connect_state_db(state_db)
    try:
        evidence = inspect_regular_file(source)
        with decision_store.transaction(conn):
            operation_id = decision_store.create_operation(
                conn,
                run_id=run_id,
                action="volume_coordinate_hold",
                source_path=str(source),
                dest_path=str(destination),
                file_id=row["file_id"],
                expected_size=current["size"],
                expected_mtime_ns=current["mtime_ns"],
                expected_fingerprint_id=current["current_fingerprint_id"],
                source_dev=evidence.dev,
                source_ino=evidence.ino,
                source_ctime_ns=evidence.ctime_ns,
                source_sha256=evidence.sha256,
            )
        decision_store.copy_record_consume_operation(
            conn, operation_id, source, destination, evidence
        )
        decision_store.finish_actual_run(
            conn, run_id, success=False, error="synthetic interruption"
        )
        assert decision_store.recover_interrupted_operation(
            conn, operation_id
        ) == "rolled_back"
        assert source.is_file()
        assert not destination.exists()
    finally:
        conn.close()


def test_scanner_does_not_register_a_symlinked_book(tmp_path):
    import os

    import decision_store
    from scanner import generate_file_list

    house = tmp_path / "house"
    (house / "ㄱ").mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("바깥 파일", encoding="utf-8")
    os.symlink(outside, house / "ㄱ" / "링크 도서.txt")
    (house / "ㄱ" / "진짜 도서.txt").write_text("본문", encoding="utf-8")
    state_db = tmp_path / "state.sqlite3"
    assert generate_file_list([str(house)], str(tmp_path / "file_list.json"),
                              str(tmp_path / "file_index.json"), state_db_path=str(state_db))
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        names = [row[0].rsplit("/", 1)[-1] for row in conn.execute("SELECT canonical_path FROM files WHERE active = 1")]
    finally:
        conn.close()
    assert names == ["진짜 도서.txt"]


def test_index_generation_rejects_a_symlinked_surface(tmp_path):
    _state_db, _house, _temp, _file_list, index, _first = _fixture(tmp_path)
    assert scanner.validate_index_generation(index) is not None
    # Same bytes, but the published surface is now a link to another file.
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_bytes(index.read_bytes())
    index.unlink()
    index.symlink_to(elsewhere)
    with pytest.raises(scanner.IndexSnapshotStale, match="symlink"):
        scanner.validate_index_generation(index)


def test_a_fresh_full_scan_validates_for_part_and_numbered_side_story_files(tmp_path):
    house = tmp_path / "house"
    folder = house / "ㅈ"
    folder.mkdir(parents=True)
    for name in ("작품A 2부.txt", "작품A 1부 1-6권 완.txt", "작품B 2부작.epub", "작품C 외전 1 (작가).epub",
                 "작품D 04.5권 05권 (작가).epub", "[[5권]] 1권.epub"):
        (folder / name).write_text("본문", encoding="utf-8")
    state_db = tmp_path / ".dedup_state" / "dedup_decisions.sqlite3"
    decision_store.initialize_state_db(state_db).close()
    file_list = tmp_path / "file_list.json"
    index = tmp_path / "file_index.json"
    assert generate_file_list([str(house)], str(file_list), str(index), state_db_path=str(state_db))
    # Without rewriting the index from the DB first.
    assert validate_index_snapshot(house, index, state_db)["valid"] is True


def test_projection_reuses_name_parse_without_leaking_db_values(tmp_path, monkeypatch):
    state_db, house, _, file_list, index, first = _fixture(tmp_path)
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            conn.execute(
                "UPDATE file_analysis SET core_title = '사람교정제목' "
                "WHERE file_id = (SELECT file_id FROM files WHERE canonical_path = ?)",
                (str(first),),
            )
    finally:
        conn.close()
    normalizer._analyze_name_memo.cache_clear()
    parsed = []
    real = normalizer.analyze_name
    monkeypatch.setattr(normalizer, "analyze_name", lambda name: parsed.append(name) or real(name))

    for _ in range(2):
        entries, _revision = build_index_entries_from_state_db(house, state_db)
        entry = next(item for item in entries if item.get("name") == first.name)
        assert entry["core_title"] == "사람교정제목"
    # Each name is parsed once; the DB override never reaches the cache.
    assert parsed.count(first.name) == 1
    assert normalizer.analyze_name_shared(first.name)["core_title"] != "사람교정제목"


def test_folderling_loaders_reuse_the_projection_name_parse(tmp_path, monkeypatch):
    state_db, house, _temp, _file_list, index, first = _fixture(tmp_path)
    normalizer._analyze_name_memo.cache_clear()
    parsed = []
    real = normalizer.analyze_name
    monkeypatch.setattr(normalizer, "analyze_name", lambda name: parsed.append(name) or real(name))

    snapshot = validate_index_snapshot(house, index, state_db)
    assert snapshot["valid"]
    after_projection = list(parsed)
    dedup_entries = deduplicator.load_index_entries(str(house), str(index), rescan=False)
    audit_entries, invalid = duplicate_auditor.load_verified_house_entries(
        snapshot["auditor_inventory"], house
    )

    assert invalid == []
    assert {entry["name"] for entry in dedup_entries} == {entry.name for entry in audit_entries}
    # The dedup index load and the auditor inventory parse no house name again.
    assert parsed == after_projection
    assert parsed.count(first.name) == 1
    # Each caller gets its own dict: a caller's edit never reaches the memo.
    edited = normalizer.analyze_name_shared(first.name)
    edited["core_title"] = "caller edit"
    assert normalizer.analyze_name_shared(first.name)["core_title"] != "caller edit"


def _run_published_file(tmp_path):
    """A house file that an operation of the active actual run published."""
    state_db, house, temp, file_list, index, first = _fixture(tmp_path)
    conn = decision_store.connect_state_db(state_db)
    try:
        backup = decision_store.backup_state_db(
            conn, state_db.parent / "backups" / "before-link-wait.sqlite3"
        )
        decision_store.issue_actual_run_token(
            conn, str(backup), house_dir=house, temp_dir=temp
        )
    finally:
        conn.close()
    run_id, _ = decision_store.prepare_actual_run(state_db, house, temp)
    conn = decision_store.connect_state_db(state_db)
    try:
        file_id = conn.execute(
            "SELECT file_id FROM files WHERE canonical_path = ?", (str(first),)
        ).fetchone()["file_id"]
        row = _ensure_intake_fingerprint(conn, _file_state(conn, file_id))
        with decision_store.transaction(conn):
            operation_id = decision_store.create_operation(
                conn,
                run_id=run_id,
                action="volume_group_merge",
                source_path=str(temp / "staged.txt"),
                dest_path=str(first),
                file_id=row["file_id"],
                expected_size=row["size"],
                expected_mtime_ns=row["mtime_ns"],
                expected_fingerprint_id=row["current_fingerprint_id"],
            )
            decision_store.record_operation_destination(
                conn, operation_id, inspect_regular_file(first)
            )
            for state in ("fs_done", "db_done", "committed"):
                decision_store.transition_operation(conn, operation_id, state)
    finally:
        conn.close()
    return state_db, house, file_list, index, first, run_id


def test_index_waits_for_a_sync_client_to_release_this_runs_new_file(
    tmp_path, monkeypatch
):
    # Google Drive's local-folder backup briefly holds a second link to a file
    # it uploads.  The index Doctor must wait for it instead of falling back.
    state_db, house, file_list, index, first, run_id = _run_published_file(tmp_path)
    held = tmp_path / "sync_client" / "held.txt"
    held.parent.mkdir()
    os.link(first, held)
    monkeypatch.setattr(scanner, "TRANSIENT_LINK_POLL_SECONDS", 0.05)
    release = threading.Timer(0.3, held.unlink)
    release.start()
    try:
        result = generate_file_list_from_state_db(
            house, file_list, index, state_db, allowed_active_run_id=run_id
        )
    finally:
        release.join()
    assert result["index_mode"] == "state_db_projection"


def test_index_link_wait_is_bounded_and_limited_to_this_runs_output(
    tmp_path, monkeypatch
):
    state_db, house, file_list, index, first, run_id = _run_published_file(tmp_path)
    held = tmp_path / "sync_client" / "held.txt"
    held.parent.mkdir()
    os.link(first, held)
    monkeypatch.setattr(scanner, "TRANSIENT_LINK_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(scanner, "TRANSIENT_LINK_POLL_SECONDS", 0.05)
    started = time.monotonic()
    with pytest.raises(scanner.IndexSnapshotStale, match="unsafe_file_link"):
        generate_file_list_from_state_db(
            house, file_list, index, state_db, allowed_active_run_id=run_id
        )
    assert time.monotonic() - started < 5

    # A file this run did not publish is never waited for.
    def no_wait(*args, **kwargs):
        raise AssertionError("waited for a file outside this run's output")

    held.unlink()
    older = house / "ㄱ" / "검증 작품" / "검증 작품 2권.epub"
    os.link(older, tmp_path / "sync_client" / "older.epub")
    monkeypatch.setattr(scanner, "_wait_for_single_links", no_wait)
    with pytest.raises(scanner.IndexSnapshotStale, match="unsafe_file_link"):
        generate_file_list_from_state_db(
            house, file_list, index, state_db, allowed_active_run_id=run_id
        )
