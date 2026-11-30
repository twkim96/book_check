import os

import decision_store
import folderling
from folderling import cleanup_unpack_sources, iter_process_items
from scanner import generate_file_list


def test_unpack_and_legacy_wrappers_expand_supported_files_only(tmp_path):
    temp = tmp_path / "temp"
    unpack = temp / "unpack" / "20260701 완결"
    legacy = temp / "___예전 묶음" / "20260702 완결"
    normal = temp / "일반 폴더"
    unpack.mkdir(parents=True)
    legacy.mkdir(parents=True)
    normal.mkdir(parents=True)
    unpack_book = unpack / "첫 작품.txt"
    legacy_book = legacy / "둘째 작품.epub"
    unpack_book.write_text("book", encoding="utf-8")
    legacy_book.write_text("book", encoding="utf-8")
    (unpack / "표지.jpg").write_bytes(b"cover")
    (legacy / "지도.zip").write_bytes(b"map")

    items = iter_process_items(str(temp), str(temp / "pass"))

    assert ("일반 폴더", str(normal), False) in items
    assert (unpack_book.name, str(unpack_book), False) in items
    assert (legacy_book.name, str(legacy_book), False) in items
    assert all("표지.jpg" not in item[1] and "지도.zip" not in item[1] for item in items)
    assert all(item[0] not in {"unpack", "___예전 묶음"} for item in items)


def test_unpack_cleanup_waits_for_supported_files_then_discards_assets(tmp_path):
    temp = tmp_path / "temp"
    unpack = temp / "unpack" / "20260701 완결"
    legacy = temp / "___예전 묶음" / "20260702 완결"
    unpack.mkdir(parents=True)
    legacy.mkdir(parents=True)
    unpack_book = unpack / "첫 작품.txt"
    legacy_book = legacy / "둘째 작품.epub"
    unpack_book.write_text("book", encoding="utf-8")
    legacy_book.write_text("book", encoding="utf-8")
    (unpack / "표지.jpg").write_bytes(b"cover")
    (legacy / "지도.zip").write_bytes(b"map")

    pending = cleanup_unpack_sources(str(temp))
    assert {item["status"] for item in pending} == {"pending_supported_files"}
    assert unpack.is_dir()
    assert legacy.is_dir()

    unpack_book.unlink()
    legacy_book.unlink()
    cleaned = cleanup_unpack_sources(str(temp))

    assert {item["status"] for item in cleaned} == {"cleaned"}
    assert sum(item["discarded_files"] for item in cleaned) == 2
    assert (temp / "unpack").is_dir()
    assert list((temp / "unpack").iterdir()) == []
    assert not (temp / "___예전 묶음").exists()


def test_unpack_cleanup_preserves_supported_file_arriving_during_cleanup(
    tmp_path, monkeypatch
):
    temp = tmp_path / "temp"
    unpack = temp / "unpack"
    unpack.mkdir(parents=True)
    cover = unpack / "표지.jpg"
    late = unpack / "늦게 들어온 작품.txt"
    cover.write_bytes(b"cover")
    original_unlink = folderling.os.unlink

    def unlink_then_arrive(path, *args, **kwargs):
        original_unlink(path, *args, **kwargs)
        if os.fspath(path) in {str(cover), cover.name}:
            late.write_text("late book", encoding="utf-8")

    monkeypatch.setattr(folderling.os, "unlink", unlink_then_arrive)
    result = cleanup_unpack_sources(str(temp))

    assert result[0]["status"] == "cleanup_failed"
    assert late.read_text(encoding="utf-8") == "late book"
    assert not cover.exists()


def test_folderling_journals_unpacked_book_then_discards_wrapper_assets(tmp_path):
    script_dir = tmp_path / "project"
    house = tmp_path / "house"
    temp = tmp_path / "temp"
    state_db = script_dir / ".dedup_state" / "dedup_decisions.sqlite3"
    script_dir.mkdir()
    house.mkdir()
    unpack = temp / "unpack" / "20260701 완결"
    unpack.mkdir(parents=True)
    (script_dir / "extension").mkdir()
    incoming = unpack / "해체 입고 작품 1-10 완.txt"
    cover = unpack / "해체 입고 작품 표지.jpg"
    incoming.write_text("신규 본문", encoding="utf-8")
    cover.write_bytes(b"cover")

    conn = decision_store.initialize_state_db(state_db)
    try:
        with decision_store.transaction(conn):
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
            conn, state_db.parent / "backups" / "before-unpack.sqlite3"
        )
        decision_store.issue_actual_run_token(
            conn, str(backup), house_dir=house, temp_dir=temp
        )
    finally:
        conn.close()

    result = folderling._process_items_with_lock_held(
        str(temp), str(house), str(script_dir), state_db_path=str(state_db)
    )

    assert result["failure_count"] == 0
    assert result["move_count"] == 1
    assert result["unpack_discarded_file_count"] == 1
    assert (house / "ㅎ" / incoming.name).is_file()
    assert (temp / "unpack").is_dir()
    assert list((temp / "unpack").iterdir()) == []
    assert not cover.exists()
    assert not (house / "_최근").exists()
    conn = decision_store.connect_state_db(state_db)
    try:
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()


def test_folderling_keeps_custom_state_db_through_authorized_workflow(tmp_path):
    script_dir = tmp_path / "project"
    custom_state_db = tmp_path / "custom" / "state.sqlite3"
    house = tmp_path / "house"
    temp = tmp_path / "temp"
    script_dir.mkdir()
    house.mkdir()
    temp.mkdir()
    (script_dir / "extension").mkdir()
    incoming = temp / "사용자 DB 경로 작품 1-3 완.txt"
    incoming.write_text("custom state db body", encoding="utf-8")

    conn = decision_store.initialize_state_db(custom_state_db)
    try:
        with decision_store.transaction(conn):
            decision_store.reconcile_file_metadata(conn, incoming, source="temp")
    finally:
        conn.close()
    assert generate_file_list(
        [str(house)],
        str(script_dir / "file_list.json"),
        str(script_dir / "file_index.json"),
        state_db_path=str(custom_state_db),
    )
    conn = decision_store.connect_state_db(custom_state_db)
    try:
        backup = decision_store.backup_state_db(
            conn, custom_state_db.parent / "backups" / "before-custom.sqlite3"
        )
        decision_store.issue_actual_run_token(
            conn, str(backup), house_dir=house, temp_dir=temp
        )
    finally:
        conn.close()

    result = folderling._process_items_with_lock_held(
        str(temp), str(house), str(script_dir), state_db_path=str(custom_state_db)
    )

    assert result["failure_count"] == 0
    assert result["move_count"] == 1
    assert not (script_dir / ".dedup_state" / "dedup_decisions.sqlite3").exists()
    conn = decision_store.connect_state_db_readonly(custom_state_db)
    try:
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()


def test_a_blocked_book_inside_a_folder_blocks_the_folder_intake(tmp_path, monkeypatch):
    script_dir = tmp_path / "project"
    house = tmp_path / "house"
    temp = tmp_path / "temp"
    state_db = script_dir / ".dedup_state" / "dedup_decisions.sqlite3"
    script_dir.mkdir()
    house.mkdir()
    (script_dir / "extension").mkdir()
    folder = temp / "차단 작품"
    folder.mkdir(parents=True)
    blocked = folder / "차단 작품 1권.txt"
    blocked.write_text("관리 작품 둘과 겹치는 본문", encoding="utf-8")
    (folder / "차단 작품 2권.txt").write_text("다른 권 본문", encoding="utf-8")
    decision_store.initialize_state_db(state_db).close()
    assert generate_file_list([str(house)], str(script_dir / "file_list.json"),
                              str(script_dir / "file_index.json"), state_db_path=str(state_db))
    conn = decision_store.connect_state_db(state_db)
    try:
        backup = decision_store.backup_state_db(conn, state_db.parent / "backups" / "before-block.sqlite3")
        decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
    finally:
        conn.close()
    real_clean = folderling.clean_duplicates

    def clean_and_block(*args, **kwargs):   # the audit blocks the book inside the folder
        summary = real_clean(*args, **kwargs)
        summary["blocked_intake_paths"] = [str(blocked.resolve())]
        return summary
    monkeypatch.setattr(folderling, "clean_duplicates", clean_and_block)

    folderling._process_items_with_lock_held(
        str(temp), str(house), str(script_dir), state_db_path=str(state_db))

    assert blocked.is_file(), "the blocked book stays in temp"
    assert not any(house.rglob("차단 작품 1권.txt"))


def test_title_cleanup_collision_holders_unpack_instead_of_becoming_work_folders():
    assert folderling.is_unpack_source_dir("title_cleanup_collision_1")
    assert folderling.is_unpack_source_dir("title_cleanup_collision_12")
    assert not folderling.is_unpack_source_dir("title_cleanup_collision")
    assert not folderling.is_unpack_source_dir("작품 title_cleanup_collision_1")


def test_a_failing_final_doctor_still_closes_the_actual_run(tmp_path, monkeypatch):
    import sys

    import pytest

    script_dir = tmp_path / "project"
    state_db = tmp_path / "state" / "state.sqlite3"
    house = tmp_path / "house"
    temp = tmp_path / "temp"
    for path in (script_dir / "extension", house, temp):
        path.mkdir(parents=True)
    (temp / "마지막 검사 작품 1-3 완.txt").write_text("final doctor body", encoding="utf-8")
    conn = decision_store.initialize_state_db(state_db)
    try:
        backup = decision_store.backup_state_db(conn, state_db.parent / "backups" / "b.sqlite3")
        decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
    finally:
        conn.close()

    original = decision_store.doctor_issues

    def failing_final_doctor(*args, **kwargs):
        if sys._getframe(1).f_code.co_name == "_process_items_with_lock_held":
            raise RuntimeError("synthetic final Doctor failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(decision_store, "doctor_issues", failing_final_doctor)
    with pytest.raises(RuntimeError, match="synthetic final Doctor failure"):
        folderling._process_items_with_lock_held(
            str(temp), str(house), str(script_dir), state_db_path=str(state_db)
        )
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM actual_runs WHERE state IN ('approved', 'active')"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_index_deployment_recovery_never_overwrites_an_externally_changed_copy(tmp_path):
    from scanner import INDEX_GENERATION_FILENAME

    house = tmp_path / "house"
    (house / "ㅂ").mkdir(parents=True)
    (house / "ㅂ" / "배포 작품 1-3.txt").write_text("배포 본문", encoding="utf-8")
    state_db = tmp_path / "state.sqlite3"
    decision_store.initialize_state_db(state_db).close()
    base = tmp_path / "project"
    base.mkdir()
    file_list, file_index = base / "file_list.json", base / "file_index.json"
    assert generate_file_list([str(house)], str(file_list), str(file_index), state_db_path=str(state_db))
    house_index = house / "file_index.json"
    extension_index = base / "extension" / "file_index.json"
    extension_index.parent.mkdir()
    house_index.write_text("{}", encoding="utf-8")
    extension_index.write_text("{}", encoding="utf-8")
    paths = [file_list, file_index, base / INDEX_GENERATION_FILENAME, house_index, extension_index]
    folderling._capture_index_deployment([str(path) for path in paths], str(base))
    # After the crash someone replaced the extension copy by hand.
    extension_index.write_text('{"edited": true}', encoding="utf-8")

    outcomes = folderling.recover_pending_index_deployments(
        str(base), file_list_path=str(file_list), file_index_path=str(file_index),
        house_index_path=str(house_index), extension_index_path=str(extension_index),
    )
    assert [outcome["status"] for outcome in outcomes] == ["needs_review"]
    assert extension_index.read_text(encoding="utf-8") == '{"edited": true}'


def test_folder_intake_leaves_os_metadata_files_out_of_the_library(tmp_path):
    from io import StringIO
    from pathlib import Path

    house, temp = tmp_path / "house", tmp_path / "temp"
    house.mkdir()
    temp.mkdir()
    source = temp / "폴더 작품"
    source.mkdir()
    (source / "폴더 작품 1권.epub").write_bytes(b"book one")
    (source / "cover.jpg").write_bytes(b"cover")
    (source / ".DS_Store").write_bytes(b"finder")
    (source / "._cover.jpg").write_bytes(b"appledouble")
    state_db = tmp_path / "state.sqlite3"
    conn = decision_store.initialize_state_db(state_db)
    try:
        backup = decision_store.backup_state_db(conn, tmp_path / "backup.sqlite3")
        decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
    finally:
        conn.close()
    run_id = decision_store.prepare_actual_run(state_db, house, temp)[0]

    destination = folderling.move_to_house(
        str(source), str(house), str(house / "_최근"), "폴더 작품", StringIO(), "",
        state_db_path=str(state_db), run_id=run_id,
    )

    conn = decision_store.connect_state_db(state_db)
    try:
        decision_store.finish_actual_run(conn, run_id, success=True)
        names = sorted(Path(row[0]).name for row in conn.execute(
            "SELECT canonical_path FROM files WHERE active = 1"))
        assert names == ["cover.jpg", "폴더 작품 1권.epub"]
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()
    assert sorted(p.name for p in Path(destination).iterdir()) == ["cover.jpg", "폴더 작품 1권.epub"]
    assert list(source.iterdir()) == []   # same as before: only the emptied folder remains


def test_a_folder_holding_only_os_metadata_is_an_empty_folder(tmp_path):
    script_dir = tmp_path / "project"
    state_db = tmp_path / "state" / "state.sqlite3"
    house = tmp_path / "house"
    temp = tmp_path / "temp"
    for path in (script_dir / "extension", house, temp):
        path.mkdir(parents=True)
    leftover = temp / "다 옮긴 폴더"
    leftover.mkdir()
    (leftover / ".DS_Store").write_bytes(b"finder")
    conn = decision_store.initialize_state_db(state_db)
    try:
        backup = decision_store.backup_state_db(conn, state_db.parent / "backups" / "b.sqlite3")
        decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
    finally:
        conn.close()

    result = folderling._process_items_with_lock_held(
        str(temp), str(house), str(script_dir), state_db_path=str(state_db)
    )

    assert result["failure_count"] == 0
    assert not leftover.exists()


def test_metadata_cleanup_touches_only_the_recorded_source_folder(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    recorded = os.lstat(source)
    other = tmp_path / "other"
    other.mkdir()
    (other / "._keep").write_bytes(b"x")
    source.rmdir()
    source.symlink_to(other)   # the source path now leads somewhere else
    assert folderling._remove_os_metadata_files(str(source), (recorded.st_dev, recorded.st_ino)) == []
    assert (other / "._keep").exists()


def test_index_deployment_recovery_finishes_only_its_authorized_generation(tmp_path):
    from scanner import INDEX_GENERATION_FILENAME

    house = tmp_path / "house"
    (house / "ㅂ").mkdir(parents=True)
    (house / "ㅂ" / "배포 작품 1-3.txt").write_text("배포 본문", encoding="utf-8")
    state_db = tmp_path / "state.sqlite3"
    decision_store.initialize_state_db(state_db).close()
    base = tmp_path / "project"
    base.mkdir()
    file_list, file_index = base / "file_list.json", base / "file_index.json"
    house_index = house / "file_index.json"
    extension_index = base / "extension" / "file_index.json"
    extension_index.parent.mkdir()
    house_index.write_text("{}", encoding="utf-8")
    extension_index.write_text("{}", encoding="utf-8")
    assert generate_file_list([str(house)], str(file_list), str(file_index), state_db_path=str(state_db))
    paths = [file_list, file_index, base / INDEX_GENERATION_FILENAME, house_index, extension_index]
    snapshot = folderling._capture_index_deployment([str(path) for path in paths], str(base))
    folderling._authorize_index_deployment(snapshot, {str(file_index): "0" * 64})   # some other generation
    outcomes = folderling.recover_pending_index_deployments(
        str(base), file_list_path=str(file_list), file_index_path=str(file_index),
        house_index_path=str(house_index), extension_index_path=str(extension_index),
    )
    assert [outcome["status"] for outcome in outcomes] == ["needs_review"]
    assert house_index.read_text(encoding="utf-8") == "{}"


def test_a_collision_holder_name_never_discards_a_persons_files(tmp_path):
    temp = tmp_path / "temp"
    holder = temp / "title_cleanup_collision_1"
    holder.mkdir(parents=True)
    (holder / "표지.jpg").write_bytes(b"cover")
    (holder / "메모.hwp").write_bytes(b"note")
    (holder / ".DS_Store").write_bytes(b"finder")

    [result] = cleanup_unpack_sources(str(temp))

    assert result["status"] == "kept_non_book_files"
    assert (holder / "표지.jpg").exists() and (holder / "메모.hwp").exists()
