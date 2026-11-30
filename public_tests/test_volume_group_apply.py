import os
from pathlib import Path

import pytest

import decision_store
import volume_group_mutations
from dedup_mutations import _ensure_intake_fingerprint, _file_state
from mutation_io import inspect_regular_file
from volume_group_mutations import (
    recover_abandoned_volume_staging,
    stage_volume_sources,
)
from volume_review import apply_volume_plan, list_volume_cases, preview_volume_group


def _add(conn, path, content=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content or path.name, encoding="utf-8")
    with decision_store.transaction(conn):
        return decision_store.reconcile_file_metadata(conn, path, source="house")


def _fixture(tmp_path, names):
    house = tmp_path / "house"
    temp = tmp_path / "temp"
    house.mkdir()
    temp.mkdir()
    state_db = tmp_path / ".state" / "dedup.sqlite3"
    conn = decision_store.initialize_state_db(state_db)
    try:
        rows = [_add(conn, house / relative) for relative in names]
    finally:
        conn.close()
    return state_db, house, temp, rows


def _case(state_db, house, classification="auto_ready"):
    listing = list_volume_cases(
        state_db, house_dir=house, classification=classification, limit=50
    )
    [case] = listing["items"]
    return case


def _active_run(state_db, house, temp):
    conn = decision_store.connect_state_db(state_db)
    try:
        backup = decision_store.backup_state_db(
            conn, state_db.parent / "backups" / "before-stage-recovery.sqlite3"
        )
        decision_store.issue_actual_run_token(
            conn, str(backup), house_dir=house, temp_dir=temp
        )
    finally:
        conn.close()
    return decision_store.prepare_actual_run(state_db, house, temp)[0]


def _terminal_staging_case(tmp_path, case_name):
    state_db, house, temp, rows = _fixture(
        tmp_path,
        ["ㅂ/별빛 연대기 1권.txt", "ㅂ/별빛 연대기 2권.txt"],
    )
    run_id = _active_run(state_db, house, temp)
    staging_root = temp / ".volume_group_staging" / run_id / case_name
    conn = decision_store.connect_state_db(state_db)
    try:
        staged = stage_volume_sources(
            conn,
            file_ids=[row["file_id"] for row in rows],
            staging_root=staging_root,
            run_id=run_id,
        )
        decision_store.finish_actual_run(conn, run_id, success=False)
    finally:
        conn.close()
    return state_db, house, temp, staging_root, staged


def test_abandoned_staging_rejects_manifest_path_replacement(tmp_path, monkeypatch):
    state_db, house, temp, staging_root, staged = _terminal_staging_case(
        tmp_path, "manifest-replaced"
    )
    original_read = volume_group_mutations._read_stage_manifest

    def replace_after_read(path):
        evidence, payload = original_read(path)
        replacement = Path(path).with_name("manifest-replacement.tmp")
        replacement.write_bytes(Path(path).read_bytes())
        os.replace(replacement, path)
        return evidence, payload

    monkeypatch.setattr(
        volume_group_mutations, "_read_stage_manifest", replace_after_read
    )

    result = recover_abandoned_volume_staging(
        state_db, house_root=house, temp_root=temp
    )

    assert result["recovered_case_count"] == 0
    assert result["recovered_file_count"] == 0
    assert any("manifest changed" in item["reason"] for item in result["issues"])
    assert (staging_root / "stage-manifest.json").is_file()
    assert all(Path(item["stage_path"]).is_file() for item in staged)


def test_abandoned_staging_rejects_late_unexpected_file(tmp_path, monkeypatch):
    state_db, house, temp, staging_root, staged = _terminal_staging_case(
        tmp_path, "late-entry"
    )
    original_cleanup = volume_group_mutations.cleanup_staging

    def inject_before_cleanup(records, root, **kwargs):
        (Path(root) / "late.bin").write_bytes(b"late")
        return original_cleanup(records, root, **kwargs)

    monkeypatch.setattr(
        volume_group_mutations, "cleanup_staging", inject_before_cleanup
    )

    result = recover_abandoned_volume_staging(
        state_db, house_root=house, temp_root=temp
    )

    assert result["recovered_case_count"] == 0
    assert result["recovered_file_count"] == 0
    assert any("changed before cleanup" in item["reason"] for item in result["issues"])
    assert (staging_root / "late.bin").read_bytes() == b"late"
    assert (staging_root / "stage-manifest.json").is_file()
    assert all(Path(item["stage_path"]).is_file() for item in staged)


def test_abandoned_staging_rejects_stage_file_drift(tmp_path, monkeypatch):
    state_db, house, temp, staging_root, staged = _terminal_staging_case(
        tmp_path, "stage-drift"
    )
    original_cleanup = volume_group_mutations.cleanup_staging

    def mutate_before_cleanup(records, root, **kwargs):
        Path(records[-1]["stage_path"]).write_bytes(b"changed")
        return original_cleanup(records, root, **kwargs)

    monkeypatch.setattr(
        volume_group_mutations, "cleanup_staging", mutate_before_cleanup
    )

    result = recover_abandoned_volume_staging(
        state_db, house_root=house, temp_root=temp
    )

    assert result["recovered_case_count"] == 0
    assert result["recovered_file_count"] == 0
    assert result["issues"]
    assert (staging_root / "stage-manifest.json").is_file()
    assert all(Path(item["stage_path"]).is_file() for item in staged)


def test_abandoned_staging_does_not_count_unremoved_case(tmp_path, monkeypatch):
    state_db, house, temp, staging_root, _staged = _terminal_staging_case(
        tmp_path, "rmdir-failed"
    )
    original_remove = volume_group_mutations._remove_empty_directory_owned

    def refuse_case_root(path):
        if Path(path) == staging_root:
            return False
        return original_remove(path)

    monkeypatch.setattr(
        volume_group_mutations, "_remove_empty_directory_owned", refuse_case_root
    )

    result = recover_abandoned_volume_staging(
        state_db, house_root=house, temp_root=temp
    )

    assert result["recovered_case_count"] == 0
    assert result["recovered_file_count"] == 0
    assert any("remained after cleanup" in item["reason"] for item in result["issues"])
    assert staging_root.is_dir()
    assert list(staging_root.iterdir()) == []


def test_abandoned_volume_staging_is_removed_only_after_full_evidence_check(tmp_path):
    state_db, house, temp, rows = _fixture(
        tmp_path,
        ["ㅂ/별빛 연대기 1권.txt", "ㅂ/별빛 연대기 2권.txt"],
    )
    run_id = _active_run(state_db, house, temp)
    staging_root = temp / ".volume_group_staging" / run_id / "verified-case"
    conn = decision_store.connect_state_db(state_db)
    try:
        staged = stage_volume_sources(
            conn,
            file_ids=[row["file_id"] for row in rows],
            staging_root=staging_root,
            run_id=run_id,
        )
        decision_store.finish_actual_run(conn, run_id, success=True)
    finally:
        conn.close()

    result = recover_abandoned_volume_staging(
        state_db, house_root=house, temp_root=temp
    )

    assert result == {
        "recovered_case_count": 1,
        "recovered_file_count": 2,
        "issues": [],
    }
    assert temp.is_dir()
    assert not (temp / ".volume_group_staging").exists()
    assert all(Path(item["source_path"]).is_file() for item in staged)


def test_abandoned_volume_staging_with_unexpected_file_is_preserved(tmp_path):
    state_db, house, temp, rows = _fixture(
        tmp_path,
        ["ㅂ/별빛 연대기 1권.txt", "ㅂ/별빛 연대기 2권.txt"],
    )
    run_id = _active_run(state_db, house, temp)
    staging_root = temp / ".volume_group_staging" / run_id / "unknown-case"
    conn = decision_store.connect_state_db(state_db)
    try:
        stage_volume_sources(
            conn,
            file_ids=[row["file_id"] for row in rows],
            staging_root=staging_root,
            run_id=run_id,
        )
        (staging_root / "unexpected.bin").write_bytes(b"do not delete")
        decision_store.finish_actual_run(conn, run_id, success=False)
    finally:
        conn.close()

    result = recover_abandoned_volume_staging(
        state_db, house_root=house, temp_root=temp
    )

    assert result["recovered_case_count"] == 0
    assert result["recovered_file_count"] == 0
    assert len(result["issues"]) == 1
    assert "unexpected file" in result["issues"][0]["reason"]
    assert (staging_root / "unexpected.bin").read_bytes() == b"do not delete"
    assert (staging_root / "stage-manifest.json").is_file()


def test_volume_group_apply_stages_moves_and_links_one_work(tmp_path):
    state_db, house, temp, _ = _fixture(
        tmp_path,
        ["ㅂ/별빛 연대기 1권.txt", "ㅂ/별빛 연대기 2권.txt"],
    )
    case = _case(state_db, house)
    plan = preview_volume_group(
        state_db,
        house_dir=house,
        case_id=case["case_id"],
        source_revision=case["source_revision"],
        target_folder_name="별빛 연대기",
    )
    assert plan["apply_available"] is True

    result = apply_volume_plan(
        state_db,
        house_dir=house,
        temp_dir=temp,
        case_id=case["case_id"],
        source_revision=case["source_revision"],
        selected_file_ids=plan["selected_file_ids"],
        target_folder_name="별빛 연대기",
        confirm_count=plan["item_count"],
        confirm_plan_sha256=plan["plan_sha256"],
    )

    destination = house / "ㅂ" / "별빛 연대기"
    assert sorted(path.name for path in destination.iterdir()) == [
        "별빛 연대기 1권.txt",
        "별빛 연대기 2권.txt",
    ]
    assert not (temp / ".volume_group_staging").exists()
    assert Path(result["backup_path"]).is_file()
    conn = decision_store.connect_state_db(state_db)
    try:
        files = conn.execute(
            "SELECT canonical_path, assignment_state, protected, variant_id "
            "FROM files WHERE active = 1 ORDER BY canonical_path"
        ).fetchall()
        assert {Path(row["canonical_path"]).parent for row in files} == {destination}
        assert all(row["assignment_state"] == "managed" for row in files)
        assert all(row["protected"] == 1 for row in files)
        assert len({row["variant_id"] for row in files}) == 2
        work_ids = conn.execute(
            "SELECT DISTINCT work_bucket_id FROM variants WHERE variant_id IN (?, ?)",
            (files[0]["variant_id"], files[1]["variant_id"]),
        ).fetchall()
        assert len(work_ids) == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM operations WHERE action = 'volume_group_merge' "
            "AND state = 'committed'"
        ).fetchone()[0] == 2
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()


def test_same_folder_duplicate_coordinate_without_human_work_stays_review_required(tmp_path):
    state_db, house, _, _ = _fixture(
        tmp_path,
        [
            "ㄷ/미승인 작품/미승인 작품 1권.epub",
            "ㄷ/미승인 작품/미승인 작품 1권_dup_1.epub",
            "ㄷ/미승인 작품/미승인 작품 2권.epub",
        ],
    )

    case = _case(state_db, house, classification="review_required")

    assert case["duplicate_coordinates"] == ["1권"]
    assert case["approved_duplicate_coordinates"] == []
    assert case["unapproved_duplicate_coordinates"] == ["1권"]
    assert "duplicate_coordinate" in case["blocked_reasons"]


def test_volume_group_apply_merges_two_existing_volume_folders(tmp_path):
    state_db, house, temp, _ = _fixture(
        tmp_path,
        [
            "ㅅ/서사시 1-10권/서사시 1권.txt",
            "ㅅ/서사시 11-20권/서사시 2권.txt",
        ],
    )
    case = _case(state_db, house)
    plan = preview_volume_group(
        state_db,
        house_dir=house,
        case_id=case["case_id"],
        source_revision=case["source_revision"],
        target_folder_name="서사시 전권",
    )
    result = apply_volume_plan(
        state_db,
        house_dir=house,
        temp_dir=temp,
        case_id=case["case_id"],
        source_revision=case["source_revision"],
        selected_file_ids=plan["selected_file_ids"],
        target_folder_name="서사시 전권",
        confirm_count=plan["item_count"],
        confirm_plan_sha256=plan["plan_sha256"],
    )

    destination = house / "ㅅ" / "서사시 전권"
    assert sorted(path.name for path in destination.iterdir()) == [
        "서사시 1권.txt",
        "서사시 2권.txt",
    ]
    assert not (house / "ㅅ" / "서사시 1-10권").exists()
    assert not (house / "ㅅ" / "서사시 11-20권").exists()
    assert set(result["removed_empty_folders"]) == {
        str(house / "ㅅ" / "서사시 1-10권"),
        str(house / "ㅅ" / "서사시 11-20권"),
    }


def test_preview_can_resolve_duplicate_coordinate_by_selection(tmp_path):
    state_db, house, _, _ = _fixture(
        tmp_path,
        [
            "ㅅ/선택 작품 1권.txt",
            "ㅅ/선택 작품 01권.txt",
            "ㅅ/선택 작품 2권.txt",
        ],
    )
    case = _case(state_db, house, classification="review_required")
    selected = [
        item["file_id"]
        for item in case["items"]
        if item["name"] in {"선택 작품 1권.txt", "선택 작품 2권.txt"}
    ]
    plan = preview_volume_group(
        state_db,
        house_dir=house,
        case_id=case["case_id"],
        source_revision=case["source_revision"],
        selected_file_ids=selected,
    )
    assert plan["blocked_reasons"] == []
    assert plan["apply_available"] is True

    all_files_plan = preview_volume_group(
        state_db,
        house_dir=house,
        case_id=case["case_id"],
        source_revision=case["source_revision"],
        allow_duplicate_coordinates=True,
    )
    assert all_files_plan["allow_duplicate_coordinates"] is True
    assert all_files_plan["item_count"] == 3
    assert all_files_plan["blocked_reasons"] == []
    assert all_files_plan["apply_available"] is True
    assert all_files_plan["plan_sha256"] != plan["plan_sha256"]


def test_volume_group_apply_keeps_human_approved_coordinate_variants(tmp_path):
    state_db, house, temp, _ = _fixture(
        tmp_path,
        [
            "ㄷ/대장간 작품 1권.epub",
            "ㄷ/대장간 작품 1권_dup_1.epub",
            "ㄷ/대장간 작품 2권.epub",
        ],
    )
    case = _case(state_db, house, classification="review_required")
    plan = preview_volume_group(
        state_db,
        house_dir=house,
        case_id=case["case_id"],
        source_revision=case["source_revision"],
        target_folder_name="대장간 작품",
        allow_duplicate_coordinates=True,
    )

    result = apply_volume_plan(
        state_db,
        house_dir=house,
        temp_dir=temp,
        case_id=case["case_id"],
        source_revision=case["source_revision"],
        selected_file_ids=plan["selected_file_ids"],
        target_folder_name=plan["target_folder_name"],
        allow_duplicate_coordinates=True,
        confirm_count=plan["item_count"],
        confirm_plan_sha256=plan["plan_sha256"],
    )

    destination = house / "ㄷ" / "대장간 작품"
    assert len(list(destination.glob("*.epub"))) == 3
    assert result["moved"]
    conn = decision_store.connect_state_db(state_db)
    try:
        work_ids = conn.execute(
            """
            SELECT DISTINCT v.work_bucket_id
            FROM files AS f JOIN variants AS v ON v.variant_id = f.variant_id
            WHERE f.active = 1 AND f.source = 'house'
            """
        ).fetchall()
        assert len(work_ids) == 1
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()

    grouped = _case(state_db, house, classification="already_grouped")
    assert grouped["blocked_reasons"] == []
    assert grouped["duplicate_coordinates"] == ["1권"]
    assert grouped["approved_duplicate_coordinates"] == ["1권"]
    assert grouped["unapproved_duplicate_coordinates"] == []
    duplicate_items = [
        item for item in grouped["items"] if item["coordinate"] == "1권"
    ]
    assert all(
        item["issues"] == ["approved_duplicate_coordinate"]
        for item in duplicate_items
    )


def test_manual_group_preserves_unselected_companion_in_source_folder(tmp_path):
    state_db, house, temp, _ = _fixture(
        tmp_path,
        [
            "ㅍ/폴더 작품 1-2권/폴더 작품 1권.txt",
            "ㅍ/폴더 작품 1-2권/폴더 작품 2권.txt",
        ],
    )
    source_folder = house / "ㅍ" / "폴더 작품 1-2권"
    companion = source_folder / "cover.jpg"
    companion.write_bytes(b"image")
    case = _case(state_db, house, classification="already_grouped")
    plan = preview_volume_group(
        state_db,
        house_dir=house,
        case_id=case["case_id"],
        source_revision=case["source_revision"],
        target_folder_name="폴더 작품",
    )
    assert "source_folder_contains_unselected_files" not in plan["blocked_reasons"]
    assert plan["apply_available"] is True
    assert plan["preserved_source_items"] == [
        "ㅍ/폴더 작품 1-2권/cover.jpg"
    ]

    apply_volume_plan(
        state_db,
        house_dir=house,
        temp_dir=temp,
        case_id=case["case_id"],
        source_revision=case["source_revision"],
        selected_file_ids=plan["selected_file_ids"],
        target_folder_name=plan["target_folder_name"],
        confirm_count=plan["item_count"],
        confirm_plan_sha256=plan["plan_sha256"],
    )
    assert companion.read_bytes() == b"image"
    assert sorted(path.name for path in (house / "ㅍ" / "폴더 작품").iterdir()) == [
        "폴더 작품 1권.txt",
        "폴더 작품 2권.txt",
    ]


def test_interrupted_volume_move_recovers_original_house_file(tmp_path):
    state_db, house, temp, rows = _fixture(
        tmp_path, ["ㄹ/복구 작품 1권.txt", "ㄹ/복구 작품 2권.txt"]
    )
    source_path = Path(rows[0]["canonical_path"])
    destination = house / "ㄹ" / "복구 작품" / source_path.name
    conn = decision_store.connect_state_db(state_db)
    try:
        source = _ensure_intake_fingerprint(conn, _file_state(conn, rows[0]["file_id"]))
        backup = decision_store.backup_state_db(
            conn, state_db.parent / "backups" / "before-volume-recovery.sqlite3"
        )
        decision_store.issue_actual_run_token(
            conn, str(backup), house_dir=house, temp_dir=temp
        )
    finally:
        conn.close()
    run_id, _ = decision_store.prepare_actual_run(state_db, house, temp)
    conn = decision_store.connect_state_db(state_db)
    try:
        evidence = inspect_regular_file(source_path)
        with decision_store.transaction(conn):
            operation_id = decision_store.create_operation(
                conn,
                run_id=run_id,
                action="volume_group_merge",
                source_path=str(source_path),
                dest_path=str(destination),
                file_id=source["file_id"],
                expected_size=source["size"],
                expected_mtime_ns=source["mtime_ns"],
                expected_fingerprint_id=source["current_fingerprint_id"],
                source_dev=evidence.dev,
                source_ino=evidence.ino,
                source_ctime_ns=evidence.ctime_ns,
                source_sha256=evidence.sha256,
            )
        decision_store.copy_record_consume_operation(
            conn, operation_id, source_path, destination, evidence
        )
        decision_store.finish_actual_run(
            conn, run_id, success=False, error="synthetic interruption"
        )
        assert decision_store.recover_interrupted_operation(conn, operation_id) == "rolled_back"
        assert source_path.is_file()
        assert not destination.exists()
    finally:
        conn.close()


def test_db_done_volume_move_recovery_commits_completed_destination(tmp_path):
    state_db, house, temp, rows = _fixture(
        tmp_path, ["ㅇ/완료 복구 1권.txt", "ㅇ/완료 복구 2권.txt"]
    )
    source_path = Path(rows[0]["canonical_path"])
    destination = house / "ㅇ" / "완료 복구" / source_path.name
    conn = decision_store.connect_state_db(state_db)
    try:
        source = _ensure_intake_fingerprint(conn, _file_state(conn, rows[0]["file_id"]))
        backup = decision_store.backup_state_db(
            conn, state_db.parent / "backups" / "before-volume-db-done.sqlite3"
        )
        decision_store.issue_actual_run_token(
            conn, str(backup), house_dir=house, temp_dir=temp
        )
    finally:
        conn.close()
    run_id, _ = decision_store.prepare_actual_run(state_db, house, temp)
    conn = decision_store.connect_state_db(state_db)
    try:
        evidence = inspect_regular_file(source_path)
        with decision_store.transaction(conn):
            operation_id = decision_store.create_operation(
                conn,
                run_id=run_id,
                action="volume_group_merge",
                source_path=str(source_path),
                dest_path=str(destination),
                file_id=source["file_id"],
                expected_size=source["size"],
                expected_mtime_ns=source["mtime_ns"],
                expected_fingerprint_id=source["current_fingerprint_id"],
                source_dev=evidence.dev,
                source_ino=evidence.ino,
                source_ctime_ns=evidence.ctime_ns,
                source_sha256=evidence.sha256,
            )
        destination_evidence = decision_store.copy_record_consume_operation(
            conn, operation_id, source_path, destination, evidence
        )
        with decision_store.transaction(conn):
            conn.execute(
                "UPDATE files SET canonical_path = ?, source = 'house', dev = ?, "
                "ino = ?, ctime_ns = ?, size = ?, mtime_ns = ? WHERE file_id = ?",
                (
                    str(destination),
                    destination_evidence.dev,
                    destination_evidence.ino,
                    destination_evidence.ctime_ns,
                    destination_evidence.size,
                    destination_evidence.mtime_ns,
                    source["file_id"],
                ),
            )
            decision_store.transition_operation(conn, operation_id, "db_done")
        decision_store.finish_actual_run(
            conn, run_id, success=False, error="synthetic post-db interruption"
        )
        assert decision_store.recover_interrupted_operation(
            conn, operation_id
        ) == "committed"
        assert destination.is_file()
        assert not source_path.exists()
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()


def test_partial_volume_batch_failure_leaves_journaled_move_recoverable(
    tmp_path, monkeypatch
):
    state_db, house, temp, _ = _fixture(
        tmp_path, ["ㅈ/중단 작품 1권.txt", "ㅈ/중단 작품 2권.txt"]
    )
    case = _case(state_db, house)
    plan = preview_volume_group(
        state_db,
        house_dir=house,
        case_id=case["case_id"],
        source_revision=case["source_revision"],
    )
    original_copy = decision_store.copy_record_consume_operation
    calls = 0

    def fail_second_copy(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("synthetic second-volume failure")
        return original_copy(*args, **kwargs)

    monkeypatch.setattr(
        decision_store, "copy_record_consume_operation", fail_second_copy
    )
    with pytest.raises(RuntimeError, match="second-volume failure"):
        apply_volume_plan(
            state_db,
            house_dir=house,
            temp_dir=temp,
            case_id=case["case_id"],
            source_revision=case["source_revision"],
            selected_file_ids=plan["selected_file_ids"],
            target_folder_name=plan["target_folder_name"],
            confirm_count=plan["item_count"],
            confirm_plan_sha256=plan["plan_sha256"],
        )

    conn = decision_store.connect_state_db(state_db)
    try:
        operations = conn.execute(
            "SELECT operation_id, state FROM operations "
            "WHERE action = 'volume_group_merge' ORDER BY operation_id"
        ).fetchall()
        assert [row["state"] for row in operations] == ["fs_done", "planned"]
        assert [
            decision_store.recover_interrupted_operation(
                conn, row["operation_id"]
            )
            for row in operations
        ] == ["rolled_back", "rolled_back"]
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()
    assert (house / "ㅈ" / "중단 작품 1권.txt").is_file()
    assert (house / "ㅈ" / "중단 작품 2권.txt").is_file()
    assert not (temp / ".volume_group_staging").exists()


def test_volume_apply_rejects_stale_confirmation(tmp_path):
    state_db, house, temp, _ = _fixture(
        tmp_path, ["ㄱ/거절 작품 1권.txt", "ㄱ/거절 작품 2권.txt"]
    )
    case = _case(state_db, house)
    plan = preview_volume_group(
        state_db,
        house_dir=house,
        case_id=case["case_id"],
        source_revision=case["source_revision"],
    )
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        apply_volume_plan(
            state_db,
            house_dir=house,
            temp_dir=temp,
            case_id=case["case_id"],
            source_revision=case["source_revision"],
            selected_file_ids=plan["selected_file_ids"],
            target_folder_name=plan["target_folder_name"],
            confirm_count=plan["item_count"],
            confirm_plan_sha256="stale",
        )


def test_an_emptied_managed_work_folder_is_not_removed(tmp_path):
    import sqlite3

    from volume_group_mutations import remove_empty_source_folders

    house = tmp_path / "house"
    folder = house / "ㄱ" / "관리 작품"
    folder.mkdir(parents=True)
    state_db = tmp_path / "state.sqlite3"
    decision_store.initialize_state_db(state_db).close()
    raw = sqlite3.connect(str(state_db))
    try:
        work = raw.execute("INSERT INTO works(display_title) VALUES ('관리 작품')").lastrowid
        raw.execute("INSERT INTO work_folders(work_bucket_id, canonical_path, role, state) "
                    "VALUES (?, ?, 'primary', 'active')", (work, decision_store.canonicalize_path(folder)))
        raw.commit()
    finally:
        raw.close()
    removed = remove_empty_source_folders(
        [str(folder / "옮겨진 1권.txt")], house_root=house, destination_root=house / "ㄱ" / "묶음",
        state_db=state_db)
    assert removed == [] and folder.is_dir()
    assert remove_empty_source_folders(
        [str(folder / "옮겨진 1권.txt")], house_root=house, destination_root=house / "ㄱ" / "묶음") == [str(folder.resolve())]


def test_a_registered_destination_stops_the_merge_before_any_move(tmp_path):
    import sqlite3
    import uuid

    import pytest

    state_db, house, temp, _ = _fixture(
        tmp_path, ["ㅂ/선검사 연대기 1권.txt", "ㅂ/선검사 연대기 2권.txt"])
    case = _case(state_db, house)
    plan = preview_volume_group(
        state_db, house_dir=house, case_id=case["case_id"],
        source_revision=case["source_revision"], target_folder_name="선검사 연대기")
    raw = sqlite3.connect(str(state_db))
    try:   # an inactive row still owns the second volume's destination path
        raw.execute(
            "INSERT INTO files(file_id, canonical_path, source, size, mtime_ns, assignment_state, active) "
            "VALUES (?, ?, 'quarantine', 1, 1, 'unassigned', 0)",
            (str(uuid.uuid4()), str((house / "ㅅ" / "선검사 연대기" / "선검사 연대기 2권.txt").resolve())))
        raw.commit()
    finally:
        raw.close()
    with pytest.raises((FileExistsError, RuntimeError)):
        apply_volume_plan(
            state_db, house_dir=house, temp_dir=temp, case_id=case["case_id"],
            source_revision=case["source_revision"], selected_file_ids=plan["selected_file_ids"],
            target_folder_name="선검사 연대기", confirm_count=plan["item_count"],
            confirm_plan_sha256=plan["plan_sha256"])
    assert (house / "ㅂ" / "선검사 연대기 1권.txt").is_file(), "no volume moved"
    conn = decision_store.connect_state_db(state_db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM operations WHERE state IN ('planned','fs_done','db_done')").fetchone()[0] == 0
    finally:
        conn.close()
