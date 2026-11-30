import json
import pytest
import os
from pathlib import Path

import decision_store
import deduplicator
import duplicate_auditor
import folderling
from normalizer import (
    analyze_name,
    extract_catalog_query_title,
    extract_readable_title,
    extract_structure_hint_tokens,
    has_pass_marker,
    materialize_title_markup,
    materialize_title_literals,
    structure_hint_syntax_error,
    title_literal_syntax_error,
)


def test_synthetic_title_rules_keep_markers_and_ranges_separate():
    info = analyze_name("합성연재물 1-250화 완〔P〕.txt")
    assert info["core_title"] == "합성연재물"
    assert info["effective_max"] == 250
    assert info["complete"] is True
    assert has_pass_marker("합성연재물 1-250화 완〔P〕.txt") is True


def test_legacy_pass_ignores_finder_metadata(tmp_path):
    pass_dir = tmp_path / "pass"
    pass_dir.mkdir()
    (pass_dir / ".DS_Store").write_bytes(b"finder metadata")
    (pass_dir / "검토할 도서.txt").write_text("본문", encoding="utf-8")

    assert folderling.legacy_pass_items(pass_dir) == ["검토할 도서.txt"]


def test_space_separated_completed_range_does_not_leak_into_core_title():
    info = analyze_name("최강 헌터의 자화상  1 125 완.txt")
    assert info["core_title"] == "최강헌터의자화상"
    assert info["start_number"] == 1
    assert info["end_number"] == 125
    assert info["effective_max"] == 125
    assert info["unit"] == "화"


def test_post_status_prefix_keeps_meaningful_attached_parenthetical():
    name = "[19禁완) 야설(근친) 작가로 살아가는 법 1-155 완 [ txt + epub ].txt"
    info = analyze_name(name)
    assert info["core_title"] == "야설근친작가로살아가는법"
    assert extract_readable_title(name) == "야설(근친) 작가로 살아가는 법"
    assert extract_catalog_query_title(name) == "야설(근친) 작가로 살아가는 법"
    assert info["start_number"] == 1
    assert info["end_number"] == 155


def test_new_completion_prefix_is_removed_without_touching_real_numeric_title():
    tagged = "신작완결) 출근 중 사건 발생 보고서 1-209 완결.txt"
    assert extract_readable_title(tagged) == "출근 중 사건 발생 보고서"
    assert analyze_name(tagged)["core_title"] == "출근중사건발생보고서"
    assert analyze_name("19호실의 비밀 1-50화 완결.txt")["core_title"] == "19호실의비밀"
    assert analyze_name("작품명(작가명) 1-100 완.txt")["core_title"] == "작품명"


def test_status_modifier_and_closed_source_prefixes_do_not_replace_real_title():
    updated = "[갱신 19禁완) 마조 수녀와 음마 신부 0-134 완 [ txt + epub ].txt"
    assert extract_readable_title(updated) == "마조 수녀와 음마 신부"
    assert analyze_name(updated)["core_title"] == "마조수녀와음마신부"
    new_post = "신규 19禁완) 사랑을 먹고 자라는 마법소녀 0-83 완 [ txt + epub ]"
    assert extract_readable_title(new_post) == "사랑을 먹고 자라는 마법소녀"
    assert analyze_name(new_post)["core_title"] == "사랑을먹고자라는마법소녀"
    assert extract_readable_title("신작) 일러스트로 일인군단") == "일러스트로 일인군단"
    assert analyze_name("신작) 일러스트로 일인군단")["core_title"] == "일러스트로일인군단"
    assert analyze_name("나는 매달 치트키를 갱신할 수 있다 1-100 완.txt")[
        "core_title"
    ] == "나는매달치트키를갱신할수있다"
    assert analyze_name("회귀한 신규교사는 재능만렙 1-200 완.txt")[
        "core_title"
    ] == "회귀한신규교사는재능만렙"
    assert analyze_name("신작을 쓰는 천재 작가 1-200 완.txt")[
        "core_title"
    ] == "신작을쓰는천재작가"
    assert analyze_name("(신작-떠따) 치타는 웃고있다 완.txt")[
        "core_title"
    ] == "치타는웃고있다"

    assert analyze_name(
        "CSS [백덕수] 데뷔 못 하면 죽는 병 걸림 1-644 完.epub"
    )["core_title"] == "데뷔못하면죽는병걸림"
    assert analyze_name(
        "판 [백덕수] 괴담에 떨어져도 출근을 해야 하는구나 1-371 완.epub"
    )["core_title"] == "괴담에떨어져도출근을해야하는구나"
    assert analyze_name("CSS 완벽 가이드 1권.epub")["core_title"] == "css완벽가이드"


def test_title_internal_numbers_are_not_mistaken_for_metadata_cut_points():
    expected = {
        "Lv2부터 치트였던 전직 용사 후보의 유유자적 이세계 라이프 01권.epub":
            "lv2부터치트였던전직용사후보의유유자적이세계라이프",
        "재벌은 1968부터 1-250 완.txt": "재벌은1968부터",
        "k200 장갑차.txt": "k200장갑차",
        "24／7 1권 [이내리].txt": "247",
        "글밈 -2회차-드래곤은-유희를-즐긴다-1-201-완.txt":
            "2회차드래곤은유희를즐긴다",
        "어게인1997@삽자루(19N) -134(완).txt": "어게인1997",
        "좀비묵시록 82-08 001-449 完.txt": "좀비묵시록8208",
    }
    assert {name: analyze_name(name)["core_title"] for name in expected} == expected

    # 기존 붙임 메타 표기는 새 경계에서도 계속 잘린다.
    assert analyze_name("환마전 1부완.txt")["core_title"] == "환마전"
    assert analyze_name("헝거게임 3부작 完.txt")["core_title"] == "헝거게임"
    assert analyze_name("안갯길에 사는 사람들2권합완.txt")["core_title"] == "안갯길에사는사람들"


def test_words_after_a_unit_are_not_series_coordinates():
    from normalizer import extract_volume_number
    from volume_policy import coordinate_fields_from_name

    # 단위 뒤에 낱말이 이어지면 부·권 좌표가 아니다.
    assert extract_volume_number("Lv2부터 시작하는 작품 01권.epub") == (None, 1)
    assert extract_volume_number("작품 1968부터 1-250 완.txt") is None
    assert extract_volume_number("작품 16.6부대 1-10.txt") is None
    assert extract_volume_number("3권력자.epub") is None
    # 붙여 쓰는 메타는 계속 좌표다.
    assert extract_volume_number("작품 1부완.txt") == (1, None)
    assert extract_volume_number("작품 2권합완.txt") == (None, 2)

    # 소수 권 뒤의 정수 권은 파싱을 중단시키지 않는다.
    coordinate_fields_from_name("작품명 04.5권 05권 (작가).epub")
    # 작가 표기가 붙은 번호 외전은 본편 권이 아니다.
    side = coordinate_fields_from_name("작품명 외전 1 (작가).epub")
    assert (side["coordinate_kind"], side["coordinate_symbol"], side["coordinate_raw"]) == (
        "symbol", "side_story", "외전 1")


def test_single_character_noise_tag_does_not_hide_real_trailing_author():
    name = (
        "노 게임·노 라이프 (게이머 남매는 한 턴 쉬겠다는데요) "
        "── 9권 (카미야 유우).epub"
    )
    assert analyze_name(name)["author"] == "카미야 유우"
    assert analyze_name("노 게임 노 라이프 1권 (카미야 유우).epub")["author"] == "카미야 유우"


def test_trailing_author_wins_over_earlier_status_parenthesis():
    name = (
        "창고와 진달래와 다크서클 5권 (1부 完) "
        "#공금 #교금 #갠소 [연역].epub"
    )
    assert analyze_name(name)["author"] == "연역"


def test_user_title_literal_preserves_real_noise_word_without_becoming_metadata():
    name = "[[19금]] 떡타지의 주인공 친구가 되었다 [스투피르] 0-631 완.txt"
    info = analyze_name(name)
    assert info["core_title"] == "19금떡타지의주인공친구가되었다"
    assert info["author"] == "스투피르"
    assert info["effective_max"] == 631
    assert info["complete"] is True
    assert info["title_literal_tokens"] == ("19금",)
    assert extract_catalog_query_title(name) == "19금 떡타지의 주인공 친구가 되었다"
    assert materialize_title_literals(name) == (
        "19금 떡타지의 주인공 친구가 되었다 [스투피르] 0-631 완.txt"
    )
    assert title_literal_syntax_error(name) is None
    assert title_literal_syntax_error("[[19금] 제목.txt") is not None
    assert title_literal_syntax_error("[[   ]] 제목.txt") is not None


def test_structure_hint_is_excluded_from_title_and_materialized_for_final_name():
    name = "구조 작품 {{R 307}}.epub"
    info = analyze_name(name)

    assert info["core_title"] == "구조작품"
    assert info["effective_max"] == 307
    assert info["structure_hint_tokens"] == ("R 307",)
    assert extract_structure_hint_tokens(name) == ("R 307",)
    assert materialize_title_markup(name) == "구조 작품 R 307.epub"
    assert structure_hint_syntax_error(name) is None
    assert structure_hint_syntax_error("구조 작품 {{R 307}.epub") is not None
    override = json.loads(decision_store.build_file_analysis(name)["title_override_json"])
    assert override == {"title_literals": [], "structure_hints": ["R 307"]}


def test_auditor_bridge_accepts_path_objects_at_argparse_boundary(tmp_path, monkeypatch):
    index = tmp_path / "file_index.json"
    house = tmp_path / "house"
    temp = tmp_path / "temp"
    state_db = tmp_path / "state.sqlite3"
    index.write_text('{"entries": []}', encoding="utf-8")
    house.mkdir()
    temp.mkdir()
    captured = {}
    progress_events = []

    def fake_run(args):
        captured.update(vars(args))
        args.progress_callback({
            "audit_phase": "text_analysis",
            "completed": 100,
            "total": 200,
            "read_bytes": 1024,
        })
        return args

    monkeypatch.setattr(duplicate_auditor, "run_audit", fake_run)
    deduplicator.run_auditor_queue_report(
        index, house, temp, state_db_path=state_db, cache_write=False,
        progress_callback=progress_events.append,
    )

    assert captured["index"] == str(index)
    assert captured["house"] == str(house)
    assert captured["temp"] == str(temp)
    assert captured["state_db"] == str(state_db)
    assert captured["max_file_bytes"] == 256 * 1024 * 1024
    assert captured["max_read_bytes"] == 20 * 1024 * 1024 * 1024
    assert progress_events == [{
        "audit_phase": "text_analysis",
        "completed": 100,
        "total": 200,
        "read_bytes": 1024,
    }]

    deduplicator.run_auditor_queue_report(
        index, house, temp, state_db_path=state_db, cache_write=True,
        progress_callback=lambda _update: None, rebaseline=True,
    )
    assert captured["max_read_bytes"] == 64 * 1024 * 1024 * 1024
    assert captured["max_deep_pairs_per_file"] == 128


def test_folderling_rebaseline_retry_accepts_only_resource_stop_reasons():
    class Report:
        completed = False

        def __init__(self, reasons):
            self.stop_reasons = reasons

    assert deduplicator._auditor_rebaseline_reasons(
        Report(["body_budget_exhausted", "deep_check_deferred"])
    ) == ("body_budget_exhausted", "deep_check_deferred")
    assert deduplicator._auditor_rebaseline_reasons(
        Report(["body_budget_exhausted", "stale_input"])
    ) == ()


def test_epub_representative_is_not_missing_from_txt_only_full_scan(tmp_path):
    house = tmp_path / "house"
    house.mkdir()
    representative = house / "합성 분권 1권.epub"
    representative.write_bytes(b"synthetic epub representative")
    state_db = tmp_path / "state.sqlite3"
    conn = decision_store.initialize_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(
                conn, representative, source="house"
            )
            work_id = conn.execute(
                "INSERT INTO works(display_title) VALUES ('합성 분권')"
            ).lastrowid
            variant_id = conn.execute(
                "INSERT INTO variants(work_bucket_id, variant_kind) VALUES (?, 'base')",
                (work_id,),
            ).lastrowid
            conn.execute(
                """
                UPDATE files SET variant_id = ?, assignment_state = 'managed',
                    assignment_origin = 'strong_match', protected = 1
                WHERE file_id = ?
                """,
                (variant_id, row["file_id"]),
            )
            conn.execute(
                "INSERT INTO representatives(variant_id, file_id) VALUES (?, ?)",
                (variant_id, row["file_id"]),
            )
    finally:
        conn.close()

    candidates, missing = duplicate_auditor.generate_managed_representative_candidates(
        [], str(state_db)
    )
    assert candidates == []
    assert missing == []


def test_dry_run_never_removes_exact_duplicate_fixture(tmp_path):
    house = tmp_path / "house"
    temp = tmp_path / "temp"
    house.mkdir()
    temp.mkdir()
    first = house / "합성작품 1-10화.txt"
    second = house / "합성작품 1-10화 사본.txt"
    first.write_text("합성 본문 " * 100, encoding="utf-8")
    second.write_text(first.read_text(encoding="utf-8"), encoding="utf-8")

    summary = deduplicator.clean_duplicates(
        house_dir=str(house),
        temp_dir=str(temp),
        dry_run=True,
        index_path=str(tmp_path / "file_index.json"),
        rescan=True,
    )

    assert summary["exact_count"] == 1
    assert first.is_file()
    assert second.is_file()
    assert not (temp / "trash_bin").exists()
    assert list((temp / "dedup_logs").glob("dedup_*.txt")) == []
    [structured_report] = list((temp / "dedup_logs").glob("dedup_*.json"))
    assert structured_report.is_file()
    payload = json.loads(structured_report.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert payload["summary"]["exact_count"] == 1
    assert summary["report_path"] == str(structured_report)
    assert summary["structured_report_path"] == str(structured_report)


def test_doctor_ignores_unassigned_ctime_only_but_rejects_inode_replacement(tmp_path):
    state_db = tmp_path / ".dedup_state" / "dedup_decisions.sqlite3"
    source = tmp_path / "house" / "합성작품.txt"
    source.parent.mkdir()
    source.write_text("합성 본문", encoding="utf-8")
    conn = decision_store.initialize_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            decision_store.reconcile_file_metadata(conn, source, source="house")
        file_id = conn.execute(
            "SELECT file_id FROM files WHERE canonical_path = ?", (str(source.resolve()),)
        ).fetchone()[0]
        before = source.stat()
        source.chmod(before.st_mode ^ 0o100)
        source.chmod(before.st_mode)
        after_metadata = source.stat()
        assert after_metadata.st_ino == before.st_ino
        assert after_metadata.st_mtime_ns == before.st_mtime_ns
        assert not [
            issue for issue in decision_store.doctor_issues(conn)
            if issue["kind"] in {"stale_identity", "stale_snapshot"}
        ]

        replacement = source.with_suffix(".replacement")
        replacement.write_bytes(source.read_bytes())
        replacement.replace(source)
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
        issues = decision_store.doctor_issues(conn)
        assert any(
            issue["kind"] == "stale_identity" and issue["file_id"] == file_id
            for issue in issues
        )
    finally:
        conn.close()


def test_an_interrupted_transaction_is_rolled_back(tmp_path):
    import pytest

    conn = decision_store.initialize_state_db(tmp_path / "state.sqlite3")
    try:
        with pytest.raises(KeyboardInterrupt):
            with decision_store.transaction(conn):
                conn.execute("INSERT INTO settings(key, value) VALUES ('interrupted', '1')")
                raise KeyboardInterrupt
        assert not conn.in_transaction
        assert conn.execute("SELECT COUNT(*) FROM settings WHERE key = 'interrupted'").fetchone()[0] == 0
        with decision_store.transaction(conn):   # the connection is usable again
            conn.execute("INSERT INTO settings(key, value) VALUES ('after', '1')")
    finally:
        conn.close()



def test_schema_validation_catches_drift_a_name_check_misses(tmp_path):
    import sqlite3

    import pytest

    import state_schema

    def fresh(name):
        conn = decision_store.initialize_state_db(tmp_path / name)
        decision_store.validate_schema(conn)
        return conn

    conn = fresh("guard.sqlite3")
    try:   # a schema-19 guard body under the schema-20 name
        conn.execute("DROP TRIGGER fingerprints_insert_storage_guard")
        conn.executescript(state_schema.ANCHOR_PAYLOAD_STRICT_SCHEMA_SQL.replace(
            "'fingerprint_payload_migration_gate', 'quarantine_pipeline_migration_gate'",
            "'fingerprint_payload_migration_gate'"))
        with pytest.raises(RuntimeError, match="definition differs.*fingerprints_insert_storage_guard"):
            decision_store.validate_schema(conn)
    finally:
        conn.close()

    conn = fresh("index.sqlite3")
    try:
        conn.execute("DROP INDEX decisions_one_active_pair")
        with pytest.raises(RuntimeError, match="decisions_one_active_pair"):
            decision_store.validate_schema(conn)
    finally:
        conn.close()

    conn = fresh("cutoff.sqlite3")
    try:
        conn.execute("UPDATE settings SET value = '{\"decision_id\": \"x\"}' WHERE key = 'quarantine_pipeline_cutoff'")
        conn.commit()
        with pytest.raises(RuntimeError, match="cutoff is malformed"):
            decision_store.validate_schema(conn)
        conn.execute("DELETE FROM settings WHERE key = 'quarantine_pipeline_cutoff'")
        conn.commit()
        with pytest.raises(RuntimeError, match="cutoff is missing"):
            decision_store.validate_schema(conn)
    finally:
        conn.close()

    path = tmp_path / "column.sqlite3"
    decision_store.initialize_state_db(path).close()
    raw = sqlite3.connect(str(path))
    try:   # an evidence table missing a later column
        raw.execute("ALTER TABLE quarantine_evidence DROP COLUMN copy_selection_status")
        raw.commit()
    except sqlite3.OperationalError:
        pytest.skip("this SQLite cannot drop a column")
    finally:
        raw.close()
    conn = decision_store.connect_state_db(path)
    try:
        with pytest.raises(RuntimeError, match="copy_selection_status"):
            decision_store.validate_schema(conn)
    finally:
        conn.close()


def test_doctor_flags_symlinked_and_multiply_linked_files(tmp_path):
    house = tmp_path / "house"
    outside = tmp_path / "outside"
    house.mkdir()
    outside.mkdir()
    linked = house / "링크 도서.txt"
    hard = house / "하드링크 도서.txt"
    linked.write_text("본문", encoding="utf-8")
    hard.write_text("다른 본문", encoding="utf-8")
    conn = decision_store.initialize_state_db(tmp_path / "state.sqlite3")
    try:
        for path in (linked, hard):
            with decision_store.transaction(conn):
                decision_store.reconcile_file_metadata(conn, path, source="house")
        assert decision_store.doctor_issues(conn) == []
        # Move the bytes out and leave a symlink with the same identity.
        target = outside / linked.name
        os.rename(linked, target)
        os.symlink(target, linked)
        os.link(hard, outside / "extra-link.txt")
        kinds = {issue["kind"] for issue in decision_store.doctor_issues(conn)}
        assert {"unsafe_file_path", "unsafe_file_link"} <= kinds
    finally:
        conn.close()


def test_targeted_manifest_rejects_a_symlinked_path(tmp_path):
    import pytest

    house, temp = tmp_path / "house", tmp_path / "temp"
    house.mkdir()
    temp.mkdir()
    real = house / "진짜.txt"
    real.write_text("본문", encoding="utf-8")
    alias = house / "별칭.txt"
    os.symlink(real, alias)
    state_db = tmp_path / "state.sqlite3"
    conn = decision_store.initialize_state_db(state_db)
    try:
        backup = decision_store.backup_state_db(conn, tmp_path / "backup.sqlite3")
        decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
    finally:
        conn.close()
    with pytest.raises(RuntimeError, match="traverses a symlink"):
        decision_store.prepare_actual_run(state_db, house, temp, manifest_paths=[alias])



def test_state_paths_with_uri_characters_open_read_only(tmp_path):
    folder = tmp_path / "a#b?c%d"
    state_db = folder / "state.sqlite3"
    decision_store.initialize_state_db(state_db).close()
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == decision_store.SCHEMA_VERSION
    finally:
        conn.close()


def test_wal_recovery_watches_the_main_file_and_retries_a_failed_snapshot(tmp_path, monkeypatch):
    import sqlite3

    import library_wal_recovery

    state_db = tmp_path / "state.sqlite3"
    decision_store.initialize_state_db(state_db).close()
    plain = sqlite3.connect(str(state_db))
    plain.execute("PRAGMA journal_mode = DELETE")
    plain.close()
    assert not Path(str(state_db) + "-wal").exists()

    class Store:
        def active_records(self):
            return []

    keeper = sqlite3.connect(str(state_db))
    try:
        recovery = library_wal_recovery.WalRecovery(state_db, keeper, Store(), tmp_path, tmp_path)
        assert recovery.wal_identity is None and recovery.status() is None
        replacement = tmp_path / "other.sqlite3"
        replacement.write_bytes(state_db.read_bytes())
        os.replace(replacement, state_db)
        # Started without a WAL file, a swapped main file is still seen.
        assert recovery.status()["code"] == "database_path_changed"

        recovery.incident = {"code": "wal_disconnected", "backup": "pending"}
        attempts = []

        def flaky_save():
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("database is locked")
            recovery.incident = {**recovery.incident, "backup": "ready"}

        monkeypatch.setattr(recovery, "_save", flaky_save)
        recovery.save_if_idle()
        assert recovery.incident["backup"] == "failed" and recovery.incident["will_retry"]
        recovery.save_if_idle()          # still backing off
        assert len(attempts) == 1
        recovery.retry_at = 0.0
        recovery.save_if_idle()
        assert len(attempts) == 2 and recovery.incident["backup"] == "ready"
    finally:
        keeper.close()



def test_cli_queue_moves_require_a_clean_doctor_and_leave_a_backup(tmp_path):
    import pytest

    house = tmp_path / "house"
    house.mkdir()
    book = house / "도서.txt"
    book.write_text("본문", encoding="utf-8")
    state_db = tmp_path / ".state" / "dedup.sqlite3"
    conn = decision_store.initialize_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            decision_store.reconcile_file_metadata(conn, book, source="house")
        backup = decision_store.managed_cli_preflight(conn, "queue_restore")
        assert backup.parent == state_db.parent / "backups" and backup.is_file()
        book.unlink()
        with pytest.raises(RuntimeError, match="doctor issues must be zero before queue_restore"):
            decision_store.managed_cli_preflight(conn, "queue_restore")
    finally:
        conn.close()


def test_a_new_file_at_an_inactive_rows_path_gets_a_new_identity(tmp_path):
    house = tmp_path / "house"
    house.mkdir()
    book = house / "같은 이름.txt"
    book.write_text("예전 파일", encoding="utf-8")
    conn = decision_store.initialize_state_db(tmp_path / "state.sqlite3")
    try:
        with decision_store.transaction(conn):
            old = decision_store.reconcile_file_metadata(conn, book, source="house")
            conn.execute("UPDATE files SET active = 0, protected = 1 WHERE file_id = ?", (old["file_id"],))
        book.write_text("전혀 다른 새 파일", encoding="utf-8")
        with decision_store.transaction(conn):
            new = decision_store.reconcile_file_metadata(conn, book, source="house")
        assert new["file_id"] != old["file_id"]
        retired = conn.execute("SELECT canonical_path, active, protected FROM files WHERE file_id = ?",
                               (old["file_id"],)).fetchone()
        assert retired["active"] == 0 and retired["protected"] == 1
        assert retired["canonical_path"] != decision_store.canonicalize_path(book)
    finally:
        conn.close()


def test_decoded_separators_never_split_a_filename():
    from normalizer import normalize_filename

    for raw in ("작품%2F부제.txt", "..%2Fㄴ%2F작품.txt", "작품%5C부제.txt", "작품%00.txt"):
        name = normalize_filename(raw)
        assert "/" not in name and "\\" not in name and "\x00" not in name, (raw, name)
    assert normalize_filename("100% 완.txt") == "100% 완.txt"
    assert normalize_filename("작품%20제목.txt") == "작품 제목.txt"
    with pytest.raises(ValueError, match="unsafe intake filename"):
        folderling.move_to_house("/x/a.txt", "/x", "/x/_최근", "ㄴ/작품.txt", None, "temp")


def test_only_closed_meta_tokens_may_follow_a_unit():
    from normalizer import extract_volume_number
    from volume_policy import coordinate_fields_from_name

    for name in ("작품 1부완벽.txt", "작품 2부외교.txt", "작품 3권합의.epub",
                 "작품 2권외국.epub", "작품 1부작용.txt", "작품 2.5부작.txt"):
        assert extract_volume_number(name) is None, name
    assert extract_volume_number("작품 2권완결.txt") == (None, 2)
    assert extract_volume_number("작품 2부외전.txt") == (2, None)
    several = coordinate_fields_from_name("작품명 04.5권 05권 (작가).epub")
    assert (several["coordinate_kind"], several["span_ambiguous"]) == (None, 1)
    assert coordinate_fields_from_name("작품 1－5권.epub")["coordinate_kind"] != "volume"


def test_an_unreadable_wal_at_startup_is_not_a_disconnection(tmp_path):
    import library_wal_recovery

    state_db = tmp_path / "state.sqlite3"
    state_db.write_bytes(b"db")
    wal = tmp_path / "state.sqlite3-wal"
    wal.write_bytes(b"wal")
    recovery = library_wal_recovery.WalRecovery(state_db, object(), None, tmp_path, tmp_path)
    recovery.wal_identity = library_wal_recovery._UNKNOWN   # the startup lstat failed
    assert recovery.status() is None
    assert recovery.wal_identity == (wal.stat().st_dev, wal.stat().st_ino)


def test_a_decoded_leading_dot_never_hides_an_intake_file():
    from normalizer import normalize_filename

    assert normalize_filename("%2E작품 1-3.txt") == "작품 1-3.txt"


def test_schema_validation_sees_table_level_unique_constraints(tmp_path):
    import sqlite3

    import state_repository
    from state_schema import SCHEMA_SQL

    good = tmp_path / "good.sqlite3"
    decision_store.initialize_state_db(good).close()
    conn = sqlite3.connect(str(good))
    try:
        state_repository.validate_schema(conn)   # the fresh schema passes
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        settings = conn.execute("SELECT key, value FROM settings").fetchall()
    finally:
        conn.close()

    old = "    canonical_path TEXT NOT NULL UNIQUE,"
    assert SCHEMA_SQL.count(old) >= 1
    broken_sql = SCHEMA_SQL.replace(old, "    canonical_path TEXT NOT NULL,", 1)
    broken = sqlite3.connect(str(tmp_path / "broken.sqlite3"))
    try:
        broken.executescript(broken_sql)
        broken.executemany("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", settings)
        broken.execute(f"PRAGMA user_version = {version}")
        broken.commit()
        with pytest.raises(RuntimeError, match="unique"):
            state_repository.validate_schema(broken)
    finally:
        broken.close()


def test_a_payload_journal_from_before_epoch_names_still_validates(tmp_path):
    import migrate_fingerprint_payloads as migrator

    state_db = tmp_path / "state.sqlite3"
    migration_id = "a" * 32
    legacy_backup, report = migrator._artifact_paths(state_db, migration_id, 1)
    journal = {
        "kind": "fingerprint_payload_migration_journal",
        "state_db": str(state_db),
        "target_version": migrator.TARGET_VERSION,
        "target_schema": decision_store.SCHEMA_VERSION,
        "phase": next(iter(migrator._PHASES)),
        "migration_id": migration_id,
        "writer_epoch": 2,                       # retried once by the old writer
        "backup_path": str(legacy_backup),       # ... which kept the epoch-1 name
        "backup_partial_path": str(legacy_backup) + ".partial",
        "report_path": str(report),
    }
    migrator._validate_journal_identity(journal, state_db)
    journal["backup_path"] = str(tmp_path / "elsewhere.sqlite3")
    journal["backup_partial_path"] = journal["backup_path"] + ".partial"
    with pytest.raises(RuntimeError, match="backup path"):
        migrator._validate_journal_identity(journal, state_db)


def test_several_volume_tokens_name_no_volume_anywhere():
    from normalizer import analyze_name
    from volume_policy import coordinate_fields_from_name

    info = analyze_name("작품명 04.5권 05권 (작가).epub")
    assert (info["volume_number"], info["effective_max"], info["span_ambiguous"]) == (None, 0, True)
    # A title literal's `5권` is title text, not a second volume token.
    literal = coordinate_fields_from_name("[[5권]] 1권.epub")
    assert (literal["coordinate_kind"], literal["volume_num"], literal["span_ambiguous"]) == ("volume", 1, 0)
