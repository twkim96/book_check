import os
from pathlib import Path

import pytest

import mutation_io


def test_linux_tmp_and_var_paths_are_not_rewritten(monkeypatch):
    monkeypatch.setattr(mutation_io.sys, "platform", "linux")

    assert mutation_io.canonical_absolute_path("/tmp/example") == Path(
        "/tmp/example"
    )
    assert mutation_io.canonical_absolute_path("/var/example") == Path(
        "/var/example"
    )


def test_macos_stable_tmp_and_var_aliases_are_folded(monkeypatch):
    monkeypatch.setattr(mutation_io.sys, "platform", "darwin")

    assert mutation_io.canonical_absolute_path("/tmp/example") == Path(
        "/private/tmp/example"
    )
    assert mutation_io.canonical_absolute_path("/var/example") == Path(
        "/private/var/example"
    )


def test_json_evidence_read_enforces_the_byte_limit(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"payload":"too large"}', encoding="utf-8")

    with pytest.raises(RuntimeError, match="exceeds the size limit"):
        mutation_io.read_json_with_evidence(manifest, max_bytes=8)


def test_a_failed_lock_attempt_keeps_the_holders_reentrancy(tmp_path):
    import threading

    house, temp = tmp_path / "house", tmp_path / "temp"
    house.mkdir()
    temp.mkdir()
    errors = []

    def contend():
        try:
            with mutation_io.mutation_lock_for_roots(house, temp, "second"):
                errors.append("acquired")
        except mutation_io.MutationLockBusy:
            errors.append("busy")

    with mutation_io.mutation_lock_for_roots(house, temp, "first") as lock_path:
        thread = threading.Thread(target=contend)
        thread.start()
        thread.join()
        assert errors == ["busy"]
        with mutation_io._LOCK_REGISTRY_GUARD:
            assert str(lock_path) in mutation_io._LOCK_REGISTRY
        # The holder can still re-enter its own command lock.
        with mutation_io.mutation_lock_for_roots(house, temp, "nested"):
            pass
    with mutation_io._LOCK_REGISTRY_GUARD:
        assert str(lock_path) not in mutation_io._LOCK_REGISTRY


def test_an_interrupted_copy_leaves_neither_a_final_nor_a_partial_file(tmp_path, monkeypatch):
    source = tmp_path / "src" / "book.txt"
    source.parent.mkdir()
    source.write_bytes(b"x" * 4096)
    destination = tmp_path / "dst" / "book.txt"
    real_fsync = os.fsync
    seen = []

    def interrupt(fd):
        seen.append(destination.exists())
        if len(seen) == 1:
            raise KeyboardInterrupt
        return real_fsync(fd)

    monkeypatch.setattr(mutation_io.os, "fsync", interrupt)
    with pytest.raises(KeyboardInterrupt):
        mutation_io.copy_no_clobber(source, destination)
    monkeypatch.undo()
    assert seen == [False]          # the final name never existed mid-copy
    assert sorted(p.name for p in destination.parent.iterdir()) == []
    copied = mutation_io.copy_no_clobber(source, destination)
    assert destination.read_bytes() == source.read_bytes()
    assert copied.destination_evidence.ino == os.stat(destination).st_ino
    assert [p.name for p in destination.parent.iterdir()] == ["book.txt"]
    with pytest.raises(FileExistsError):
        mutation_io.copy_no_clobber(source, destination)
