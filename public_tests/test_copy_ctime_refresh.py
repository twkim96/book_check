"""Copied destinations tolerate verified ctime drift, never changed bytes."""

import os

import pytest

import mutation_io


@pytest.mark.parametrize("after_unlink", [False, True])
def test_copied_destination_metadata_change_preserves_bytes_and_returns_current_evidence(
    tmp_path, monkeypatch, after_unlink
):
    source, destination = tmp_path / "source.txt", tmp_path / "destination.txt"
    source.write_bytes(b"verified copy")
    copied = mutation_io.copy_no_clobber(source, destination)

    def touch_metadata():
        destination.chmod(0o700)
        destination.chmod(0o600)

    if after_unlink:
        original_unlink = mutation_io.unlink_owned

        def unlink_then_metadata(path, **kwargs):
            original_unlink(path, **kwargs)
            touch_metadata()

        monkeypatch.setattr(mutation_io, "unlink_owned", unlink_then_metadata)
    else:
        touch_metadata()
    evidence = mutation_io.consume_copied_source(copied)
    assert not source.exists()
    assert destination.read_bytes() == b"verified copy"
    assert evidence.sha256 == copied.destination_evidence.sha256
    assert evidence.ctime_ns == destination.stat().st_ctime_ns
    assert evidence.ctime_ns != copied.destination_evidence.ctime_ns


@pytest.mark.parametrize("change", ["content", "replacement", "hardlink", "symlink"])
def test_destination_changes_keep_source_intact(tmp_path, change):
    source, destination = tmp_path / "source.txt", tmp_path / "destination.txt"
    source.write_bytes(b"verified copy")
    copied = mutation_io.copy_no_clobber(source, destination)
    if change == "content":
        before = destination.stat()
        destination.write_bytes(b"modified copy")
        os.utime(destination, ns=(before.st_atime_ns, before.st_mtime_ns))
    elif change == "replacement":
        replacement = tmp_path / "replacement.txt"
        replacement.write_bytes(source.read_bytes())
        replacement.replace(destination)
    elif change == "hardlink":
        os.link(destination, tmp_path / "linked.txt")
    else:
        destination.unlink()
        destination.symlink_to(source)
    with pytest.raises((RuntimeError, OSError)):
        mutation_io.consume_copied_source(copied)
    assert source.read_bytes() == b"verified copy"


@pytest.mark.parametrize("repeated", [False, True])
def test_destination_ctime_change_during_hash_completes_copy(tmp_path, monkeypatch, repeated):
    source, destination = tmp_path / "source.txt", tmp_path / "destination.txt"
    source.write_bytes(b"verified copy")
    copied = mutation_io.copy_no_clobber(source, destination)
    original_hash = mutation_io._hash_fd
    changes = []

    def hash_then_metadata(fd):
        digest = original_hash(fd)
        if os.fstat(fd).st_ino == copied.destination_evidence.ino and (repeated or not changes):
            destination.chmod(0o700)
            destination.chmod(0o600)
            changes.append(fd)
        return digest

    monkeypatch.setattr(mutation_io, "_hash_fd", hash_then_metadata)
    evidence = mutation_io.consume_copied_source(copied)
    assert changes
    assert not source.exists()
    assert destination.read_bytes() == b"verified copy"
    assert evidence.sha256 == copied.destination_evidence.sha256
    assert evidence.ctime_ns == destination.stat().st_ctime_ns


@pytest.mark.parametrize("change", ["content", "replacement", "hardlink", "symlink"])
def test_destination_change_during_hash_keeps_source(tmp_path, monkeypatch, change):
    source, destination = tmp_path / "source.txt", tmp_path / "destination.txt"
    source.write_bytes(b"verified copy")
    copied = mutation_io.copy_no_clobber(source, destination)
    original_hash = mutation_io._hash_fd
    changed = []

    def hash_then_change(fd):
        digest = original_hash(fd)
        if os.fstat(fd).st_ino == copied.destination_evidence.ino and not changed:
            changed.append(fd)
            if change == "content":
                info = destination.stat()
                destination.write_bytes(b"tampered copy with a changed size")
                os.utime(destination, ns=(info.st_atime_ns, info.st_mtime_ns))
            elif change == "replacement":
                other = destination.with_suffix(".replacement")
                other.write_bytes(b"verified copy")
                other.replace(destination)
            elif change == "hardlink":
                os.link(destination, tmp_path / "linked.txt")
            else:
                destination.unlink()
                destination.symlink_to(source)
        return digest

    monkeypatch.setattr(mutation_io, "_hash_fd", hash_then_change)
    with pytest.raises((RuntimeError, OSError)):
        mutation_io.consume_copied_source(copied)
    assert changed
    assert source.read_bytes() == b"verified copy"


@pytest.mark.parametrize("metadata_during_read", [False, True])
def test_pinned_hash_does_not_rehash_for_ctime_drift(tmp_path, monkeypatch, metadata_during_read):
    path = tmp_path / "sample.txt"
    path.write_bytes(b"verified bytes")
    original_hash = mutation_io._hash_fd
    hashes = []

    def hash_then_metadata(fd):
        digest = original_hash(fd)
        hashes.append(digest)
        if metadata_during_read:
            path.chmod(0o700)
            path.chmod(0o600)
        return digest

    monkeypatch.setattr(mutation_io, "_hash_fd", hash_then_metadata)
    with mutation_io.opened_regular_file_nofollow(path) as fd:
        evidence = mutation_io.inspect_open_regular_file_fd(fd)
    assert len(hashes) == 1
    assert evidence.sha256 == hashes[-1]
    assert evidence.ctime_ns == path.stat().st_ctime_ns


def test_an_interrupt_right_after_the_final_link_leaves_no_copy_behind(tmp_path, monkeypatch):
    import os

    import pytest

    import mutation_io

    source = tmp_path / "source.txt"
    source.write_bytes(b"book bytes")
    destination = tmp_path / "out" / "book.txt"
    real_publish = mutation_io._publish_no_clobber

    def link_then_interrupt(parent_fd, temporary_leaf, destination_leaf):
        os.link(temporary_leaf, destination_leaf, src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd, follow_symlinks=False)
        raise KeyboardInterrupt   # before the temporary name is unlinked

    monkeypatch.setattr(mutation_io, "_publish_no_clobber", link_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        mutation_io.copy_no_clobber(source, destination)
    assert not destination.exists()
    assert list(destination.parent.iterdir()) == []
    assert source.read_bytes() == b"book bytes"
    assert real_publish is not None


def test_without_hard_links_publication_still_never_replaces_a_file(tmp_path, monkeypatch):
    import errno

    import pytest

    source = tmp_path / "source.txt"
    source.write_bytes(b"book bytes")

    def no_links(*args, **kwargs):
        raise OSError(errno.EXDEV, "hard links unsupported")

    monkeypatch.setattr(mutation_io.os, "link", no_links)
    copied = mutation_io.copy_no_clobber(source, tmp_path / "out" / "book.txt")
    assert (tmp_path / "out" / "book.txt").read_bytes() == b"book bytes"
    assert copied.destination_evidence.sha256 == copied.source_evidence.sha256

    other = tmp_path / "other.txt"
    other.write_bytes(b"other")
    taken = tmp_path / "taken.txt"
    taken.write_bytes(b"someone else's file")
    with pytest.raises(FileExistsError):
        mutation_io.rename_exclusive(other, taken)
    assert taken.read_bytes() == b"someone else's file"
