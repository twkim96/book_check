import json
import os
from pathlib import Path

import pytest

import decision_store
import library_management
from dedup_mutations import (
    _ensure_intake_fingerprint,
    _file_state,
    record_user_approved_purge_revalidation,
)
from library_management import (
    apply_purge,
    apply_quarantine,
    apply_relationship,
    apply_restore,
    cancel_relationship,
    purge_preview,
    quarantine_preview,
    relationship_preview,
    restore_preview,
)


def _fixture(tmp_path):
    state_db = tmp_path / ".dedup_state" / "dedup_decisions.sqlite3"
    house = tmp_path / "house"
    temp = tmp_path / "temp"
    folder = house / "ㅅ" / "사람 판단 작품"
    folder.mkdir(parents=True)
    temp.mkdir()
    paths = [folder / "사람 판단 작품 9권.txt", folder / "사람 판단 작품 9권 extra.txt"]
    paths[0].write_text("첫 번째 판본 본문", encoding="utf-8")
    paths[1].write_text("서로 다른 extra 본문", encoding="utf-8")
    conn = decision_store.initialize_state_db(state_db)
    try:
        ids = []
        for path in paths:
            with decision_store.transaction(conn):
                row = decision_store.reconcile_file_metadata(conn, path, source="house")
            ids.append(row["file_id"])
            _ensure_intake_fingerprint(conn, _file_state(conn, row["file_id"]))
    finally:
        conn.close()

    return state_db, house, temp, tmp_path / "file_index.json", paths, ids


def _apply_relationship(state_db, house, temp, ids, verdict="same_work_distinct_variant"):
    plan = relationship_preview(
        state_db, left_file_id=ids[0], right_file_id=ids[1],
        verdict=verdict, variant_kind="other", note="사람 확인",
    )
    assert plan["apply_available"] is True
    return apply_relationship(
        state_db, house_dir=house, temp_dir=temp,
        left_file_id=ids[0], right_file_id=ids[1], verdict=verdict,
        variant_kind="other", note="사람 확인", confirm_count=2,
        confirm_plan_sha256=plan["plan_sha256"],
    )


def test_audited_preferred_copy_restores_without_distinct_decision_and_preserves_old(tmp_path):
    from mutation_io import mutation_lock_for_roots, mutation_lock, inspect_regular_file
    from dedup_mutations import user_quarantine
    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    original = [p.read_bytes() for p in paths]
    qplan = quarantine_preview(state_db, temp_dir=temp, source_file_id=ids[0], keep_file_id=ids[1])
    quarantined = apply_quarantine(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        source_file_id=ids[0], keep_file_id=ids[1], confirm_count=1,
        confirm_plan_sha256=qplan['plan_sha256'],
    )
    args = dict(house_dir=house, operation_id=quarantined['operation_id'],
                reference_file_id=ids[1], destination_rel='preferred.txt',
                source_sha256=inspect_regular_file(quarantined['dest_path']).sha256,
                reference_sha256=inspect_regular_file(paths[1]).sha256,
                evidence_sha256='a'*64, note='AI reviewed missing chapter; user approved adoption')
    plan = library_management.preferred_copy_preview(state_db, **args)
    assert plan['apply_available'] and plan['verdict'] is None
    stale = library_management.preferred_copy_preview(state_db, **{**args, 'source_sha256': '0'*64})
    assert not stale['apply_available']
    with mutation_lock_for_roots(house, temp, 'test-preferred-copy'):
        conn = decision_store.connect_state_db(state_db)
        backup = decision_store.backup_state_db(conn, library_management._backup_path(state_db, 'preferred_copy'))
        decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
        conn.close()
        run_id, _ = decision_store.prepare_actual_run(state_db, house, temp,
            manifest_paths=[quarantined['dest_path'], str(paths[1])])
        conn = decision_store.connect_state_db(state_db)
        try:
            with mutation_lock(conn, 'test-adoption', run_id=run_id):
                adopted = library_management._restore_quarantine_file(conn, plan=plan, run_id=run_id)
                displaced = user_quarantine(conn, source_file_id=ids[1], keep_file_id=ids[0],
                    quarantine_dir=temp/'displaced', run_id=run_id,
                    keep_origin_operation_id=adopted['operation_id'], reason='audited_preferred_copy')
            decision_store.finish_actual_run(conn, run_id, success=True)
            assert conn.execute('SELECT count(*) FROM decisions').fetchone()[0] == 0
            assert decision_store.doctor_issues(conn) == []
            assert Path(adopted['dest_path']).read_bytes() == original[0]
            assert Path(displaced['dest_path']).read_bytes() == original[1]
            assert not Path(quarantined['dest_path']).exists()
            assert not paths[1].exists()
        finally:
            conn.close()


def test_audited_preferred_copy_rejects_protected_reference(tmp_path):
    from mutation_io import inspect_regular_file
    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    q = quarantine_preview(state_db, temp_dir=temp, source_file_id=ids[0], keep_file_id=ids[1])
    result = apply_quarantine(state_db, house_dir=house, temp_dir=temp, index_path=index,
        source_file_id=ids[0], keep_file_id=ids[1], confirm_count=1, confirm_plan_sha256=q['plan_sha256'])
    with decision_store.connect_state_db(state_db) as conn:
        conn.execute('UPDATE files SET protected=1 WHERE file_id=?', (ids[1],))
    plan = library_management.preferred_copy_preview(state_db, house_dir=house,
        operation_id=result['operation_id'], reference_file_id=ids[1], destination_rel='preferred.txt',
        source_sha256=inspect_regular_file(result['dest_path']).sha256,
        reference_sha256=inspect_regular_file(paths[1]).sha256, evidence_sha256='a'*64, note='audited')
    assert not plan['apply_available']
    assert 'preferred_copy_requires_unmanaged_unprotected_pair' in plan['blocked_reasons']


def test_relationship_preview_apply_and_cancel_preserve_history(tmp_path):
    state_db, house, temp, _, _, ids = _fixture(tmp_path)
    result = _apply_relationship(state_db, house, temp, ids)

    conn = decision_store.connect_state_db(state_db)
    try:
        active = conn.execute(
            "SELECT verdict, active FROM decisions WHERE decision_id = ?", (result["decision_id"],)
        ).fetchone()
        assert tuple(active) == ("same_work_distinct_variant", 1)
        files = conn.execute(
            "SELECT assignment_state, variant_id FROM files WHERE file_id IN (?, ?) ORDER BY file_id",
            ids,
        ).fetchall()
        assert all(row["assignment_state"] == "managed" for row in files)
        assert len({row["variant_id"] for row in files}) == 2
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()

    cancelled = cancel_relationship(
        state_db, house_dir=house, temp_dir=temp, decision_id=result["decision_id"]
    )
    assert cancelled["review_id"]
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        assert conn.execute(
            "SELECT active FROM decisions WHERE decision_id = ?", (result["decision_id"],)
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_scanner_preserves_human_variant_after_ctime_only_change(tmp_path):
    from scanner import generate_file_list

    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    _apply_relationship(state_db, house, temp, ids)
    conn = decision_store.connect_state_db_readonly(state_db)
    before = dict(conn.execute("SELECT * FROM files WHERE file_id = ?", (ids[0],)).fetchone())
    original_fp = dict(conn.execute("SELECT * FROM fingerprints WHERE fingerprint_id = ?",
                                   (before["current_fingerprint_id"],)).fetchone())
    conn.close()
    paths[0].chmod(paths[0].stat().st_mode ^ 0o100)
    assert paths[0].stat().st_ctime_ns != before["ctime_ns"]
    assert generate_file_list([str(house)], str(index.with_name("file_list.json")),
                              str(index), state_db_path=str(state_db), temp_root=str(temp))
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        after = conn.execute("SELECT * FROM files WHERE file_id = ?", (ids[0],)).fetchone()
        assert after["assignment_state"] == "managed"
        assert after["variant_id"] == before["variant_id"]
        assert after["current_fingerprint_id"] == before["current_fingerprint_id"]
        assert dict(conn.execute("SELECT * FROM fingerprints WHERE fingerprint_id = ?",
                                 (before["current_fingerprint_id"],)).fetchone()) == original_fp
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()


def test_reconcile_stat_cache_cannot_detect_rewrite_with_restored_mtime(tmp_path, monkeypatch):
    import mutation_io

    state_db, house, temp, _, paths, ids = _fixture(tmp_path)
    _apply_relationship(state_db, house, temp, ids)
    conn = decision_store.connect_state_db(state_db)
    try:
        before_row = conn.execute("SELECT * FROM files WHERE file_id = ?", (ids[0],)).fetchone()
        fingerprint_id = before_row["current_fingerprint_id"]
        before = paths[0].stat()
        original = paths[0].read_bytes()
        paths[0].write_bytes(b"x" * len(original))
        os.utime(paths[0], ns=(before.st_atime_ns, before.st_mtime_ns))
        after_stat = paths[0].stat()
        assert (after_stat.st_dev, after_stat.st_ino, after_stat.st_size, after_stat.st_mtime_ns) == (
            before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns
        )
        assert after_stat.st_ctime_ns != before.st_ctime_ns

        def unexpected_hash(*args, **kwargs):
            pytest.fail("ctime drift must not trigger content hashing")

        monkeypatch.setattr(mutation_io, "inspect_verified_destination", unexpected_hash)
        with decision_store.transaction(conn):
            decision_store.reconcile_file_metadata(conn, paths[0], source="house")
        after = conn.execute("SELECT * FROM files WHERE file_id = ?", (ids[0],)).fetchone()
        assert after["assignment_state"] == "managed"
        assert after["current_fingerprint_id"] == fingerprint_id
    finally:
        conn.close()



def test_relationship_cancel_fails_closed_when_doctor_is_not_clean(tmp_path):
    state_db, house, temp, _, paths, ids = _fixture(tmp_path)
    result = _apply_relationship(state_db, house, temp, ids)
    paths[0].write_text("외부에서 바뀐 본문과 크기", encoding="utf-8")

    with pytest.raises(RuntimeError, match="doctor failed before decision cancel"):
        cancel_relationship(
            state_db, house_dir=house, temp_dir=temp,
            decision_id=result["decision_id"],
        )

    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        assert conn.execute(
            "SELECT active FROM decisions WHERE decision_id = ?",
            (result["decision_id"],),
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_quarantine_preview_returns_blocked_plan_for_retired_file(tmp_path):
    state_db, house, temp, _, paths, ids = _fixture(tmp_path)
    conn = decision_store.connect_state_db(state_db)
    try:
        retired_path = decision_store.retired_canonical_path(conn, ids[0], paths[0])
        with decision_store.transaction(conn):
            conn.execute(
                "UPDATE files SET canonical_path = ?, active = 0 WHERE file_id = ?",
                (retired_path, ids[0]),
            )
    finally:
        conn.close()

    plan = quarantine_preview(
        state_db,
        temp_dir=temp,
        source_file_id=ids[0],
        keep_file_id=ids[1],
    )

    assert plan["source"]["active"] is False
    assert plan["blocked_reasons"] == ["source_inactive"]
    assert plan["apply_available"] is False
    assert plan["fingerprint_preparation_count"] == 0

def test_user_quarantine_retires_representative_and_restore_records_distinct_decision(tmp_path):
    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    _apply_relationship(state_db, house, temp, ids)
    plan = quarantine_preview(
        state_db, temp_dir=temp, source_file_id=ids[0], keep_file_id=ids[1],
    )
    assert plan["apply_available"] is True
    assert plan["retired_variant"] is True
    quarantined = apply_quarantine(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        source_file_id=ids[0], keep_file_id=ids[1],
        confirm_count=1, confirm_plan_sha256=plan["plan_sha256"],
    )
    quarantine_path = Path(quarantined["dest_path"])
    assert quarantine_path.is_file()
    assert not paths[0].exists()
    manifest = json.loads(Path(quarantined["manifest_path"]).read_text(encoding="utf-8"))
    assert len(manifest["files"]) == 2

    restore = restore_preview(
        state_db, house_dir=house, operation_id=quarantined["operation_id"],
        reference_file_id=ids[1], verdict="same_work_distinct_variant",
        note="extra와 별도 보존",
    )
    assert restore["apply_available"] is True
    restored = apply_restore(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        operation_id=quarantined["operation_id"], reference_file_id=ids[1],
        verdict="same_work_distinct_variant", note="extra와 별도 보존",
        confirm_count=1, confirm_plan_sha256=restore["plan_sha256"],
    )
    assert Path(restored["dest_path"]).is_file()
    assert not quarantine_path.exists()
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        row = conn.execute(
            "SELECT active, source, assignment_state FROM files WHERE file_id = ?", (ids[0],)
        ).fetchone()
        assert tuple(row) == (1, "house", "managed")
        assert conn.execute(
            "SELECT verdict FROM decisions WHERE decision_id = ?", (restored["decision_id"],)
        ).fetchone()[0] == "same_work_distinct_variant"
    finally:
        conn.close()


@pytest.mark.parametrize("device_rebound", [False, True])
def test_explicit_restore_verifies_metadata_drift_without_rewriting_origin(
    tmp_path, device_rebound, monkeypatch
):
    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    plan = quarantine_preview(state_db, temp_dir=temp, source_file_id=ids[0], keep_file_id=ids[1])
    quarantine = apply_quarantine(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        source_file_id=ids[0], keep_file_id=ids[1], confirm_count=1,
        confirm_plan_sha256=plan["plan_sha256"],
    )
    source = Path(quarantine["dest_path"])
    before_ctime = source.stat().st_ctime_ns
    source.chmod(0o700)
    source.chmod(0o600)
    assert source.stat().st_ctime_ns != before_ctime
    conn = decision_store.connect_state_db(state_db)
    if device_rebound:
        with decision_store.transaction(conn):
            conn.execute("UPDATE operations SET destination_dev = destination_dev + 1 WHERE operation_id = ?", (quarantine["operation_id"],))
    origin = dict(conn.execute("SELECT * FROM operations WHERE operation_id = ?", (quarantine["operation_id"],)).fetchone())
    fingerprint_before = conn.execute(
        "SELECT current_fingerprint_id FROM files WHERE file_id = ?", (ids[0],)
    ).fetchone()[0]
    fingerprint_count = conn.execute(
        "SELECT COUNT(*) FROM fingerprints WHERE file_id = ?", (ids[0],)
    ).fetchone()[0]
    conn.close()
    if not device_rebound:
        def reject_ctime_verification(*args, **kwargs):
            raise AssertionError("ctime drift must not trigger extra verification")

        monkeypatch.setattr(library_management, "inspect_verified_destination", reject_ctime_verification)
    restore = restore_preview(
        state_db, house_dir=house, operation_id=quarantine["operation_id"],
        reference_file_id=ids[1], verdict="same_work_distinct_variant",
    )
    assert restore["apply_available"]
    assert restore["source_identity_refreshed"] is device_rebound
    conn = decision_store.connect_state_db_readonly(state_db)
    assert conn.execute(
        "SELECT current_fingerprint_id FROM files WHERE file_id = ?", (ids[0],)
    ).fetchone()[0] == fingerprint_before
    assert conn.execute(
        "SELECT COUNT(*) FROM fingerprints WHERE file_id = ?", (ids[0],)
    ).fetchone()[0] == fingerprint_count
    conn.close()
    result = apply_restore(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        operation_id=quarantine["operation_id"], reference_file_id=ids[1],
        verdict="same_work_distinct_variant", note="", confirm_count=1,
        confirm_plan_sha256=restore["plan_sha256"],
    )
    assert Path(result["dest_path"]).read_text() == "첫 번째 판본 본문"
    assert not source.exists()
    conn = decision_store.connect_state_db(state_db)
    assert dict(conn.execute("SELECT * FROM operations WHERE operation_id = ?", (quarantine["operation_id"],)).fetchone()) == origin
    assert not decision_store.doctor_issues(conn)
    conn.close()

    # A restored edition is immediately usable as a keep reference, including
    # metadata-only drift after publication. Preview must not rewrite evidence.
    restored_path = Path(result["dest_path"])
    restored_path.chmod(0o700)
    restored_path.chmod(0o600)
    conn = decision_store.connect_state_db_readonly(state_db)
    before = dict(conn.execute("SELECT * FROM files WHERE file_id = ?", (ids[0],)).fetchone())
    conn.close()
    followup = quarantine_preview(state_db, temp_dir=temp, source_file_id=ids[1], keep_file_id=ids[0])
    assert followup["apply_available"], followup["blocked_reasons"]
    conn = decision_store.connect_state_db_readonly(state_db)
    assert dict(conn.execute("SELECT * FROM files WHERE file_id = ?", (ids[0],)).fetchone()) == before
    conn.close()
    quarantined_other = apply_quarantine(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        source_file_id=ids[1], keep_file_id=ids[0], confirm_count=1,
        confirm_plan_sha256=followup["plan_sha256"],
    )
    assert Path(quarantined_other["dest_path"]).read_text() == "서로 다른 extra 본문"
    assert restored_path.read_text() == "첫 번째 판본 본문"


@pytest.mark.parametrize("change", ["content", "replacement", "hardlink", "symlink"])
def test_quarantine_preview_rejects_unsafe_keep_metadata_drift(tmp_path, change):
    state_db, _, temp, _, paths, ids = _fixture(tmp_path)
    keep = paths[0]
    info = keep.stat()
    raw = keep.read_bytes()
    if change == "content":
        keep.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
        os.utime(keep, ns=(info.st_atime_ns, info.st_mtime_ns))
    elif change == "replacement":
        other = keep.with_suffix(".replacement")
        other.write_bytes(raw)
        os.utime(other, ns=(info.st_atime_ns, info.st_mtime_ns))
        other.replace(keep)
    elif change == "hardlink":
        os.link(keep, keep.with_suffix(".linked"))
    else:
        keep.unlink()
        keep.symlink_to(paths[1])
    plan = quarantine_preview(state_db, temp_dir=temp, source_file_id=ids[1], keep_file_id=ids[0])
    assert not plan["apply_available"]
    assert any(reason.startswith("invalid_keep:") for reason in plan["blocked_reasons"])
    assert paths[1].read_text() == "서로 다른 extra 본문"


@pytest.mark.parametrize("change", ["content", "replacement", "hardlink", "symlink"])
def test_restore_metadata_exception_rejects_changed_bytes_or_inode(tmp_path, change):
    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    plan = quarantine_preview(state_db, temp_dir=temp, source_file_id=ids[0], keep_file_id=ids[1])
    quarantine = apply_quarantine(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        source_file_id=ids[0], keep_file_id=ids[1], confirm_count=1,
        confirm_plan_sha256=plan["plan_sha256"],
    )
    source = Path(quarantine["dest_path"])
    info = source.stat()
    if change == "content":
        raw = source.read_bytes()
        source.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
        os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns))
    elif change == "replacement":
        other = source.with_suffix(".replacement")
        other.write_bytes(source.read_bytes())
        os.utime(other, ns=(info.st_atime_ns, info.st_mtime_ns))
        other.replace(source)
    elif change == "hardlink":
        os.link(source, source.with_suffix(".linked"))
    else:
        source.unlink()
        source.symlink_to(paths[1])
    restore = restore_preview(
        state_db, house_dir=house, operation_id=quarantine["operation_id"],
        reference_file_id=ids[1], verdict="same_work_distinct_variant",
    )
    assert not restore["apply_available"]
    assert not paths[0].exists()


def test_user_quarantine_prepares_missing_fingerprint_after_backup(tmp_path):
    state_db = tmp_path / ".dedup_state" / "dedup_decisions.sqlite3"
    house = tmp_path / "house"
    temp = tmp_path / "temp"
    source = house / "ㄱ" / "지문 없는 신규 도서.txt"
    source.parent.mkdir(parents=True)
    temp.mkdir()
    source.write_text("아직 감사되지 않은 실제 도서 본문", encoding="utf-8")
    conn = decision_store.initialize_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            row = decision_store.reconcile_file_metadata(conn, source, source="house")
        file_id = row["file_id"]
        assert conn.execute(
            "SELECT current_fingerprint_id FROM files WHERE file_id = ?", (file_id,)
        ).fetchone()[0] is None
    finally:
        conn.close()

    plan = quarantine_preview(state_db, temp_dir=temp, source_file_id=file_id)
    assert plan["apply_available"] is True
    assert plan["fingerprint_preparation_count"] == 1
    assert plan["source"]["current_fingerprint_id"] is None
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        assert conn.execute(
            "SELECT current_fingerprint_id FROM files WHERE file_id = ?", (file_id,)
        ).fetchone()[0] is None
    finally:
        conn.close()

    result = apply_quarantine(
        state_db, house_dir=house, temp_dir=temp, index_path=tmp_path / "file_index.json",
        source_file_id=file_id, keep_file_id=None, confirm_count=1,
        confirm_plan_sha256=plan["plan_sha256"],
    )
    assert not source.exists()
    assert Path(result["dest_path"]).is_file()
    assert Path(result["backup_path"]).is_file()
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        stored = conn.execute(
            """
            SELECT f.current_fingerprint_id, fp.status
            FROM files f JOIN fingerprints fp
              ON fp.fingerprint_id = f.current_fingerprint_id
            WHERE f.file_id = ?
            """,
            (file_id,),
        ).fetchone()
        assert stored["current_fingerprint_id"] is not None
        assert stored["status"] == "raw_only"
        assert decision_store.doctor_issues(conn) == []
    finally:
        conn.close()


def test_selected_quarantine_purge_confirms_plan_and_releases_only_selected_bytes(tmp_path):
    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    plan = quarantine_preview(
        state_db, temp_dir=temp, source_file_id=ids[0], keep_file_id=ids[1]
    )
    quarantined = apply_quarantine(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        source_file_id=ids[0], keep_file_id=ids[1],
        confirm_count=1, confirm_plan_sha256=plan["plan_sha256"],
    )
    purge = purge_preview(state_db, operation_ids=[quarantined["operation_id"]])
    assert purge["apply_available"] is True
    result = apply_purge(
        state_db, house_dir=house, temp_dir=temp,
        operation_ids=[quarantined["operation_id"]], confirm_count=1,
        confirm_plan_sha256=purge["plan_sha256"],
    )
    assert result["purged_count"] == 1
    assert result["released_bytes"] == len("첫 번째 판본 본문".encode("utf-8"))
    assert not Path(quarantined["dest_path"]).exists()
    assert paths[1].is_file()
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        assert conn.execute(
            "SELECT purged_at IS NOT NULL FROM operations WHERE operation_id = ?",
            (quarantined["operation_id"],),
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_user_approved_revalidation_binds_old_quarantine_to_current_keep(tmp_path):
    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    plan = quarantine_preview(
        state_db, temp_dir=temp, source_file_id=ids[0], keep_file_id=ids[1]
    )
    quarantined = apply_quarantine(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        source_file_id=ids[0], keep_file_id=ids[1],
        confirm_count=1, confirm_plan_sha256=plan["plan_sha256"],
    )

    Path(quarantined["dest_path"]).touch()
    paths[1].write_text("현재 감사에서 다시 승인한 다른 대표 본문", encoding="utf-8")
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            decision_store.reconcile_file_metadata(conn, paths[1], source="house")
        _ensure_intake_fingerprint(conn, _file_state(conn, ids[1]))
    finally:
        conn.close()
    blocked = purge_preview(state_db, operation_ids=[quarantined["operation_id"]])
    assert blocked["apply_available"] is False

    conn = decision_store.connect_state_db(state_db)
    try:
        backup = decision_store.backup_state_db(
            conn, state_db.parent / "before-revalidation.sqlite3"
        )
        decision_store.issue_actual_run_token(
            conn, str(backup), house_dir=house, temp_dir=temp
        )
    finally:
        conn.close()
    run_id, manifest_path = decision_store.prepare_actual_run(
        state_db, house, temp,
        manifest_paths=[quarantined["dest_path"], paths[1]],
    )
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            group_id = decision_store.create_operation_group(
                conn, run_id=run_id,
                action="quarantine_cleanup_1_4_4_revalidation",
                plan_sha256="fixture-plan", item_count=1,
                manifest_path=manifest_path,
                source_manifest_json='{"fixture":true}',
            )
        record_user_approved_purge_revalidation(
            conn,
            origin_operation_id=quarantined["operation_id"],
            keep_file_id=ids[1], run_id=run_id,
            operation_group_id=group_id,
        )
        with decision_store.transaction(conn):
            decision_store.transition_operation_group(conn, group_id, "fs_done")
            decision_store.transition_operation_group(conn, group_id, "db_done")
            decision_store.transition_operation_group(conn, group_id, "committed")
        decision_store.finish_actual_run(conn, run_id, success=True)
    finally:
        conn.close()

    refreshed = purge_preview(
        state_db, operation_ids=[quarantined["operation_id"]]
    )
    assert refreshed["apply_available"] is True
    assert refreshed["items"][0]["keep_path"] == str(paths[1])

    # An APFS remount later changes only st_dev of the inactive quarantine copy.
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            conn.execute(
                "UPDATE operations SET source_dev = source_dev + 1 "
                "WHERE action = 'user_approved_purge_revalidation'"
            )
            conn.execute("UPDATE operations SET destination_dev = destination_dev + 1 WHERE operation_id = ?",
                         (quarantined["operation_id"],))
            conn.execute("UPDATE files SET dev = dev + 1 WHERE file_id = ?", (ids[0],))
    finally:
        conn.close()
    drifted = purge_preview(state_db, operation_ids=[quarantined["operation_id"]])
    assert drifted["apply_available"] is True, drifted

    # Without the volume-wide proof (the DB row no longer owns this quarantine
    # path) a device difference is not excused.
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            conn.execute("UPDATE files SET canonical_path = canonical_path || '.moved' WHERE file_id = ?",
                         (ids[0],))
    finally:
        conn.close()
    unowned = purge_preview(state_db, operation_ids=[quarantined["operation_id"]])
    assert unowned["apply_available"] is False


def test_interrupted_restore_rolls_bytes_back_to_quarantine(tmp_path, monkeypatch):
    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    quarantine = quarantine_preview(
        state_db, temp_dir=temp, source_file_id=ids[0], keep_file_id=ids[1]
    )
    quarantined = apply_quarantine(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        source_file_id=ids[0], keep_file_id=ids[1],
        confirm_count=1, confirm_plan_sha256=quarantine["plan_sha256"],
    )
    restore = restore_preview(
        state_db, house_dir=house, operation_id=quarantined["operation_id"],
        reference_file_id=ids[1], verdict="same_work_distinct_variant",
    )

    def fail_decision(*args, **kwargs):
        raise RuntimeError("injected decision failure")

    monkeypatch.setattr(decision_store, "apply_decision", fail_decision)
    with pytest.raises(RuntimeError, match="injected decision failure"):
        apply_restore(
            state_db, house_dir=house, temp_dir=temp, index_path=index,
            operation_id=quarantined["operation_id"], reference_file_id=ids[1],
            verdict="same_work_distinct_variant", note="", confirm_count=1,
            confirm_plan_sha256=restore["plan_sha256"],
        )

    conn = decision_store.connect_state_db(state_db)
    try:
        unfinished = conn.execute(
            "SELECT operation_id FROM operations WHERE action = 'user_quarantine_restore' AND state = 'fs_done'"
        ).fetchone()
        assert unfinished is not None
        assert decision_store.recover_interrupted_operation(conn, unfinished["operation_id"]) == "rolled_back"
        file_row = conn.execute(
            "SELECT canonical_path, source, active FROM files WHERE file_id = ?", (ids[0],)
        ).fetchone()
        assert tuple(file_row) == (quarantined["dest_path"], "quarantine", 0)
    finally:
        conn.close()
    assert Path(quarantined["dest_path"]).is_file()
    assert not paths[0].exists()
    # The rollback re-created the quarantine copy (new inode); it stays in
    # this quarantine's custody for both a later restore and a purge.
    monkeypatch.undo()
    again = restore_preview(
        state_db, house_dir=house, operation_id=quarantined["operation_id"],
        reference_file_id=ids[1], verdict="same_work_distinct_variant",
    )
    assert again["apply_available"], again["blockers"]
    purge = purge_preview(state_db, operation_ids=[quarantined["operation_id"]])
    assert purge["apply_available"], purge



def test_device_only_drift_of_an_inactive_quarantine_still_purges(tmp_path):
    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    plan = quarantine_preview(state_db, temp_dir=temp, source_file_id=ids[0], keep_file_id=ids[1])
    quarantined = apply_quarantine(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        source_file_id=ids[0], keep_file_id=ids[1],
        confirm_count=1, confirm_plan_sha256=plan["plan_sha256"],
    )
    conn = decision_store.connect_state_db(state_db)
    try:   # an APFS remount changed only st_dev; the rebind skips inactive rows
        with decision_store.transaction(conn):
            conn.execute("UPDATE operations SET destination_dev = destination_dev + 1 WHERE operation_id = ?",
                         (quarantined["operation_id"],))
            conn.execute("UPDATE files SET dev = dev + 1 WHERE file_id = ?", (ids[0],))
    finally:
        conn.close()
    purge = purge_preview(state_db, operation_ids=[quarantined["operation_id"]])
    assert purge["apply_available"], purge
    result = apply_purge(
        state_db, house_dir=house, temp_dir=temp,
        operation_ids=[quarantined["operation_id"]], confirm_count=1,
        confirm_plan_sha256=purge["plan_sha256"],
    )
    assert result["purged_count"] == 1 and not Path(quarantined["dest_path"]).exists()


def test_device_drift_does_not_excuse_a_different_inode(tmp_path):
    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    plan = quarantine_preview(state_db, temp_dir=temp, source_file_id=ids[0], keep_file_id=ids[1])
    quarantined = apply_quarantine(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        source_file_id=ids[0], keep_file_id=ids[1],
        confirm_count=1, confirm_plan_sha256=plan["plan_sha256"],
    )
    conn = decision_store.connect_state_db(state_db)
    try:
        with decision_store.transaction(conn):
            conn.execute("UPDATE operations SET destination_dev = destination_dev + 1, "
                         "destination_ino = destination_ino + 1 WHERE operation_id = ?",
                         (quarantined["operation_id"],))
    finally:
        conn.close()
    purge = purge_preview(state_db, operation_ids=[quarantined["operation_id"]])
    assert not purge["apply_available"]


def test_cli_purge_skips_a_quarantine_whose_file_was_restored(tmp_path, monkeypatch):
    import datetime as real_datetime

    import dedup_recover

    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    plan = quarantine_preview(state_db, temp_dir=temp, source_file_id=ids[0], keep_file_id=ids[1])
    first = apply_quarantine(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        source_file_id=ids[0], keep_file_id=ids[1],
        confirm_count=1, confirm_plan_sha256=plan["plan_sha256"],
    )
    restore = restore_preview(
        state_db, house_dir=house, operation_id=first["operation_id"],
        reference_file_id=ids[1], verdict="same_work_distinct_variant",
    )
    apply_restore(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        operation_id=first["operation_id"], reference_file_id=ids[1],
        verdict="same_work_distinct_variant", note="", confirm_count=1,
        confirm_plan_sha256=restore["plan_sha256"],
    )

    class Later(real_datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return real_datetime.datetime.now(tz) + real_datetime.timedelta(days=90)

    monkeypatch.setattr(dedup_recover, "datetime", Later)
    conn = decision_store.connect_state_db(state_db)
    try:   # the same file sits in quarantine again (a later quarantine)
        with decision_store.transaction(conn):
            conn.execute("UPDATE files SET active = 0, source = 'quarantine', protected = 0 WHERE file_id = ?",
                         (ids[0],))
        candidates = [r["operation_id"] for r in dedup_recover._purge_candidates(conn, 30)]
    finally:
        conn.close()
    assert first["operation_id"] not in candidates
    # Control: without the restore child the same row would be a candidate.
    conn = decision_store.connect_state_db(state_db)
    try:
        rows = conn.execute(
            "SELECT o.operation_id FROM operations o JOIN files f ON f.file_id = o.file_id "
            "WHERE o.operation_id = ? AND f.active = 0 AND f.source = 'quarantine' AND f.protected = 0 "
            "AND o.purged_at IS NULL", (first["operation_id"],)).fetchall()
    finally:
        conn.close()
    assert rows



def test_relationship_cancel_is_blocked_once_a_file_is_quarantined(tmp_path):
    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    result = _apply_relationship(state_db, house, temp, ids, verdict="distinct_work")
    conn = decision_store.connect_state_db(state_db)
    try:   # one side has left the house since the person decided
        with decision_store.transaction(conn):
            conn.execute("UPDATE files SET active = 0, source = 'quarantine' WHERE file_id = ?", (ids[0],))
        with pytest.raises(RuntimeError, match="quarantined or retired"):
            decision_store.cancel_decision(conn, result["decision_id"])
        assert conn.execute("SELECT active FROM decisions WHERE decision_id = ?",
                            (result["decision_id"],)).fetchone()[0] == 1
    finally:
        conn.close()


def test_a_queue_file_cannot_become_a_representative(tmp_path):
    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    _apply_relationship(state_db, house, temp, ids)
    conn = decision_store.connect_state_db(state_db)
    try:
        variant_id = conn.execute("SELECT variant_id FROM files WHERE file_id = ?", (ids[0],)).fetchone()[0]
        with decision_store.transaction(conn):
            conn.execute("UPDATE files SET source = 'queue' WHERE file_id = ?", (ids[0],))
        with pytest.raises(RuntimeError, match="active managed file"):
            decision_store.replace_representative(conn, variant_id, ids[0])
    finally:
        conn.close()


def test_purge_confirmation_binds_the_keep_that_proves_it_safe(tmp_path, monkeypatch):
    import dedup_recover

    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    plan = quarantine_preview(state_db, temp_dir=temp, source_file_id=ids[0], keep_file_id=ids[1])
    quarantined = apply_quarantine(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        source_file_id=ids[0], keep_file_id=ids[1],
        confirm_count=1, confirm_plan_sha256=plan["plan_sha256"],
    )
    first = purge_preview(state_db, operation_ids=[quarantined["operation_id"]])
    assert first["apply_available"] and first["items"][0]["evidence"]["sha256"]
    other_keep = house / "다른 보관본.txt"
    other_keep.write_text("다른 보관본", encoding="utf-8")
    real = dedup_recover._validate_purge_candidate

    def rebound(conn, row):     # the safety proof now rests on another file
        quarantine, evidence, _keep = real(conn, row)
        return quarantine, evidence, other_keep
    monkeypatch.setattr(dedup_recover, "_validate_purge_candidate", rebound)
    second = purge_preview(state_db, operation_ids=[quarantined["operation_id"]])
    assert second["items"][0]["size"] == first["items"][0]["size"]
    assert second["plan_sha256"] != first["plan_sha256"]


def test_restore_refuses_a_dangling_link_or_a_registered_inactive_path(tmp_path):
    import sqlite3

    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    plan = quarantine_preview(state_db, temp_dir=temp, source_file_id=ids[0], keep_file_id=ids[1])
    quarantined = apply_quarantine(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        source_file_id=ids[0], keep_file_id=ids[1],
        confirm_count=1, confirm_plan_sha256=plan["plan_sha256"],
    )
    folder = paths[0].parent
    os.symlink(folder / "없는 대상.txt", folder / "링크 목적지.txt")
    blocked = restore_preview(
        state_db, house_dir=house, operation_id=quarantined["operation_id"],
        reference_file_id=ids[1], verdict="same_work_distinct_variant",
        destination_rel=str((folder / "링크 목적지.txt").relative_to(house)),
    )
    assert "original_destination_occupied" in blocked["blocked_reasons"]
    # An inactive row still owns the free-looking path.
    raw = sqlite3.connect(str(state_db))
    try:
        raw.execute("UPDATE files SET canonical_path = ? WHERE file_id = ?",
                    (str(folder / "남은 기록.txt"), ids[1]))
        raw.execute("UPDATE files SET active = 0 WHERE file_id = ?", (ids[1],))
        raw.commit()
    finally:
        raw.close()
    registered = restore_preview(
        state_db, house_dir=house, operation_id=quarantined["operation_id"],
        reference_file_id=None, verdict="same_work_distinct_variant",
        destination_rel=str((folder / "남은 기록.txt").relative_to(house)),
    )
    assert "destination_path_registered" in registered["blocked_reasons"]


def test_relationship_decides_on_an_already_open_auditor_review(tmp_path):
    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    conn = decision_store.connect_state_db(state_db)
    try:
        fps = [conn.execute("SELECT current_fingerprint_id FROM files WHERE file_id = ?", (f,)).fetchone()[0]
               for f in ids]
        with decision_store.transaction(conn):
            review_id = conn.execute(
                "INSERT INTO review_items(candidate_file_id, reference_file_id, left_fingerprint_id, "
                "right_fingerprint_id, classification, evidence_json) VALUES (?,?,?,?, 'near_identical', '{}')",
                (ids[0], ids[1], fps[0], fps[1])).lastrowid
    finally:
        conn.close()
    result = _apply_relationship(state_db, house, temp, ids, verdict="distinct_work")
    conn = decision_store.connect_state_db_readonly(state_db)
    try:
        assert conn.execute("SELECT state FROM review_items WHERE review_id = ?", (review_id,)).fetchone()[0] != "pending"
        assert conn.execute("SELECT COUNT(*) FROM review_items WHERE state IN ('pending','deferred')").fetchone()[0] == 0
        assert conn.execute("SELECT active FROM decisions WHERE decision_id = ?", (result["decision_id"],)).fetchone()[0] == 1
    finally:
        conn.close()


def test_quarantine_preview_counts_a_queue_member_of_the_variant(tmp_path):
    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    _apply_relationship(state_db, house, temp, ids)
    conn = decision_store.connect_state_db(state_db)
    try:
        variant_id = conn.execute("SELECT variant_id FROM files WHERE file_id = ?", (ids[0],)).fetchone()[0]
        with decision_store.transaction(conn):   # the variant's other copy now sits in a queue
            conn.execute("DELETE FROM representatives WHERE file_id = ?", (ids[1],))
            conn.execute("UPDATE files SET variant_id = ?, source = 'queue', protected = 0 WHERE file_id = ?",
                         (variant_id, ids[1]))
    finally:
        conn.close()
    plan = quarantine_preview(state_db, temp_dir=temp, source_file_id=ids[0])
    assert not plan["apply_available"]
    assert "variant_has_no_managed_replacement" in plan["blocked_reasons"]


def test_purge_refuses_a_keep_whose_bytes_changed_under_the_same_identity(tmp_path):
    import os

    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    plan = quarantine_preview(state_db, temp_dir=temp, source_file_id=ids[0], keep_file_id=ids[1])
    quarantined = apply_quarantine(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        source_file_id=ids[0], keep_file_id=ids[1],
        confirm_count=1, confirm_plan_sha256=plan["plan_sha256"],
    )
    keep = paths[1]
    before = keep.stat()
    data = bytearray(keep.read_bytes())
    data[0] = (data[0] + 1) % 256          # same length, different bytes
    with open(keep, "r+b") as stream:      # same inode
        stream.write(bytes(data))
    os.utime(keep, ns=(before.st_atime_ns, before.st_mtime_ns))
    purge = purge_preview(state_db, operation_ids=[quarantined["operation_id"]])
    assert purge["apply_available"] is False


def _count_full_doctors(monkeypatch):
    calls = []
    original = decision_store._doctor_issues_uncached

    def counting(conn, **kwargs):
        if kwargs.get("verify_files", True) and kwargs.get("check_integrity", True):
            calls.append(kwargs.get("allowed_active_run_id"))
        return original(conn, **kwargs)

    monkeypatch.setattr(decision_store, "_doctor_issues_uncached", counting)
    return calls


def test_managed_quarantine_and_purge_do_not_repeat_the_full_doctor(tmp_path, monkeypatch):
    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    plan = quarantine_preview(state_db, temp_dir=temp, source_file_id=ids[0], keep_file_id=ids[1])
    calls = _count_full_doctors(monkeypatch)
    quarantined = apply_quarantine(
        state_db, house_dir=house, temp_dir=temp, index_path=index,
        source_file_id=ids[0], keep_file_id=ids[1],
        confirm_count=1, confirm_plan_sha256=plan["plan_sha256"],
    )
    # Before: preflight; readiness reuses it.  After: the index refresh's
    # Doctor; the post-change report reuses it (was 4 full Doctors).
    assert len(calls) == 2
    assert quarantined["doctor_issue_count"] == 0

    calls.clear()
    purge = purge_preview(state_db, operation_ids=[quarantined["operation_id"]])
    result = apply_purge(
        state_db, house_dir=house, temp_dir=temp,
        operation_ids=[quarantined["operation_id"]], confirm_count=1,
        confirm_plan_sha256=purge["plan_sha256"],
    )
    assert result["purged_count"] == 1
    assert len(calls) == 2  # preflight + post-change (was 3)


def test_clean_doctor_reuse_requires_an_unchanged_db_and_a_clean_result(tmp_path, monkeypatch):
    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    calls = _count_full_doctors(monkeypatch)
    conn = decision_store.connect_state_db(state_db)
    try:
        assert decision_store.doctor_issues(conn) == []
        assert decision_store.doctor_issues(conn, reuse_clean_result=True) == []
        assert len(calls) == 1
        # Any committed write changes the storage identity: check again.
        with decision_store.transaction(conn):
            conn.execute(
                "INSERT INTO settings(key, value) VALUES ('reuse_probe', '1') "
                "ON CONFLICT(key) DO UPDATE SET value = '2'"
            )
        assert decision_store.doctor_issues(conn, reuse_clean_result=True) == []
        assert len(calls) == 2
        # A result with issues is never reused.
        paths[1].unlink()
        assert decision_store.doctor_issues(conn)
        assert decision_store.doctor_issues(conn, reuse_clean_result=True)
        assert len(calls) == 4
    finally:
        conn.close()


def test_run_token_gets_no_doctor_receipt_after_a_write(tmp_path):
    state_db, house, temp, index, paths, ids = _fixture(tmp_path)
    conn = decision_store.connect_state_db(state_db)
    try:
        assert decision_store.doctor_issues(conn) == []
        backup = decision_store.backup_state_db(conn, tmp_path / "backups" / "probe.sqlite3")
        with decision_store.transaction(conn):
            conn.execute(
                "INSERT INTO settings(key, value) VALUES ('reuse_probe', '1') "
                "ON CONFLICT(key) DO UPDATE SET value = '2'"
            )
        decision_store.issue_actual_run_token(
            conn, str(backup), house_dir=house, temp_dir=temp, reuse_preflight_doctor=True
        )
    finally:
        conn.close()
    assert decision_store.consume_preflight_validation_receipt(state_db, house, temp) is None

    conn = decision_store.connect_state_db(state_db)
    try:
        decision_store.disable_actual_run(conn)
        assert decision_store.doctor_issues(conn) == []
        backup = decision_store.backup_state_db(conn, tmp_path / "backups" / "probe2.sqlite3")
        run_id = decision_store.issue_actual_run_token(
            conn, str(backup), house_dir=house, temp_dir=temp, reuse_preflight_doctor=True
        )
    finally:
        conn.close()
    receipt = decision_store.consume_preflight_validation_receipt(state_db, house, temp)
    assert receipt is not None and receipt.run_id == run_id
