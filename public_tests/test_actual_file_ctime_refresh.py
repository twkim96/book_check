"""Ctime drift leaves book identity intact; content and ownership still matter."""

import hashlib
import os
from pathlib import Path

import pytest

import decision_store
import dedup_mutations
import mutation_io
from mutation_io import mutation_lock


def _add_file(conn, tmp_path, name, content, *, source, managed_variant=None, protected=False):
    root = tmp_path / source
    root.mkdir(exist_ok=True)
    path = root / name
    path.write_bytes(content)
    row = decision_store.reconcile_file_metadata(conn, path, source=source)
    file_id = row["file_id"]
    info = path.stat()
    raw_hash = hashlib.sha256(content).hexdigest()
    fingerprint_id = conn.execute(
        """
        INSERT INTO fingerprints(
            file_id, canonical_path, size, mtime_ns, normalizer_version,
            fingerprint_version, raw_sha256, normalized_sha256,
            normalized_length, status
        ) VALUES (?, ?, ?, ?, '1.2.1', '1', ?, ?, ?, 'ok')
        """,
        (file_id, str(path), info.st_size, info.st_mtime_ns, raw_hash, raw_hash, len(content)),
    ).lastrowid
    conn.execute(
        "UPDATE files SET current_fingerprint_id = ? WHERE file_id = ?",
        (fingerprint_id, file_id),
    )
    if managed_variant is not None:
        conn.execute(
            """
            UPDATE files SET variant_id = ?, assignment_state = 'managed',
                assignment_origin = 'human_decision', protected = ?
            WHERE file_id = ?
            """,
            (managed_variant, 1 if protected else 0, file_id),
        )
    return file_id, path


def _managed_reference(conn, tmp_path, content=b"same", name="대표.txt"):
    work_id = conn.execute("INSERT INTO works(display_title) VALUES ('작품')").lastrowid
    variant_id = conn.execute(
        "INSERT INTO variants(work_bucket_id, variant_kind) VALUES (?, 'base')", (work_id,)
    ).lastrowid
    file_id, path = _add_file(
        conn, tmp_path, name, content, source="house",
        managed_variant=variant_id, protected=True,
    )
    conn.execute(
        "INSERT INTO representatives(variant_id, file_id) VALUES (?, ?)",
        (variant_id, file_id),
    )
    return file_id, variant_id, path


def _review(conn, candidate_id, reference_id, classification):
    candidate_fp = conn.execute(
        "SELECT current_fingerprint_id FROM files WHERE file_id = ?", (candidate_id,)
    ).fetchone()[0]
    reference_fp = conn.execute(
        "SELECT current_fingerprint_id FROM files WHERE file_id = ?", (reference_id,)
    ).fetchone()[0]
    return conn.execute(
        """
        INSERT INTO review_items(
            candidate_file_id, reference_file_id, left_fingerprint_id,
            right_fingerprint_id, classification, state
        ) VALUES (?, ?, ?, ?, ?, 'pending')
        """,
        (candidate_id, reference_id, candidate_fp, reference_fp, classification),
    ).lastrowid


def _active_run(conn, tmp_path):
    existing = conn.execute(
        "SELECT run_id FROM actual_runs WHERE state = 'active' ORDER BY activated_at DESC LIMIT 1"
    ).fetchone()
    if existing:
        return existing[0]
    house, temp = tmp_path / "house", tmp_path / "temp"
    house.mkdir(exist_ok=True)
    temp.mkdir(exist_ok=True)
    backup = tmp_path / "actual-run-backup.sqlite3"
    decision_store.backup_state_db(conn, backup)
    decision_store.issue_actual_run_token(conn, str(backup), house_dir=house, temp_dir=temp)
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    run_id, _ = decision_store.prepare_actual_run(db_path, house, temp)
    return run_id


def _fixture(tmp_path, origin):
    conn = decision_store.initialize_state_db(tmp_path / "state.sqlite3")
    with decision_store.transaction(conn):
        keep_id, _, keep = _managed_reference(conn, tmp_path, content=b"same")
        source_id, source = _add_file(conn, tmp_path, "사본.txt", b"same", source="temp")
        review_id = _review(conn, source_id, keep_id, "contained_version")
    run_id = _active_run(conn, tmp_path)
    origin_operation = None
    if origin != "manifest":
        result = dedup_mutations.queue_candidate(
            conn, candidate_file_id=source_id, reference_file_id=keep_id,
            classification="contained_version", queue_dir=tmp_path / "temp" / "warning",
            run_id=run_id, review_id=review_id,
        )
        source = Path(result["dest_path"])
        origin_operation = dict(conn.execute("SELECT * FROM operations WHERE operation_id = ?", (result["operation_id"],)).fetchone())
        if origin == "prior_run_queue":
            decision_store.finish_actual_run(conn, run_id, success=True)
            source.chmod(0o700)
            backup = tmp_path / "second-run-backup.sqlite3"
            decision_store.backup_state_db(conn, backup)
            decision_store.issue_actual_run_token(
                conn, str(backup), house_dir=tmp_path / "house", temp_dir=tmp_path / "temp",
            )
            run_id, _ = decision_store.prepare_actual_run(
                tmp_path / "state.sqlite3", tmp_path / "house", tmp_path / "temp",
            )
    return conn, run_id, source_id, source, keep_id, keep, origin_operation


@pytest.mark.parametrize("origin", ["manifest", "same_run_queue", "prior_run_queue"])
def test_exact_cleanup_corrects_source_ctime_and_preserves_original_evidence(tmp_path, origin):
    conn, run_id, source_id, source, keep_id, keep, origin_operation = _fixture(tmp_path, origin)
    source.chmod(0o600)
    source.chmod(0o700)
    result = dedup_mutations.exact_quarantine(
        conn, source_file_id=source_id, keep_file_id=keep_id,
        quarantine_dir=tmp_path / "temp" / "quarantine", run_id=run_id,
    )
    assert not source.exists()
    assert keep.read_bytes() == Path(result["dest_path"]).read_bytes() == b"same"
    assert conn.execute("SELECT state FROM operations WHERE operation_id = ?", (result["operation_id"],)).fetchone()[0] == "committed"
    if origin_operation is not None:
        assert dict(conn.execute("SELECT * FROM operations WHERE operation_id = ?", (origin_operation["operation_id"],)).fetchone()) == origin_operation
    assert not decision_store.doctor_issues(conn, allowed_active_run_id=run_id)
    conn.close()


def test_repeated_verified_ctime_refresh_keeps_activation_authorization(tmp_path):
    conn, run_id, source_id, source, keep_id, _, _ = _fixture(tmp_path, "manifest")
    original = dict(conn.execute("SELECT * FROM files WHERE file_id = ?", (source_id,)).fetchone())
    for mode in (0o700, 0o600):
        source.chmod(mode)
        with mutation_lock(conn, "test-ctime-chain", run_id=run_id):
            row = dedup_mutations._file_state(conn, source_id, run_id=run_id)
            assert row["ctime_ns"] == original["ctime_ns"]
            assert not conn.execute("SELECT 1 FROM settings WHERE key LIKE 'actual_run_file_ctime_refresh:%'").fetchone()
    result = dedup_mutations.exact_quarantine(
        conn, source_file_id=source_id, keep_file_id=keep_id,
        quarantine_dir=tmp_path / "temp" / "quarantine", run_id=run_id,
    )
    assert Path(result["dest_path"]).read_bytes() == b"same"
    conn.close()


@pytest.mark.parametrize("change", ["content", "replacement"])
def test_source_refresh_rejects_changed_content_or_inode(tmp_path, change):
    conn, run_id, source_id, source, keep_id, keep, _ = _fixture(tmp_path, "manifest")
    if change == "content":
        info = source.stat()
        source.write_bytes(b"evil")
        os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns))
    else:
        other = source.with_suffix(".replacement")
        other.write_bytes(b"same")
        other.replace(source)
    with pytest.raises(RuntimeError):
        dedup_mutations.exact_quarantine(
            conn, source_file_id=source_id, keep_file_id=keep_id,
            quarantine_dir=tmp_path / "temp" / "quarantine", run_id=run_id,
        )
    assert source.exists()
    assert keep.read_bytes() == b"same"
    assert not conn.execute("SELECT 1 FROM operations WHERE action = 'exact_quarantine'").fetchone()
    conn.close()


def _reference_mutation_fixture(tmp_path, operation, ingested=False):
    conn = decision_store.initialize_state_db(tmp_path / "state.sqlite3")
    with decision_store.transaction(conn):
        if ingested:
            keep_id, keep = _add_file(conn, tmp_path, "기준.txt", b"same", source="temp")
        else:
            keep_id, variant_id, keep = _managed_reference(conn, tmp_path)
        source_id, source = _add_file(
            conn, tmp_path, "사본.txt", b"same",
            source="house" if operation in {"house_review", "replacement"} else "temp",
        )
        review_id = _review(conn, source_id, keep_id, "contained_version")
        if operation == "replacement":
            conn.execute("UPDATE representatives SET file_id = ? WHERE variant_id = ?", (source_id, variant_id))
            conn.execute("UPDATE files SET protected = 0 WHERE file_id = ?", (keep_id,))
            conn.execute(
                "UPDATE files SET variant_id = ?, assignment_state = 'managed', assignment_origin = 'human_decision', protected = 1 WHERE file_id = ?",
                (variant_id, source_id),
            )
    run_id = _active_run(conn, tmp_path)
    origin = None
    if ingested:
        keep = tmp_path / "house" / keep.name
        result = dedup_mutations.ingest_to_house(
            conn, source_file_id=keep_id, destination=keep, run_id=run_id,
        )
        origin = dict(conn.execute("SELECT * FROM operations WHERE operation_id = ?", (result["operation_id"],)).fetchone())

    def mutate():
        if operation == "house_review":
            return dedup_mutations.house_review_move(
                conn, review_id=review_id, move_file_id=source_id, keep_file_id=keep_id,
                classification="contained_version", queue_dir=tmp_path / "temp" / "warning",
                run_id=run_id,
            )
        kwargs = dict(
            source_file_id=source_id,
            keep_file_id=None if operation == "replacement" else keep_id,
            quarantine_dir=tmp_path / "temp" / "quarantine", run_id=run_id,
        )
        if operation == "exact":
            return dedup_mutations.exact_quarantine(conn, **kwargs)
        return dedup_mutations.user_quarantine(
            conn, **kwargs,
            replacement_file_id=keep_id if operation == "replacement" else None,
            keep_origin_operation_id=origin["operation_id"] if origin else None,
        )

    return conn, run_id, source, keep_id, keep, origin, mutate


@pytest.mark.parametrize("operation,ingested", [
    ("user", False), ("user", True), ("exact", False), ("exact", True),
    ("house_review", False), ("replacement", False),
])
@pytest.mark.parametrize("during_copy", [False, True])
def test_mutation_reference_ctime_drift_preserves_bytes_and_frozen_evidence(
    tmp_path, monkeypatch, operation, ingested, during_copy,
):
    conn, run_id, source, keep_id, keep, origin, mutate = _reference_mutation_fixture(tmp_path, operation, ingested)
    fingerprint = dict(conn.execute(
        "SELECT fp.* FROM fingerprints fp JOIN files f ON f.current_fingerprint_id = fp.fingerprint_id WHERE f.file_id = ?",
        (keep_id,),
    ).fetchone())

    def metadata():
        keep.chmod(0o600)
        keep.chmod(0o700)

    if during_copy:
        copy = mutation_io.copy_no_clobber

        def copy_then_metadata(*args, **kwargs):
            copied = copy(*args, **kwargs)
            metadata()
            return copied

        monkeypatch.setattr(mutation_io, "copy_no_clobber", copy_then_metadata)
    else:
        metadata()
    result = mutate()
    assert not source.exists()
    destination = conn.execute(
        "SELECT COALESCE(dest_path, quarantine_path) FROM operations WHERE operation_id = ?",
        (result["operation_id"],),
    ).fetchone()[0]
    assert Path(destination).read_bytes() == keep.read_bytes() == b"same"
    assert conn.execute("SELECT state FROM operations WHERE operation_id = ?", (result["operation_id"],)).fetchone()[0] == "committed"
    assert dict(conn.execute("SELECT * FROM fingerprints WHERE fingerprint_id = ?", (fingerprint["fingerprint_id"],)).fetchone()) == fingerprint
    assert conn.execute("SELECT current_fingerprint_id FROM files WHERE file_id = ?", (keep_id,)).fetchone()[0] == fingerprint["fingerprint_id"]
    if origin:
        assert dict(conn.execute("SELECT * FROM operations WHERE operation_id = ?", (origin["operation_id"],)).fetchone()) == origin
    assert not decision_store.doctor_issues(conn, allowed_active_run_id=run_id)
    conn.close()


@pytest.mark.parametrize("operation", ["user", "exact", "house_review", "replacement"])
@pytest.mark.parametrize("change", ["content", "replacement", "hardlink", "symlink"])
def test_mutation_reference_change_during_copy_preserves_source(tmp_path, monkeypatch, operation, change):
    conn, _, source, keep_id, keep, _, mutate = _reference_mutation_fixture(tmp_path, operation)
    before = dict(conn.execute("SELECT * FROM files WHERE file_id = ?", (keep_id,)).fetchone())
    copy = mutation_io.copy_no_clobber

    def copy_then_modify(*args, **kwargs):
        copied = copy(*args, **kwargs)
        if change == "content":
            info = keep.stat()
            keep.write_bytes(b"evil")
            os.utime(keep, ns=(info.st_atime_ns, info.st_mtime_ns))
        elif change == "replacement":
            other = keep.with_suffix(".replacement")
            other.write_bytes(b"same")
            other.replace(keep)
        elif change == "hardlink":
            os.link(keep, keep.with_suffix(".link"))
        else:
            keep.unlink()
            keep.symlink_to(source)
        return copied

    monkeypatch.setattr(mutation_io, "copy_no_clobber", copy_then_modify)
    with pytest.raises((RuntimeError, OSError)):
        mutate()
    assert source.read_bytes() == b"same"
    assert dict(conn.execute("SELECT * FROM files WHERE file_id = ?", (keep_id,)).fetchone()) == before
    assert not conn.execute("SELECT 1 FROM operations WHERE action != 'house_ingest' AND state = 'committed'").fetchone()
    conn.close()


def test_interrupted_quarantine_recovery_rejects_new_hardlink(tmp_path):
    conn, run_id, source_id, source, keep_id, _, _ = _fixture(tmp_path, "manifest")
    destination = tmp_path / "temp" / "quarantine" / source.name
    source_evidence = mutation_io.inspect_regular_file(source)
    with mutation_lock(conn, "test-interrupted-quarantine", run_id=run_id):
        with decision_store.transaction(conn):
            operation_id = decision_store.create_operation(
                conn, run_id=run_id, action="exact_quarantine",
                source_path=str(source), quarantine_path=str(destination),
                file_id=source_id, keep_file_id=keep_id,
                expected_size=source_evidence.size, expected_mtime_ns=source_evidence.mtime_ns,
                expected_fingerprint_id=dedup_mutations._file_state(conn, source_id)["current_fingerprint_id"],
                source_dev=source_evidence.dev, source_ino=source_evidence.ino,
                source_ctime_ns=source_evidence.ctime_ns, source_sha256=source_evidence.sha256,
            )
        copied = mutation_io.copy_no_clobber(source, destination, expected=source_evidence)
        with decision_store.transaction(conn):
            decision_store.record_operation_destination(conn, operation_id, copied.destination_evidence)
    decision_store.finish_actual_run(conn, run_id, success=False, error="simulated interruption")
    linked = destination.with_suffix(".link")
    os.link(destination, linked)
    assert decision_store.recover_interrupted_operation(conn, operation_id) == "stale"
    assert source.read_bytes() == destination.read_bytes() == linked.read_bytes() == b"same"
    with pytest.raises(RuntimeError):
        mutation_io.unlink_owned(destination, expected=copied.destination_evidence)
    assert destination.exists() and linked.exists()
    conn.close()


@pytest.mark.parametrize("change", ["unjournaled", "replacement", "content", "inactive", "uncommitted"])
def test_reused_manifest_house_path_requires_current_committed_ingest(tmp_path, change):
    conn = decision_store.initialize_state_db(tmp_path / "state.sqlite3")
    with decision_store.transaction(conn):
        old_id, destination = _add_file(conn, tmp_path, "기준.txt", b"old", source="house")
        incoming_id, incoming = _add_file(conn, tmp_path, "기준.txt", b"new content", source="temp")
    run_id = _active_run(conn, tmp_path)
    with mutation_io.mutation_lock_for_roots(tmp_path / "house", tmp_path / "temp", "test-reused-manifest-path"):
        run = decision_store.assert_active_actual_run(conn, run_id)
        if change == "unjournaled":
            destination.unlink()
            incoming.replace(destination)
        else:
            dedup_mutations.user_quarantine(
                conn, source_file_id=old_id, quarantine_dir=tmp_path / "temp" / "quarantine", run_id=run_id,
            )
            result = dedup_mutations.ingest_to_house(
                conn, source_file_id=incoming_id, destination=destination, run_id=run_id,
            )
            if change == "replacement":
                other = destination.with_suffix(".replacement")
                other.write_bytes(destination.read_bytes())
                other.replace(destination)
            elif change == "content":
                before = destination.stat()
                destination.write_bytes(b"bad content")
                os.utime(destination, ns=(before.st_atime_ns, before.st_mtime_ns))
            elif change == "inactive":
                with decision_store.transaction(conn):
                    conn.execute("UPDATE files SET active = 0 WHERE file_id = ?", (incoming_id,))
            else:
                with decision_store.transaction(conn):
                    conn.execute("UPDATE operations SET state = 'planned' WHERE operation_id = ?", (result["operation_id"],))
        with pytest.raises(RuntimeError, match="manifest source identity is stale"):
            decision_store.assert_manifest_or_same_run_house_source(
                conn, run, destination, mutation_io.inspect_regular_file(destination),
            )
        assert destination.exists()
    conn.close()
